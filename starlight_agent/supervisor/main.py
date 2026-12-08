"""Supervisor - the single 24/7 entry point. Starts every worker as its own child process and
keeps them alive.

* one instance only (named mutex); a second start prints a message and exits with code 3
* children: ``python -m starlight_agent worker <name>`` (cwd = project root, own process group,
  no window, stdout/stderr -> logs/<name>.out.log), all inside a kill-on-close Job Object
* crash -> restart with exponential backoff (2, 4, 8 .. 120 s); >= 5 crashes in 10 min ->
  'crashloop', pause 10 min, notify owners once
* stale heartbeat (> 90 s) -> hung: CTRL_BREAK, kill after 15 s, restart
* module disabled -> graceful stop, not restarted; re-enabled -> started again
* resume from sleep (loop gap) -> activity + notify, network workers restarted gracefully
* stop: Ctrl+C / Ctrl+Break / SIGTERM / data/supervisor.stop -> CTRL_BREAK to every child,
  wait 20 s, then kill. Only processes this supervisor started are ever signalled or killed.

Everything time- or spawn-related lives in SupervisorConfig so tests can drive it with fake
workers and sub-second timings.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Callable

from ..config import Settings, get_settings
from ..core.activity import activity
from ..core.logging_setup import redact
from ..core.notify import notify
from ..core.settings_store import get_setting, set_setting
from ..db import execute, loads, migrate, parse_iso, query, query_one, utcnow
from ..workers.registry import NETWORK_WORKERS, WORKERS
from . import winapi

log = logging.getLogger("supervisor")

EXIT_ALREADY_RUNNING = 3
MUTEX_NAME = "Local\\StarlightAgentSupervisor"
OUT_LOG_MAX_BYTES = 5 * 1024 * 1024


def default_spawn_cmd(name: str) -> list[str]:
    return [sys.executable, "-m", "starlight_agent", "worker", name]


@dataclass
class SupervisorConfig:
    loop_interval: float = 2.0
    backoff_base: float = 2.0
    backoff_max: float = 120.0
    stable_after: float = 300.0          # running this long resets the backoff ladder
    crashloop_count: int = 5
    crashloop_window: float = 600.0
    crashloop_pause: float = 600.0
    notify_after_crashes: int = 3        # owners hear about a worker after N crashes in the window
    heartbeat_stale: float = 90.0
    hung_kill_grace: float = 15.0
    stop_grace: float = 20.0
    resume_gap: float = 30.0
    mutex_name: str = MUTEX_NAME
    workers: tuple[str, ...] | None = None        # None -> settings.workers or WORKERS
    spawn_cmd: Callable[[str], list[str]] = default_spawn_cmd
    use_job: bool = True
    keep_awake: bool | None = None                 # None -> settings.keep_awake
    install_signals: bool = True
    network_workers: frozenset[str] = frozenset(NETWORK_WORKERS)


@dataclass
class Child:
    name: str
    proc: subprocess.Popen | None = None
    log_fh: IO[bytes] | None = None
    job: winapi.JobObject | None = None
    started_mono: float = 0.0
    started_wall: datetime | None = None
    crash_times: deque = field(default_factory=deque)
    consecutive: int = 0
    next_start: float = 0.0
    state: str = "stopped"            # running | backoff | crashloop | disabled | stopping | stopped | external
    stop_reason: str | None = None    # hung | disabled | resume | shutdown
    stop_deadline: float = 0.0
    crash_notified: bool = False
    crashloop_notified: bool = False
    external_pid: int | None = None   # a same-named worker not started by us (never touched)

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


def _now_wall() -> datetime:
    return datetime.now(timezone.utc)


def _paths(settings: Settings) -> tuple[Path, Path]:
    return settings.data_dir / "supervisor.pid", settings.data_dir / "supervisor.stop"


class Supervisor:
    def __init__(self, settings: Settings | None = None, config: SupervisorConfig | None = None):
        self.settings = settings or get_settings()
        self.cfg = config or SupervisorConfig()
        self.pid_file, self.stop_file = _paths(self.settings)
        self.children: dict[str, Child] = {n: Child(n) for n in self._worker_names()}
        self._stop_event = threading.Event()
        self._last_mono: float | None = None
        self._last_wall: float | None = None
        self.hb_floor: datetime | None = None   # heartbeats older than this are not judged (resume)
        self._pending_break: list[int] = []
        self._old_handlers: dict[int, object] = {}
        self.resumes = 0

    # ------------------------------------------------------------------ setup helpers
    def _worker_names(self) -> list[str]:
        if self.cfg.workers is not None:
            return list(self.cfg.workers)
        names = list(self.settings.workers) or list(WORKERS)
        out = []
        for n in names:
            if n in WORKERS:
                out.append(n)
            else:
                log.warning("STARLIGHT_WORKERS lists unknown worker %r - ignored", n)
        return out

    def _enabled_map(self) -> dict[str, bool]:
        rows = {r["name"]: bool(r["enabled"]) for r in query("SELECT name, enabled FROM modules")}
        # a worker without a modules row (tests / future modules) counts as enabled
        return {n: rows.get(n, True) for n in self.children}

    def request_stop(self) -> None:
        self._stop_event.set()

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set() or self.stop_file.exists()

    def _install_signals(self) -> None:
        if not self.cfg.install_signals or threading.current_thread() is not threading.main_thread():
            return

        def _handler(signum, _frame):
            log.info("signal %s received - shutting down", signum)
            self._stop_event.set()

        for sig in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if hasattr(signal, sig):
                s = getattr(signal, sig)
                try:
                    self._old_handlers[s] = signal.signal(s, _handler)
                except (ValueError, OSError):
                    pass

    def _restore_signals(self) -> None:
        for s, h in self._old_handlers.items():
            try:
                signal.signal(s, h)  # type: ignore[arg-type]
            except (ValueError, OSError, TypeError):
                pass
        self._old_handlers.clear()

    # ------------------------------------------------------------------ DB helpers
    def _db_worker(self, name: str, **fields) -> None:
        execute("INSERT INTO workers(name, status) VALUES (?, 'stopped') ON CONFLICT(name) DO NOTHING", (name,))
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            execute(f"UPDATE workers SET {cols} WHERE name=?", (*fields.values(), name))

    def _write_heartbeat(self) -> None:
        set_setting("supervisor.heartbeat", {
            "ts": utcnow(), "pid": os.getpid(),
            "running": sum(1 for c in self.children.values() if c.alive),
            "workers": {n: c.state for n, c in self.children.items()},
        }, by="supervisor")

    # ------------------------------------------------------------------ process control
    def _out_log(self, name: str) -> Path:
        self.settings.log_dir.mkdir(parents=True, exist_ok=True)
        path = self.settings.log_dir / f"{name}.out.log"
        try:
            if path.exists() and path.stat().st_size > OUT_LOG_MAX_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError as e:
            log.warning("cannot rotate %s: %s", path, e)
        return path

    def _spawn(self, child: Child) -> None:
        cmd = self.cfg.spawn_cmd(child.name)
        path = self._out_log(child.name)
        fh = open(path, "ab")
        fh.write(f"\n===== {utcnow()} supervisor starts {child.name} =====\n".encode())
        fh.flush()
        kwargs: dict = dict(cwd=str(self.settings.root), stdin=subprocess.DEVNULL, stdout=fh,
                            stderr=subprocess.STDOUT, env=os.environ.copy())
        if winapi.IS_WINDOWS:
            kwargs["creationflags"] = winapi.child_creationflags()
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **kwargs)
        except OSError as e:
            fh.close()
            log.error("cannot start %s: %s", child.name, e)
            self._record_crash(child, None, error=f"spawn failed: {e}")
            return
        if self.cfg.use_job:
            child.job = winapi.JobObject()
            if not child.job.assign(proc):
                child.job.close()
                child.job = None
        child.proc, child.log_fh = proc, fh
        child.started_mono, child.started_wall = time.monotonic(), _now_wall()
        child.state, child.stop_reason = "running", None
        self._db_worker(child.name, status="starting", pid=proc.pid, started_at=utcnow())
        log.info("started %s (pid %s)", child.name, proc.pid)
        activity("supervisor", "spawn", f"Worker {child.name} dijalankan (pid {proc.pid})")

    def _begin_stop(self, child: Child, reason: str, grace: float) -> None:
        if not child.alive or child.stop_reason:
            return
        child.stop_reason = reason
        child.stop_deadline = time.monotonic() + grace
        child.state = "stopping"
        self._pending_break.append(child.proc.pid)  # type: ignore[union-attr]
        self._db_worker(child.name, status="stopping")
        log.info("stopping %s (%s)", child.name, reason)

    def _flush_breaks(self) -> None:
        if self._pending_break:
            pids, self._pending_break = self._pending_break, []
            winapi.send_ctrl_break(pids)

    def _kill(self, child: Child) -> None:
        if child.alive:
            log.warning("killing %s (pid %s)", child.name, child.proc.pid)  # type: ignore[union-attr]
            if child.job is not None and child.job.terminate():
                return  # whole tree of this child (launcher + real interpreter)
            try:
                child.proc.kill()  # type: ignore[union-attr]  # TerminateProcess on our own handle
            except OSError:
                pass

    def _close_log(self, child: Child) -> None:
        if child.job is not None:
            child.job.close()
            child.job = None
        if child.log_fh is not None:
            try:
                child.log_fh.close()
            except OSError:
                pass
            child.log_fh = None

    def _tail_error(self, name: str) -> str:
        path = self.settings.log_dir / f"{name}.out.log"
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 2048))
                data = f.read().decode("utf-8", "replace")
        except OSError:
            return ""
        lines = [ln.strip() for ln in data.splitlines() if ln.strip() and not ln.startswith("=====")]
        return redact(lines[-1])[:300] if lines else ""

    # ------------------------------------------------------------------ crash handling
    def _record_crash(self, child: Child, rc: int | None, *, hung: bool = False, error: str | None = None) -> None:
        mono = time.monotonic()
        child.crash_times.append(mono)
        while child.crash_times and mono - child.crash_times[0] > self.cfg.crashloop_window:
            child.crash_times.popleft()
        child.consecutive += 1
        if error is None:
            row = query_one("SELECT status, last_error FROM workers WHERE name=?", (child.name,))
            if hung:
                error = f"hang: heartbeat > {int(self.cfg.heartbeat_stale)} dtk"
            elif row is not None and row["status"] == "crashed" and row["last_error"]:
                error = row["last_error"]          # the worker reported its own reason
            else:
                error = f"exit {rc}: {self._tail_error(child.name)}".strip().rstrip(":")
        self._db_worker(child.name)
        execute("UPDATE workers SET restarts = restarts + 1 WHERE name=?", (child.name,))
        n = len(child.crash_times)
        if n >= self.cfg.crashloop_count:
            child.state = "crashloop"
            child.next_start = mono + self.cfg.crashloop_pause
            child.crash_times.clear()
            child.consecutive = 0
            self._db_worker(child.name, status="crashloop", pid=None, last_error=error)
            mins = max(1, round(self.cfg.crashloop_pause / 60))
            activity("supervisor", "crashloop", f"Worker {child.name} crash berulang, jeda {mins} menit: {error}",
                     level="error")
            log.error("%s crash-looping; pausing %.0fs (%s)", child.name, self.cfg.crashloop_pause, error)
            if not child.crashloop_notified:
                child.crashloop_notified = True
                notify(f"🚨 Worker *{child.name}* crash berulang ({self.cfg.crashloop_count}x dalam "
                       f"{round(self.cfg.crashloop_window / 60)} menit). Dijeda {mins} menit lalu dicoba lagi.\n"
                       f"Error terakhir: {error}")
            return
        delay = min(self.cfg.backoff_max, self.cfg.backoff_base * 2 ** (child.consecutive - 1))
        child.state = "backoff"
        child.next_start = mono + delay
        self._db_worker(child.name, status="crashed", pid=None, last_error=error)
        activity("supervisor", "crash", f"Worker {child.name} {('macet' if hung else 'berhenti')} "
                 f"({error}); restart dalam {delay:.0f} dtk", level="warning")
        log.warning("%s %s (%s); restart in %.1fs", child.name, "hung" if hung else "exited", error, delay)
        if n >= self.cfg.notify_after_crashes and not child.crash_notified:
            child.crash_notified = True
            notify(f"⚠️ Worker *{child.name}* sudah crash {n}x. Supervisor terus mencoba restart.\n"
                   f"Error terakhir: {error}")

    def _on_exit(self, child: Child, enabled: bool) -> None:
        rc = child.proc.returncode if child.proc is not None else None
        reason, child.stop_reason = child.stop_reason, None
        self._close_log(child)
        child.proc = None
        if reason == "shutdown":
            child.state = "stopped"
            return
        if reason == "disabled" or (reason is None and not enabled):
            child.state = "disabled"
            self._db_worker(child.name, status="disabled", pid=None)
            activity("supervisor", "disabled", f"Worker {child.name} dihentikan (modul nonaktif)")
            return
        if reason == "resume":
            child.state = "stopped"
            child.next_start = 0.0
            self._db_worker(child.name, status="stopped", pid=None)
            return
        self._record_crash(child, rc, hung=(reason == "hung"))

    def _is_hung(self, child: Child) -> bool:
        row = query_one("SELECT status, heartbeat_at FROM workers WHERE name=?", (child.name,))
        if row is None or row["status"] not in ("starting", "running"):
            return False
        candidates = [d for d in (parse_iso(row["heartbeat_at"]), child.started_wall, self.hb_floor) if d]
        if not candidates:
            return False
        age = (_now_wall() - max(candidates)).total_seconds()
        return age > self.cfg.heartbeat_stale

    def _external_alive(self, child: Child) -> bool:
        """A same-named worker that we did not start (e.g. manual `worker` run). Never touched."""
        if child.external_pid is None:
            return False
        if _is_starlight_worker(child.external_pid, child.name):
            return True
        child.external_pid = None
        return False

    # ------------------------------------------------------------------ main step
    def _step_child(self, child: Child, enabled: bool) -> None:
        mono = time.monotonic()
        if child.proc is not None and child.proc.poll() is not None:
            self._on_exit(child, enabled)
        if child.alive:
            if child.stop_reason:
                if mono >= child.stop_deadline:
                    self._kill(child)
                return
            if not enabled:
                self._begin_stop(child, "disabled", self.cfg.stop_grace)
                return
            if self._is_hung(child):
                activity("supervisor", "hung", f"Worker {child.name} tidak heartbeat > "
                         f"{int(self.cfg.heartbeat_stale)} dtk - direstart", level="warning")
                self._begin_stop(child, "hung", self.cfg.hung_kill_grace)
                return
            if child.consecutive and mono - child.started_mono > self.cfg.stable_after:
                child.consecutive = 0
                if child.crash_notified or child.crashloop_notified:
                    notify(f"✅ Worker *{child.name}* stabil kembali.")
                child.crash_notified = child.crashloop_notified = False
            return
        if not enabled:
            if child.state != "disabled":
                child.state = "disabled"
                self._db_worker(child.name, status="disabled", pid=None)
            return
        if child.state == "disabled":
            child.next_start = 0.0
            child.state = "stopped"
            activity("supervisor", "enabled", f"Modul {child.name} diaktifkan lagi - worker dijalankan")
        if self._external_alive(child):
            child.state = "external"
            return
        if mono >= child.next_start:
            self._spawn(child)

    def check_resume(self) -> bool:
        mono, wall = time.monotonic(), time.time()
        resumed = False
        if self._last_mono is not None and self._last_wall is not None:
            dm, dw = mono - self._last_mono, wall - self._last_wall
            if dm > self.cfg.loop_interval + self.cfg.resume_gap or (dw - dm) > self.cfg.resume_gap:
                resumed = True
                self._on_resume(max(dm, dw))
        self._last_mono, self._last_wall = mono, wall
        return resumed

    def _on_resume(self, gap: float) -> None:
        self.resumes += 1
        self.hb_floor = _now_wall()
        mins = gap / 60
        log.warning("loop gap %.0fs - assuming resume from sleep", gap)
        restarted = []
        for c in self.children.values():
            if c.name in self.cfg.network_workers and c.alive and not c.stop_reason:
                self._begin_stop(c, "resume", self.cfg.stop_grace)
                restarted.append(c.name)
        activity("supervisor", "resume", f"Laptop aktif lagi setelah jeda ~{mins:.0f} menit; restart: "
                 f"{', '.join(restarted) or '-'}", data={"gap_sec": round(gap)})
        notify(f"💤➡️ Laptop aktif lagi setelah jeda ~{mins:.0f} menit."
               + (f" Worker jaringan direstart: {', '.join(restarted)}." if restarted else ""))

    def step(self) -> None:
        self.check_resume()
        enabled = self._enabled_map()
        for child in self.children.values():
            try:
                self._step_child(child, enabled.get(child.name, True))
            except Exception:
                log.exception("supervising %s failed", child.name)
        self._flush_breaks()
        self._write_heartbeat()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Prepare (after the instance lock is held): files, stale rows."""
        migrate()
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.stop_file.unlink()
        except FileNotFoundError:
            pass
        self.pid_file.write_text(str(os.getpid()), encoding="ascii")
        for name, child in self.children.items():
            row = query_one("SELECT pid, status FROM workers WHERE name=?", (name,))
            if row and row["pid"] and row["status"] not in ("stopped", "disabled", "crashed", "crashloop"):
                if _is_starlight_worker(row["pid"], name):
                    child.external_pid = row["pid"]
                    log.warning("worker %s already running outside this supervisor (pid %s) - not starting "
                                "a duplicate", name, row["pid"])
                    activity("supervisor", "external", f"Worker {name} sudah jalan di luar supervisor "
                             f"(pid {row['pid']}); tidak digandakan", level="warning")
                    continue
                self._db_worker(name, status="stopped", pid=None)
        activity("supervisor", "start", f"Supervisor berjalan (pid {os.getpid()}), worker: "
                 f"{', '.join(self.children)}")

    def shutdown(self) -> None:
        alive = [c for c in self.children.values() if c.alive]
        for c in alive:
            c.stop_reason = "shutdown"
            c.state = "stopping"
            self._db_worker(c.name, status="stopping")
        self._pending_break.clear()
        if alive:
            log.info("stopping %d worker(s) gracefully", len(alive))
            winapi.send_ctrl_break([c.proc.pid for c in alive])  # type: ignore[union-attr]
            deadline = time.monotonic() + self.cfg.stop_grace
            while time.monotonic() < deadline and any(c.alive for c in alive):
                time.sleep(0.1)
            for c in alive:
                if c.alive:
                    self._kill(c)
            for c in alive:
                try:
                    c.proc.wait(timeout=5)  # type: ignore[union-attr]
                except (subprocess.TimeoutExpired, AttributeError):
                    pass
        for c in self.children.values():
            self._close_log(c)
            if c.proc is not None or c.state not in ("disabled", "external"):
                c.state = "stopped"
                c.proc = None
                try:
                    row = query_one("SELECT status FROM workers WHERE name=?", (c.name,))
                    if row is None or row["status"] != "disabled":
                        self._db_worker(c.name, status="stopped", pid=None)
                except Exception:
                    log.exception("cannot mark %s stopped", c.name)

    def run(self) -> int:
        inst = winapi.SingleInstance(self.cfg.mutex_name)
        try:
            got = inst.acquire()
        except OSError as e:
            print(f"Tidak bisa membuat kunci single-instance: {e}")
            return 1
        if not got:
            msg = ("Supervisor Starlight sudah berjalan - instance kedua tidak dijalankan. "
                   "Gunakan 'python -m starlight_agent status' atau 'stop'.")
            print(msg)
            log.warning("second supervisor instance refused")
            return EXIT_ALREADY_RUNNING
        awake = self.settings.keep_awake if self.cfg.keep_awake is None else self.cfg.keep_awake
        try:
            self.start()
            self._install_signals()
            if awake:
                winapi.keep_awake(True)
            log.info("supervisor running (pid %s)", os.getpid())
            while not self.stopping:
                t0 = time.monotonic()
                try:
                    self.step()
                except Exception:
                    log.exception("supervisor step failed")
                remaining = self.cfg.loop_interval - (time.monotonic() - t0)
                if remaining > 0:
                    self._stop_event.wait(remaining)
            log.info("stop requested")
            return 0
        finally:
            try:
                self.shutdown()
            except Exception:
                log.exception("shutdown failed")
            if awake:
                winapi.keep_awake(False)
            self._restore_signals()
            for p in (self.pid_file, self.stop_file):
                try:
                    p.unlink()
                except OSError:
                    pass
            try:
                activity("supervisor", "stop", "Supervisor berhenti dengan rapi")
            except Exception:
                pass
            inst.release()


