"""Monitor tests - temp files only, never the real robot directory, no real network."""
from __future__ import annotations

import dataclasses
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from starlight_agent.config import get_settings
from starlight_agent.core.permissions import system_user
from starlight_agent.core.settings_store import get_setting, set_setting
from starlight_agent.db import query, to_iso
from starlight_agent.modules.monitor import robot, worker as mworker
from starlight_agent.modules.monitor.alerts import AlertManager, AlertSpec
from starlight_agent.modules.monitor.system import collect_system_stats, low_disks, on_battery
from starlight_agent.orchestrator.registry import CommandContext, CommandRegistry, NoParams

WIB = timezone(timedelta(hours=7))
NOW = datetime(2026, 12, 8, 21, 6, 0, tzinfo=WIB).astimezone(timezone.utc)


def line(dt_wib: datetime, msg: str) -> str:
    return f"[{dt_wib:%d/%m}, {dt_wib:%H.%M.%S}] {msg}"


def make_robot_dir(tmp_path: Path, lines: list[str]) -> Path:
    d = tmp_path / "fake_robot"
    (d / ".data").mkdir(parents=True)
    (d / ".data" / "robot.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return d


# ------------------------------------------------------------------------------- parsing

def test_parse_line_formats_and_year():
    ts, msg = robot.parse_line("[08/12, 21.05.26] Cek uang masuk: Chrome tidak menjawab: Page.enable", NOW)
    assert ts == datetime(2026, 12, 8, 14, 5, 26, tzinfo=timezone.utc)        # 21.05.26 WIB
    assert msg == "Cek uang masuk: Chrome tidak menjawab: Page.enable"
    jan = datetime(2027, 1, 1, 0, 30, tzinfo=timezone.utc)
    ts, _ = robot.parse_line("[31/12, 23.59.00] tutup tahun", jan)
    assert ts.year == 2026                                                    # year rolls back
    assert robot.parse_line("no timestamp here", NOW) == (None, "no timestamp here")
    assert robot.parse_line("[31/02, 10.00.00] invalid date", NOW)[0] is None


def test_read_tail_reads_only_end_and_releases_handle(tmp_path):
    p = tmp_path / "robot.log"
    p.write_text("".join(f"[08/12, 10.00.{i % 60:02d}] baris nomor {i}\n" for i in range(2000)), encoding="utf-8")
    lines = robot.read_tail(p, max_bytes=4096)
    assert lines[-1].endswith("baris nomor 1999")
    assert all(robot.LINE_RE.match(ln) for ln in lines)                      # partial first line dropped
    assert sum(len(ln) + 1 for ln in lines) <= 4096
    os.replace(p, tmp_path / "robot.log.1")                                   # rotation-by-rename still works
    assert (tmp_path / "robot.log.1").exists()


def test_analyze_and_assess_states():
    base = datetime(2026, 12, 8, 21, 0, tzinfo=WIB)
    burst = [line(base + timedelta(seconds=36 * i), "Cek uang masuk: Chrome tidak menjawab: Page.enable")
             for i in range(8)]
    a = robot.analyze_log(burst, NOW)
    assert a["errors_recent"] == 8 and a["chrome_unresponsive_recent"] == 8
    assert robot.assess(True, [{"pid": 1}], a, {"ok": False}, 10)[0] == "stuck"
    assert "macet" in robot.assess(True, [{"pid": 1}], a, None, 10)[1]

    old = [line(base - timedelta(hours=2), "Cek uang masuk: gagal koneksi") for _ in range(10)]
    a2 = robot.analyze_log(old, NOW)
    assert a2["errors_recent"] == 0 and a2["age_min"] > 100
    assert robot.assess(True, [{"pid": 1}], a2, None, 10)[0] == "quiet"     # stale alone is not an alarm

    few = [line(base + timedelta(minutes=5), "gagal sekali"), line(base + timedelta(minutes=5), "order sukses")]
    a3 = robot.analyze_log(few, NOW)
    assert robot.assess(True, [{"pid": 1}], a3, None, 10)[0] == "ok"
    assert robot.assess(True, [], a3, None, 10)[0] == "down"
    assert robot.assess(False, [], {}, None, 10)[0] == "not_installed"


def test_collect_robot_status_with_fakes(tmp_path):
    base = datetime(2026, 12, 8, 21, 0, tzinfo=WIB)
    d = make_robot_dir(tmp_path, [line(base + timedelta(seconds=30 * i), "Chrome tidak menjawab: Page.enable")
                                  for i in range(6)])
    settings = dataclasses.replace(get_settings(), robot_dir=d)
    st = robot.collect_robot_status(settings, NOW, proc_finder=lambda _d: [{"pid": 4242, "cmdline": "node robot.mjs"}],
                                    cdp_checker=lambda: {"ok": False, "error": "ConnectError"})
    assert st["state"] == "stuck" and st["process_alive"] and st["log"]["exists"]
    assert st["log"]["errors_recent"] == 6
    before = sorted(p.name for p in d.rglob("*"))
    robot.collect_robot_status(settings, NOW, proc_finder=lambda _d: [], cdp_checker=None)
    assert sorted(p.name for p in d.rglob("*")) == before                    # nothing written into robot dir
    missing = dataclasses.replace(get_settings(), robot_dir=tmp_path / "nope")
    assert robot.collect_robot_status(missing, NOW, proc_finder=lambda _d: [], cdp_checker=None)["state"] == \
        "not_installed"


def test_find_robot_processes_ignores_unrelated(tmp_path):
    assert robot.find_robot_processes(tmp_path / "no_robot_here") == []
    assert robot._within(os.path.normcase(r"F:\a\starlight\x"), os.path.normcase(r"F:\a\starlight"))
    assert not robot._within(os.path.normcase(r"F:\a\starlight-agent"), os.path.normcase(r"F:\a\starlight"))


def test_check_cdp_localhost_only_with_mock():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url)
        return httpx.Response(200, json={"Browser": "Chrome/140.0", "webSocketDebuggerUrl": "ws://secret"})
    res = robot.check_cdp(transport=httpx.MockTransport(handler))
    assert res == {"ok": True, "browser": "Chrome/140.0"}                     # ws url never stored
    assert seen[0].host == "127.0.0.1" and seen[0].port == 9333 and seen[0].path == "/json/version"

    def down(req):
        raise httpx.ConnectError("refused")
    assert robot.check_cdp(transport=httpx.MockTransport(down))["ok"] is False


