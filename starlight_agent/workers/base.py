"""Worker base class. Every worker runs in its own OS process under the supervisor.

Lifecycle:  setup() -> [heartbeat loop | task loop | tick loop] -> teardown()

* Heartbeat: writes workers.heartbeat_at every HEARTBEAT_SEC. The supervisor restarts a worker
  whose heartbeat is stale (hung) - this is the guard the existing robot lacks.
* Task loop: claims tasks whose module == self.name and runs the registered command handler.
  Errors are retried with backoff (core.tasks.fail); the final result/error is reported to the
  requester through the notifications outbox.
* Not configured (e.g. Telegram credentials missing): the worker stays up, heartbeats, reports
  state 'not_configured' and does nothing - instead of crash-looping.
* Stop: SIGINT/SIGBREAK (Ctrl+Break sent by the supervisor), SIGTERM, or the module being disabled.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import traceback
from typing import Any

from pydantic import ValidationError

from ..config import Settings, get_settings
from ..core import tasks as taskq
from ..core.activity import activity
from ..core.notify import notify
from ..core.permissions import User, system_user
from ..core.settings_store import module_enabled
from ..db import dumps, execute, migrate, query_one, utcnow
from ..orchestrator.registry import CommandContext, CommandResult, get_registry, run_handler

HEARTBEAT_SEC = 10


class Worker:
    name: str = "base"
    tick_interval: float = 30.0      # seconds between tick() calls; 0 disables
    task_poll_interval: float = 1.0
    consumes_tasks: bool = True

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.log = logging.getLogger(self.name)
        self.stop_event = asyncio.Event()
        self.info: dict[str, Any] = {}
        self.resources: dict[str, Any] = {}
        self.worker_id = f"{self.name}@{socket.gethostname()}:{os.getpid()}"
        self._not_configured: str | None = None

    # ------------------------------------------------------------ overridables
    def configured(self) -> str | None:
        """Return None if ready, else a human reason why this worker cannot run yet."""
        return None

    async def setup(self) -> None: ...

    async def tick(self) -> None: ...

    async def teardown(self) -> None: ...

    # ------------------------------------------------------------ machinery
    def set_status(self, status: str, error: str | None = None) -> None:
        execute(
            "INSERT INTO workers(name, pid, status, started_at, heartbeat_at, last_error, info_json) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET pid=excluded.pid, status=excluded.status, "
            "heartbeat_at=excluded.heartbeat_at, last_error=COALESCE(excluded.last_error, workers.last_error), "
            "info_json=excluded.info_json, started_at=CASE WHEN excluded.status='starting' THEN excluded.started_at "
            "ELSE workers.started_at END",
            (self.name, os.getpid(), status, utcnow(), utcnow(), error, dumps(self.info)),
        )

    def heartbeat(self) -> None:
        execute("UPDATE workers SET heartbeat_at=?, info_json=?, pid=? WHERE name=?",
                (utcnow(), dumps(self.info), os.getpid(), self.name))

    def _install_signals(self, loop: asyncio.AbstractEventLoop) -> None:
        def _stop(*_):
            loop.call_soon_threadsafe(self.stop_event.set)
        for sig in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if hasattr(signal, sig):
                try:
                    signal.signal(getattr(signal, sig), _stop)
                except (ValueError, OSError):
                    pass

    async def _heartbeat_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.heartbeat()
                if not module_enabled(self.name):
                    self.log.info("module disabled - stopping")
                    activity(self.name, "disabled", "Modul dinonaktifkan, worker berhenti")
                    self.stop_event.set()
                    break
            except Exception:
                self.log.exception("heartbeat failed")
            await self._sleep(HEARTBEAT_SEC)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _tick_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log.exception("tick failed")
                self.info["last_tick_error"] = f"{type(e).__name__}: {e}"[:300]
            await self._sleep(self.tick_interval)

    async def _task_loop(self) -> None:
        taskq.requeue_stale(self.name)
        while not self.stop_event.is_set():
            task = None
            try:
                task = taskq.claim_next(self.name, self.worker_id)
            except Exception:
                self.log.exception("claim failed")
            if task is None:
                await self._sleep(self.task_poll_interval)
                continue
            await self.execute_task(task)

    def _user_for(self, task: taskq.Task) -> User:
        if not task.requested_by:
            return system_user()
        row = query_one("SELECT * FROM users WHERE id=?", (task.requested_by,))
        if row is None:
            return system_user()
        return User(id=row["id"], telegram_user_id=row["telegram_user_id"], role=row["role"],
                    display_name=row["display_name"])

    async def execute_task(self, task: taskq.Task) -> None:
        reg = get_registry()
        cmd = reg.get(task.kind)
        if cmd is None:
            taskq.fail(task.id, f"unknown command {task.kind}", retry=False)
            return
        try:
            params = cmd.params_model.model_validate(task.payload)
        except ValidationError as e:
            taskq.fail(task.id, f"invalid params: {e.errors()[:3]}", retry=False)
            notify(f"Perintah {task.kind} gagal: parameter tidak valid.", chat_id=task.reply_chat_id)
            return
        ctx = CommandContext(user=self._user_for(task), settings=self.settings, task_id=task.id,
                             reply_chat_id=task.reply_chat_id, resources=self.resources)
        try:
            result: CommandResult = await run_handler(cmd, ctx, params)
        except Exception as e:
            self.log.error("task %s (%s) failed: %s", task.id, task.kind, e)
            self.log.debug(traceback.format_exc())
            status = taskq.fail(task.id, f"{type(e).__name__}: {e}")
            if status == "failed":
                notify(f"❌ {cmd.summary} gagal setelah {task.attempts} percobaan: {e}", chat_id=task.reply_chat_id)
                activity(self.name, task.kind, f"Task #{task.id} gagal: {e}", level="error")
            return
        taskq.complete(task.id, result.data)
        activity(self.name, task.kind, f"Task #{task.id} selesai", actor=ctx.user.actor)
        if result.text:
            notify(result.text, chat_id=task.reply_chat_id, buttons=result.buttons)
        if result.follow_up:
            from ..orchestrator.dispatch import enqueue_command  # late import (avoid cycle)
            outcome = enqueue_command(ctx.user, result.follow_up["command"], result.follow_up.get("params", {}),
                                      reply_chat_id=task.reply_chat_id)
            if outcome.status != "queued" and outcome.message:
                notify(outcome.message, chat_id=task.reply_chat_id, buttons=outcome.buttons)

    async def _idle_not_configured(self) -> None:
        self.info = {"state": "not_configured", "reason": self._not_configured}
        self.log.warning("not configured: %s", self._not_configured)
        activity(self.name, "not_configured", self._not_configured or "", level="warning")
        await self._heartbeat_loop()

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        self._install_signals(loop)
        migrate()
        self.set_status("starting")
        self._not_configured = self.configured()
        if self._not_configured:
            self.set_status("running")
            await self._idle_not_configured()
            self.set_status("stopped")
            return 0
        try:
            await self.setup()
        except Exception as e:
            self.log.exception("setup failed")
            self.set_status("crashed", f"setup: {type(e).__name__}: {e}")
            return 1
        self.info.setdefault("state", "ok")
        self.set_status("running")
        activity(self.name, "start", f"Worker {self.name} berjalan (pid {os.getpid()})")
        loops = [asyncio.create_task(self._heartbeat_loop())]
        if self.consumes_tasks:
            loops.append(asyncio.create_task(self._task_loop()))
        if self.tick_interval > 0:
            loops.append(asyncio.create_task(self._tick_loop()))
        loops.extend(asyncio.create_task(c) for c in self.extra_loops())
        stop_waiter = asyncio.create_task(self.stop_event.wait())
        done, _ = await asyncio.wait([stop_waiter, *loops], return_when=asyncio.FIRST_COMPLETED)
        crashed = None
        for d in done:
            if d is not stop_waiter and d.exception() is not None:
                crashed = d.exception()
        self.stop_event.set()
        self.set_status("stopping")
        for t in loops:
            t.cancel()
        await asyncio.gather(*loops, return_exceptions=True)
        try:
            await asyncio.wait_for(self.teardown(), timeout=15)
        except Exception:
            self.log.exception("teardown failed")
        if crashed is not None:
            self.set_status("crashed", f"{type(crashed).__name__}: {crashed}")
            return 1
        self.set_status("stopped")
        activity(self.name, "stop", f"Worker {self.name} berhenti dengan rapi")
        return 0

    def extra_loops(self) -> list:
        """Additional long-running coroutines (e.g. Telethon run_until_disconnected)."""
        return []


def run_worker(worker_cls: type[Worker]) -> int:
    return asyncio.run(worker_cls().run())