def _is_starlight_worker(pid: int, name: str) -> bool:
    try:
        import psutil

        p = psutil.Process(int(pid))
        if p.pid == os.getpid():
            return False
        cmd = p.cmdline()
        return "starlight_agent" in " ".join(cmd) and "worker" in cmd and name in cmd
    except Exception:
        return False


# =============================================================================== CLI contract

def run_supervisor() -> int:
    return Supervisor().run()


def _pid_alive(pid: int) -> bool:
    try:
        import psutil

        return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def _read_pid(path: Path) -> int | None:
    try:
        txt = path.read_text(encoding="ascii").strip()
        return int(txt) if txt.isdigit() else None
    except OSError:
        return None


def request_stop(timeout: float = 60.0) -> int:
    settings = get_settings()
    pid_file, stop_file = _paths(settings)
    pid = _read_pid(pid_file)
    if pid is None or not _pid_alive(pid):
        print("Supervisor tidak sedang berjalan.")
        return 0
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    stop_file.write_text(utcnow(), encoding="ascii")
    print(f"Meminta supervisor (pid {pid}) berhenti...", flush=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_file.exists() or not _pid_alive(pid):
            print("Supervisor sudah berhenti.")
            return 0
        time.sleep(0.5)
    print(f"Supervisor belum berhenti setelah {timeout:.0f} detik (pid {pid}). Cek logs/supervisor.log.")
    return 1


def _age(ts: str | None) -> str:
    dt = parse_iso(ts) if ts else None
    if dt is None:
        return "-"
    sec = int((_now_wall() - dt).total_seconds())
    if sec < 120:
        return f"{sec}s"
    if sec < 7200:
        return f"{sec // 60}m"
    return f"{sec // 3600}h"


def _safe_print(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:
        enc = sys.stdout.encoding or "ascii"
        print(text.encode(enc, "replace").decode(enc, "replace"))


def status_text() -> str:
    settings = get_settings()
    migrate()
    out: list[str] = []
    pid = _read_pid(_paths(settings)[0])
    hb = get_setting("supervisor.heartbeat") or {}
    running = pid is not None and _pid_alive(pid)
    out.append(f"SUPERVISOR: {'RUNNING pid ' + str(pid) if running else 'NOT RUNNING'}"
               f"   heartbeat: {_age(hb.get('ts'))} ago")
    out.append("")
    hdr = f"{'WORKER':<14}{'STATUS':<11}{'PID':>7}  {'HB-AGE':>7}  {'RESTARTS':>8}  {'STATE':<16}LAST ERROR"
    out.append(hdr)
    out.append("-" * len(hdr))
    rows = {r["name"]: r for r in query("SELECT * FROM workers ORDER BY name")}
    enabled = {r["name"]: r["enabled"] for r in query("SELECT name, enabled FROM modules")}
    for name in sorted(set(WORKERS) | set(rows)):
        r = rows.get(name)
        if r is None:
            st = "disabled" if not enabled.get(name, 1) else "-"
            out.append(f"{name:<14}{st:<11}{'-':>7}  {'-':>7}  {'0':>8}  {'-':<16}")
            continue
        info = loads(r["info_json"], {}) or {}
        state = str(info.get("state", "-"))[:15]
        err = (r["last_error"] or "").replace("\n", " ")[:60]
        out.append(f"{name:<14}{r['status']:<11}{str(r['pid'] or '-'):>7}  {_age(r['heartbeat_at']):>7}  "
                   f"{r['restarts']:>8}  {state:<16}{err}")
    out.append("")
    t = query("SELECT module, status, COUNT(*) AS n FROM tasks WHERE status IN "
              "('queued','running','awaiting_confirmation') GROUP BY module, status ORDER BY module")
    out.append("TASKS AKTIF: " + (", ".join(f"{r['module']}/{r['status']}={r['n']}" for r in t) or "tidak ada"))
    robot = get_setting("robot.status")
    if robot:
        out.append(f"ROBOT TOKO: {robot.get('state', '?')} - {robot.get('summary', '')} "
                   f"(dicek {_age(robot.get('checked_at'))} lalu)")
    else:
        out.append("ROBOT TOKO: belum dicek (worker monitor belum jalan)")
    sysst = get_setting("system.stats")
    if sysst:
        mem = sysst.get("memory") or {}
        bat = sysst.get("battery")
        disks = ", ".join(f"{d.get('path')} {d.get('free_gb')}GB" for d in sysst.get("disks", []))
        out.append(f"SISTEM: CPU {sysst.get('cpu_percent')}%  RAM {mem.get('percent')}% "
                   f"(sisa {mem.get('available_mb')} MB)  disk bebas: {disks}"
                   + (f"  baterai {bat.get('percent')}% {'(charger)' if bat.get('plugged') else '(BATERAI)'}"
                      if bat else ""))
    last_bk = get_setting("backup.last")
    if last_bk:
        out.append(f"BACKUP TERAKHIR: {_age(last_bk.get('ts'))} lalu - {last_bk.get('path')}")
    return "\n".join(out)


def print_status() -> int:
    _safe_print(status_text())
    return 0