# ------------------------------------------------------------------------------- alerts

def test_alert_dedupe_repeat_and_recovery():
    am = AlertManager(repeat_minutes=30)
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    spec = lambda active: [AlertSpec("k", active, "ALERT", "RECOVERED")]  # noqa: E731
    assert am.evaluate(spec(True), t0) == ["ALERT"]
    assert am.evaluate(spec(True), t0 + timedelta(minutes=10)) == []
    assert am.evaluate(spec(True), t0 + timedelta(minutes=29)) == []
    assert am.evaluate(spec(True), t0 + timedelta(minutes=31)) == ["ALERT"]
    assert am.evaluate(spec(False), t0 + timedelta(minutes=32)) == ["RECOVERED"]
    assert am.evaluate(spec(False), t0 + timedelta(minutes=33)) == []
    # min_count: needs 2 consecutive observations; a single blip neither alerts nor "recovers"
    s2 = lambda active: [AlertSpec("m", active, "DOWN", "UP", min_count=2)]  # noqa: E731
    assert am.evaluate(s2(True), t0) == []
    assert am.evaluate(s2(False), t0 + timedelta(minutes=1)) == []
    assert am.evaluate(s2(True), t0 + timedelta(minutes=2)) == []
    assert am.evaluate(s2(True), t0 + timedelta(minutes=3)) == ["DOWN"]
    # state persisted across manager instances (monitor restart)
    assert AlertManager().evaluate(s2(True), t0 + timedelta(minutes=4)) == []


def fake_stats(plugged=True, free_gb=50.0):
    return {"checked_at": to_iso(NOW), "cpu_percent": 12.0,
            "memory": {"total_mb": 8000, "used_mb": 6000, "available_mb": 2000, "percent": 75.0},
            "disks": [{"path": "C:\\", "total_gb": 250.0, "free_gb": free_gb, "percent": 80.0}],
            "battery": {"percent": 76, "plugged": plugged}}


def test_system_stats_shape_and_helpers():
    st = collect_system_stats(get_settings())
    assert {"cpu_percent", "memory", "disks", "battery"} <= set(st)
    assert st["disks"] and st["memory"]["total_mb"] > 0
    assert on_battery(fake_stats(plugged=False)) and not on_battery(fake_stats())
    assert low_disks(fake_stats(free_gb=1.5)) and not low_disks(fake_stats())


