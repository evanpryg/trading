"""Online SQLite backups (safe while every worker keeps writing - WAL + sqlite3 backup API)."""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from ..config import get_settings
from ..db import connect, utcnow
from .activity import activity
from .settings_store import set_setting

log = logging.getLogger("backup")

KEEP = 14
PREFIX = "starlight-"


def backup_dir() -> Path:
    return get_settings().data_dir / "backups"


def list_backups(directory: Path | None = None) -> list[Path]:
    d = directory or backup_dir()
    if not d.is_dir():
        return []
    return sorted(p for p in d.glob(f"{PREFIX}*.db") if p.is_file())


def prune(directory: Path | None = None, keep: int = KEEP) -> list[Path]:
    """Delete all but the newest ``keep`` backups (names sort chronologically)."""
    files = list_backups(directory)
    victims = files[:-keep] if keep > 0 else files
    for p in victims:
        try:
            p.unlink()
        except OSError as e:
            log.warning("cannot delete old backup %s: %s", p.name, e)
    return victims


def _local_date() -> str:
    from ..modules.monitor.robot import now_wib  # late import: monitor owns the WIB helper

    return now_wib().date().isoformat()


def backup_now(keep: int = KEEP) -> str:
    """Copy the live DB to data/backups/starlight-YYYYmmdd-HHMMSS.db, verify it, prune old ones.

    Returns the path of the new backup. Raises RuntimeError if the copy fails integrity_check.
    """
    settings = get_settings()
    out_dir = backup_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    final = out_dir / f"{PREFIX}{stamp}.db"
    n = 1
    while final.exists():
        final = out_dir / f"{PREFIX}{stamp}-{n}.db"
        n += 1
    partial = final.with_name(final.name + ".partial")
    t0 = time.monotonic()
    src = connect(settings.db_path)
    try:
        dst = sqlite3.connect(str(partial))
        try:
            src.backup(dst, pages=1024, sleep=0.005)
            dst.execute("PRAGMA journal_mode=DELETE")  # self-contained single file
            check = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()
    if check != "ok":
        try:
            partial.unlink()
        except OSError:
            pass
        activity("core", "backup", f"Backup GAGAL integrity_check: {check}", level="error")
        raise RuntimeError(f"backup integrity_check failed: {check}")
    os.replace(partial, final)
    for stale in out_dir.glob("*.partial"):
        if stale != partial:
            try:
                stale.unlink()
            except OSError:
                pass
    removed = prune(out_dir, keep)
    size = final.stat().st_size
    info = {"ts": utcnow(), "path": str(final), "size": size, "local_date": _local_date(),
            "seconds": round(time.monotonic() - t0, 2), "pruned": len(removed)}
    set_setting("backup.last", info, by="core")
    activity("core", "backup", f"Backup database selesai: {final.name} ({size // 1024} KB)", data=info)
    log.info("backup written: %s (%d bytes, pruned %d)", final, size, len(removed))
    return str(final)
