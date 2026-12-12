"""CLI entry point:  python -m starlight_agent <command>

  migrate                 apply database migrations
  supervisor              run the supervisor (starts/monitors all workers) - the 24/7 entry point
  worker <name>           run a single worker in the foreground (debugging)
  stop                    ask a running supervisor to shut down gracefully
  status                  print workers / tasks / robot status
  backup                  make an online SQLite backup now
  telegram-login          interactive first login of the Telegram user-client (creates .session)
  backtest [--days N]     replay stored signals against historical candles (paper only)
  lab fetch|backtest|forward|regimes   Strategy Lab (purbayasadewa.id daily bars, strategy simulation)
"""
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="starlight_agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate")
    sub.add_parser("supervisor")
    w = sub.add_parser("worker")
    w.add_argument("name")
    sub.add_parser("stop")
    sub.add_parser("status")
    sub.add_parser("backup")
    sub.add_parser("telegram-login")
    bt = sub.add_parser("backtest")
    bt.add_argument("--days", type=int, default=30)
    bt.add_argument("--group", type=int, default=None)
    lab = sub.add_parser("lab")
    lab.add_argument("action", choices=["fetch", "backtest", "forward", "regimes"])
    args = ap.parse_args(argv)

    from .core.logging_setup import setup_logging

    if args.cmd == "migrate":
        setup_logging("cli")
        from .db import migrate
        applied = migrate()
        print("applied:", applied or "nothing (up to date)")
        return 0
    if args.cmd == "worker":
        from .workers.base import run_worker
        from .workers.registry import WORKERS, load_worker_class
        if args.name not in WORKERS:
            print(f"unknown worker {args.name}; known: {', '.join(WORKERS)}", file=sys.stderr)
            return 2
        setup_logging(args.name, console=bool(sys.stdout and sys.stdout.isatty()))
        return run_worker(load_worker_class(args.name))
    if args.cmd == "supervisor":
        setup_logging("supervisor")
        from .supervisor.main import run_supervisor
        return run_supervisor()
    if args.cmd == "stop":
        from .supervisor.main import request_stop
        return request_stop()
    if args.cmd == "status":
        setup_logging("cli", console=False)
        from .supervisor.main import print_status
        return print_status()
    if args.cmd == "backup":
        setup_logging("cli")
        from .core.backup import backup_now
        print(backup_now())
        return 0
    if args.cmd == "telegram-login":
        setup_logging("cli")
        from .modules.telegram.login import interactive_login
        return interactive_login()
    if args.cmd == "backtest":
        setup_logging("cli")
        from .modules.paper.backtest import run_backtest_cli
        return run_backtest_cli(days=args.days, group=args.group)
    if args.cmd == "lab":
        setup_logging("cli")
        return _lab_cli(args.action)
    return 2


def _lab_cli(action: str) -> int:
    import asyncio
    from .db import migrate
    migrate()
    from .modules.lab import evaluate as E, service as S
    if action == "fetch":
        res = asyncio.run(S.refresh_and_record())
        print(res)
    elif action == "regimes":
        print(asyncio.run(S.ensure_history()) or "riwayat sudah ada")
        r = S.regime_result(force=True)
        print(S.format_regimes(r) if r else "riwayat belum tersedia")
    elif action == "backtest":
        print(S.format_backtest(E.backtest()))
    else:
        start, end = S.ensure_forward_window()
        print(S.format_forward(E.forward(start), end))
    return 0


if __name__ == "__main__":
    sys.exit(main())
