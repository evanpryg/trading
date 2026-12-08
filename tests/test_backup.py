import sqlite3
from pathlib import Path

from starlight_agent.config import get_settings
from starlight_agent.core import backup
from starlight_agent.core.settings_store import get_setting, set_setting
from starlight_agent.db import query_one


def test_backup_creates_valid_copy_and_records_it():
    set_setting("probe.value", {"x": 42})
    path = Path(backup.backup_now())
    assert path.parent == get_settings().data_dir / "backups"
    assert path.name.startswith("starlight-") and path.suffix == ".db"
    con = sqlite3.connect(str(path))
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        row = con.execute("SELECT value_json FROM system_settings WHERE key='probe.value'").fetchone()
        assert row and '"x":42' in row[0]
    finally:
        con.close()
    last = get_setting("backup.last")
    assert last["path"] == str(path) and last["size"] > 0 and last["local_date"]
    assert query_one("SELECT 1 FROM activity_logs WHERE action='backup'")
    assert not list(path.parent.glob("*.partial"))


def test_backup_prunes_to_newest_14():
    d = backup.backup_dir()
    d.mkdir(parents=True, exist_ok=True)
    for i in range(20):
        (d / f"starlight-20200101-0000{i:02d}.db").write_bytes(b"old")
    (d / "unrelated.txt").write_text("keep me")
    newest = Path(backup.backup_now())
    files = backup.list_backups()
    assert len(files) == 14
    assert newest in files
    assert (d / "starlight-20200101-000019.db") in files          # newest of the old ones survive
    assert not (d / "starlight-20200101-000000.db").exists()
    assert (d / "unrelated.txt").exists()


def test_two_backups_same_second_do_not_collide():
    a, b = backup.backup_now(), backup.backup_now()
    assert a != b and Path(a).exists() and Path(b).exists()
