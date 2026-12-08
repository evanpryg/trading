"""DashboardWorker: serves the dashboard with uvicorn inside the worker's own asyncio loop.

* Host is forced to 127.0.0.1 whatever the settings say (never 0.0.0.0).
* Without a dashboard token of >= 16 characters configured() returns a reason and the worker idles
  (heartbeats, state 'not_configured') instead of serving without auth.
* A bind failure (port in use) does not crash-loop the process: the worker records the error in
  info['state']='error' and retries with backoff while it keeps heartbeating.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging

from ..workers.base import Worker
from .auth import token_problem

BIND_HOST = "127.0.0.1"


def _quiet_server_class():
    import uvicorn

    class QuietServer(uvicorn.Server):
        """uvicorn.Server that leaves process signal handling to the Worker base class."""

        def install_signal_handlers(self) -> None:  # older uvicorn
            return None

        @contextlib.contextmanager
        def capture_signals(self):  # uvicorn >= 0.29
            yield

    return QuietServer


class DashboardWorker(Worker):
    name = "dashboard"
    consumes_tasks = False
    tick_interval = 0
    retry_max_sec = 300

    def __init__(self, settings=None):
        super().__init__(settings)
        self.server = None

    def configured(self) -> str | None:
        problem = token_problem(self.settings.dashboard_token)
        if problem:
            return problem
        try:
            import fastapi  # noqa: F401
            import uvicorn  # noqa: F401
        except ImportError as e:  # pragma: no cover
            return f"Dependensi dashboard tidak terpasang: {e.name}"
        return None

    @property
    def host(self) -> str:
        if self.settings.dashboard_host != BIND_HOST:
            self.log.warning("dashboard_host %r ignored - the dashboard only binds to %s",
                             self.settings.dashboard_host, BIND_HOST)
        return BIND_HOST

    def build_config(self):
        import uvicorn

        from .app import create_app

        return uvicorn.Config(
            create_app(self.settings), host=self.host, port=int(self.settings.dashboard_port),
            log_level="warning", access_log=False, lifespan="off", server_header=False,
            date_header=False, proxy_headers=False, timeout_graceful_shutdown=5,
        )

    def extra_loops(self) -> list:
        return [self._serve_forever()]

    async def _run_server(self, server) -> None:
        try:
            await server.serve()
        except SystemExit as e:  # uvicorn calls sys.exit(1) when it cannot bind; never let it kill the loop
            raise RuntimeError(f"server exited ({e.code}) - port {self.settings.dashboard_port} in use?") from None

    async def _serve_forever(self) -> None:
        delay = 5.0
        url = f"http://{BIND_HOST}:{self.settings.dashboard_port}"
        while not self.stop_event.is_set():
            server = _quiet_server_class()(self.build_config())
            self.server = server
            serve_task = asyncio.create_task(self._run_server(server))
            stop_task = asyncio.create_task(self.stop_event.wait())
            started_task = asyncio.create_task(self._mark_started(server, url))
            done, _ = await asyncio.wait({serve_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            started_task.cancel()
            if stop_task in done:
                server.should_exit = True
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(serve_task, timeout=10)
                return
            stop_task.cancel()
            err = serve_task.exception() if not serve_task.cancelled() else None
            reason = f"{type(err).__name__}: {err}" if err else "server berhenti tanpa sebab"
            self.log.error("dashboard server stopped: %s - retry in %.0fs", reason, delay)
            self.info.update({"state": "error", "error": reason[:300], "url": url})
            await self._sleep(delay)
            delay = min(self.retry_max_sec, delay * 2)

    async def _mark_started(self, server, url: str) -> None:
        while not server.started:
            await asyncio.sleep(0.1)
        self.info.update({"state": "ok", "url": url})
        self.info.pop("error", None)
        logging.getLogger(self.name).info("dashboard serving on %s", url)