async def test_monitor_worker_check_once_alerts_and_dedupes(tmp_path, monkeypatch):
    d = make_robot_dir(tmp_path, [line(datetime(2026, 12, 8, 21, 0, tzinfo=WIB), "order sukses")])
    settings = dataclasses.replace(get_settings(), robot_dir=d)
    procs: list[dict] = []
    monkeypatch.setattr(mworker, "collect_robot_status",
                        lambda s, now: robot.collect_robot_status(s, now, proc_finder=lambda _d: list(procs),
                                                                  cdp_checker=None))
    stats = {"v": fake_stats(plugged=False, free_gb=1.0)}
    monkeypatch.setattr(mworker, "collect_system_stats", lambda s, i=None: stats["v"])
    w = mworker.MonitorWorker(settings=settings)
    await w.setup()

    r1 = w.check_once(NOW)                                 # robot down (1st), battery (1st), low disk
    assert r1["robot"]["state"] == "down"
    assert len(r1["sent"]) == 1 and "Disk hampir penuh" in r1["sent"][0]
    r2 = w.check_once(NOW + timedelta(minutes=1))          # down + battery confirmed (min_count 2)
    assert any("Robot toko mati" in m for m in r2["sent"]) and any("baterai" in m for m in r2["sent"])
    assert w.check_once(NOW + timedelta(minutes=2))["sent"] == []                     # de-duplicated
    procs.append({"pid": 1, "cmdline": "node robot.mjs"})
    stats["v"] = fake_stats()
    r4 = w.check_once(NOW + timedelta(minutes=3))
    assert len(r4["sent"]) == 3                            # three recoveries
    assert get_setting("robot.status")["state"] in ("ok", "quiet")
    assert get_setting("system.stats")["cpu_percent"] == 12.0
    texts = [r["text"] for r in query("SELECT text FROM notifications ORDER BY id")]
    assert len(texts) == 3                                 # one outbox message per check that had alerts
    set_setting("robot.alerts", False)
    procs.clear()
    for i in range(3):
        assert w.check_once(NOW + timedelta(minutes=10 + i))["sent"] == []
    assert w.info["state"] == "down"


# ------------------------------------------------------------------------------- commands

def _ctx(settings=None):
    return CommandContext(user=system_user(), settings=settings or get_settings())


def test_commands_registered():
    from starlight_agent.modules.monitor import commands

    reg = CommandRegistry()
    commands.register(reg)
    names = {c.name for c in reg.all()}
    assert names == {"robot.status", "system.health", "system.backup"}
    for c in reg.all():
        assert c.module == "core" and not c.destructive and len(c.examples) >= 2 and c.keywords


async def test_robot_status_command_uses_stored_then_live(tmp_path, monkeypatch):
    from starlight_agent.modules.monitor import commands

    st = robot.collect_robot_status(dataclasses.replace(get_settings(), robot_dir=make_robot_dir(
        tmp_path, [line(datetime(2026, 12, 8, 21, 0, tzinfo=WIB), "order sukses")])),
        datetime.now(timezone.utc), proc_finder=lambda _d: [{"pid": 77, "cmdline": "node robot.mjs"}],
        cdp_checker=lambda: {"ok": True, "browser": "Chrome"})
    set_setting("robot.status", st)
    res = await commands.robot_status(_ctx(), NoParams())
    assert "Robot toko" in res.text and "pid 77" in res.text and "Dicek langsung" not in res.text

    st["checked_at"] = to_iso(datetime.now(timezone.utc) - timedelta(hours=1))
    set_setting("robot.status", st)
    live = dict(st, checked_at=to_iso(datetime.now(timezone.utc)), state="down", processes=[],
                summary="proses robot (node robot.mjs) tidak berjalan")
    monkeypatch.setattr(commands, "collect_robot_status", lambda s: live)
    res = await commands.robot_status(_ctx(), NoParams())
    assert "mati" in res.text and "Dicek langsung" in res.text


async def test_system_health_command(monkeypatch):
    from starlight_agent.modules.monitor import commands

    monkeypatch.setattr(commands, "collect_system_stats", lambda s, i=None: fake_stats(plugged=False))
    res = await commands.system_health(_ctx(), NoParams())
    assert "CPU: 12.0%" in res.text and "TIDAK dicas" in res.text and "Supervisor" in res.text
    assert res.data["stats"]["battery"]["plugged"] is False


async def test_system_backup_command():
    from starlight_agent.modules.monitor import commands

    res = await commands.system_backup(_ctx(), NoParams())
    assert "Backup database selesai" in res.text and res.data["path"].endswith(".db")
