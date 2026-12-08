"""Test-only fake worker processes for the supervisor tests.

usage: python fake_workers.py <mode> <name> <marker_dir>
  ok     heartbeat every 0.2 s; CTRL_BREAK/SIGTERM -> write <name>.graceful, status stopped, exit 0
  crash  print an error and exit 1 immediately
  hang   write one heartbeat then block forever, ignoring CTRL_BREAK/SIGTERM (must be killed)
  deaf   heartbeats like 'ok' but ignores CTRL_BREAK/SIGTERM (must be killed at shutdown)
Uses plain sqlite3 on $STARLIGHT_DB_PATH (no starlight_agent import -> starts fast).
"""
import os
import signal
import sqlite3
import sys
import time
from datetime import datetime, timezone


def main() -> int:
    mode, name, mdir = sys.argv[1:4]
    with open(os.path.join(mdir, f"{name}.starts"), "a") as f:
        f.write(f"{os.getpid()}\n")
    if mode == "crash":
        print(f"RuntimeError: boom from {name}", file=sys.stderr, flush=True)
        return 1
    conn = sqlite3.connect(os.environ["STARLIGHT_DB_PATH"], timeout=30, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=30000")

    def upd(status: str) -> None:
        conn.execute("UPDATE workers SET status=?, heartbeat_at=?, pid=? WHERE name=?",
                     (status, datetime.now(timezone.utc).isoformat(), os.getpid(), name))

    stop: list[int] = []
    sigs = [getattr(signal, s) for s in ("SIGBREAK", "SIGTERM", "SIGINT") if hasattr(signal, s)]
    for s in sigs:
        signal.signal(s, signal.SIG_IGN if mode in ("hang", "deaf") else (lambda *a: stop.append(1)))
    upd("running")
    if mode == "hang":
        while True:
            time.sleep(1)
    while not stop:
        upd("running")
        time.sleep(0.2)
    with open(os.path.join(mdir, f"{name}.graceful"), "a") as f:
        f.write(f"{os.getpid()}\n")
    upd("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
