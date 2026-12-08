"""Supervisor tests with fast fake worker processes (tests/fake_workers.py)."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import psutil
import pytest

from starlight_agent.config import get_settings
from starlight_agent.core.settings_store import get_setting, set_module_enabled
from starlight_agent.db import execute, query, query_one, utcnow
from starlight_agent.supervisor import main as supmain
from starlight_agent.supervisor import winapi
from starlight_agent.supervisor.main import Child, Supervisor, SupervisorConfig

FAKE = str(Path(__file__).with_name("fake_workers.py"))


def make_cfg(tmp_path: Path, modes: dict[str, str], **kw) -> SupervisorConfig:
    base = dict(loop_interval=0.1, backoff_base=0.2, backoff_max=1.0, crashloop_count=5, crashloop_window=60,
                crashloop_pause=30, heartbeat_stale=30.0, hung_kill_grace=1.0, stop_grace=8.0, resume_gap=30,
                stable_after=300, mutex_name=f"Local\\StarlightTest-{uuid.uuid4().hex}",
                workers=tuple(modes), keep_awake=False, install_signals=False,
                spawn_cmd=lambda n: [sys.executable, FAKE, modes[n], n, str(tmp_path)])
    base.update(kw)
    return SupervisorConfig(**base)


def starts(tmp_path: Path, name: str) -> list[int]:
    p = tmp_path / f"{name}.starts"
    return [int(x) for x in p.read_text().split()] if p.exists() else []


def graceful(tmp_path: Path, name: str) -> list[int]:
    p = tmp_path / f"{name}.graceful"
    return [int(x) for x in p.read_text().split()] if p.exists() else []


def drive(sup: Supervisor, until, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        sup.step()
        if until():
            return True
        time.sleep(sup.cfg.loop_interval)
    return False


def db_status(name: str) -> str | None:
    r = query_one("SELECT status FROM workers WHERE name=?", (name,))
    return r["status"] if r else None


@pytest.fixture
def started():
    sups: list[Supervisor] = []

    def _make(cfg: SupervisorConfig) -> Supervisor:
        sup = Supervisor(get_settings(), cfg)
        sup.start()
        sups.append(sup)
        return sup

    yield _make
    for s in sups:
        s.cfg.stop_grace = 2.0
        s.shutdown()


# ------------------------------------------------------------------------------------------------

def test_backoff_ladder_is_exponential_and_capped(tmp_path):
    sup = Supervisor(get_settings(), make_cfg(tmp_path, {"x": "ok"}, backoff_base=2, backoff_max=120,
                                              crashloop_count=99))
    child = Child("x")
    delays = []
    for _ in range(8):
        sup._record_crash(child, 1, error="boom")
        delays.append(round(child.next_start - child.crash_times[-1]))
    assert delays == [2, 4, 8, 16, 32, 64, 120, 120]
    assert child.state == "backoff" and db_status("x") == "crashed"
    assert query_one("SELECT restarts FROM workers WHERE name='x'")["restarts"] == 8


def test_crash_is_restarted_with_backoff(tmp_path, started):
    sup = started(make_cfg(tmp_path, {"fake_crash": "crash"}))
    assert drive(sup, lambda: sup.children["fake_crash"].consecutive >= 3, 20)
    row = query_one("SELECT * FROM workers WHERE name='fake_crash'")
    assert row["restarts"] >= 2
    assert "boom" in (row["last_error"] or "")          # tail of logs/<name>.out.log
    assert (get_settings().log_dir / "fake_crash.out.log").exists()
    assert len(starts(tmp_path, "fake_crash")) >= 3
    acts = query("SELECT * FROM activity_logs WHERE module='supervisor' AND action='crash'")
    assert len(acts) >= 2
    # repeated crashes -> owners notified exactly once
    notes = query("SELECT text FROM notifications WHERE text LIKE '%fake_crash%'")
    assert len(notes) == 1 and "crash 3x" in notes[0]["text"]


def test_crashloop_detected_paused_and_notified_once(tmp_path, started):
    sup = started(make_cfg(tmp_path, {"fake_loop": "crash"}, backoff_base=0.05, backoff_max=0.1,
                           crashloop_count=3, notify_after_crashes=99))
    assert drive(sup, lambda: sup.children["fake_loop"].state == "crashloop", 20)
    assert db_status("fake_loop") == "crashloop"
    n = len(starts(tmp_path, "fake_loop"))
    assert n == 3
    drive(sup, lambda: False, 1.0)                       # paused: nothing restarted
    assert len(starts(tmp_path, "fake_loop")) == n
    notes = query("SELECT text FROM notifications WHERE text LIKE '%crash berulang%'")
    assert len(notes) == 1
    assert query("SELECT 1 FROM activity_logs WHERE action='crashloop'")


def test_stale_heartbeat_is_killed_and_restarted(tmp_path, started):
    sup = started(make_cfg(tmp_path, {"fake_hang": "hang"}, heartbeat_stale=1.0, hung_kill_grace=0.5))
    assert drive(sup, lambda: len(starts(tmp_path, "fake_hang")) >= 2, 20)
    first = starts(tmp_path, "fake_hang")[0]
    assert not psutil.pid_exists(first) or psutil.Process(first).status() == psutil.STATUS_ZOMBIE
    assert query("SELECT 1 FROM activity_logs WHERE action='hung'")
    assert "hang" in query_one("SELECT last_error FROM workers WHERE name='fake_hang'")["last_error"]


def test_disabled_module_is_stopped_gracefully_and_reenabled(tmp_path, started):
    execute("INSERT INTO modules(name, enabled, description, updated_at) VALUES ('fake_ok', 1, 't', ?)", (utcnow(),))
    sup = started(make_cfg(tmp_path, {"fake_ok": "ok"}))
    assert drive(sup, lambda: db_status("fake_ok") == "running", 15)
    set_module_enabled("fake_ok", False)
    assert drive(sup, lambda: sup.children["fake_ok"].state == "disabled", 15)
    assert graceful(tmp_path, "fake_ok")                 # got CTRL_BREAK and exited cleanly
    assert db_status("fake_ok") == "disabled"
    drive(sup, lambda: False, 0.5)
    assert len(starts(tmp_path, "fake_ok")) == 1         # not restarted while disabled
    assert query_one("SELECT restarts FROM workers WHERE name='fake_ok'")["restarts"] == 0
    set_module_enabled("fake_ok", True)
    assert drive(sup, lambda: len(starts(tmp_path, "fake_ok")) == 2 and sup.children["fake_ok"].alive, 15)


def test_resume_from_sleep_restarts_network_workers(tmp_path, started):
    sup = started(make_cfg(tmp_path, {"net": "ok", "local": "ok"}, network_workers=frozenset({"net"})))
    assert drive(sup, lambda: db_status("net") == "running" and db_status("local") == "running", 15)
    sup._last_mono -= 120                                # simulate a 2-minute loop gap (sleep)
    sup._last_wall -= 120
    assert drive(sup, lambda: len(starts(tmp_path, "net")) == 2 and sup.children["net"].alive, 20)
    assert sup.resumes == 1
    assert len(starts(tmp_path, "local")) == 1
    assert query("SELECT 1 FROM activity_logs WHERE action='resume'")
    assert query("SELECT 1 FROM notifications WHERE text LIKE '%aktif lagi%'")
    assert query_one("SELECT restarts FROM workers WHERE name='net'")["restarts"] == 0   # not a crash


def test_stop_file_graceful_shutdown_and_only_own_children(tmp_path, capsys):
    # an unrelated process the supervisor must never touch, even if a stale DB row points at it
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        execute("INSERT INTO workers(name, pid, status) VALUES ('w1', ?, 'running')", (other.pid,))
        cfg = make_cfg(tmp_path, {"w1": "ok", "w2": "ok", "w3": "deaf"}, stop_grace=4.0)
        sup = Supervisor(get_settings(), cfg)
        rc: list[int] = []
        th = threading.Thread(target=lambda: rc.append(sup.run()), daemon=True)
        th.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not all(db_status(n) == "running" for n in ("w1", "w2", "w3")):
            time.sleep(0.1)
        assert all(db_status(n) == "running" for n in ("w1", "w2", "w3"))
        assert sup.pid_file.read_text() == str(os.getpid())
        child_pids = [sup.children[n].proc.pid for n in ("w1", "w2", "w3")]
        assert other.pid not in child_pids

        assert supmain.request_stop(timeout=30) == 0     # creates data/supervisor.stop and waits
        th.join(30)
        assert not th.is_alive() and rc == [0]
        assert "berhenti" in capsys.readouterr().out
        assert graceful(tmp_path, "w1") and graceful(tmp_path, "w2")   # CTRL_BREAK honoured
        assert not graceful(tmp_path, "w3")                             # deaf one was killed
        for pid in child_pids:
            assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
        assert all(db_status(n) == "stopped" for n in ("w1", "w2", "w3"))
        assert not sup.pid_file.exists() and not sup.stop_file.exists()
        assert other.poll() is None                      # unrelated process untouched
    finally:
        other.kill()
        other.wait()


def test_second_instance_refused(tmp_path, capsys):
    cfg = make_cfg(tmp_path, {"solo": "ok"})
    holder = winapi.SingleInstance(cfg.mutex_name)
    assert holder.acquire()
    try:
        assert Supervisor(get_settings(), cfg).run() == supmain.EXIT_ALREADY_RUNNING
        assert "sudah berjalan" in capsys.readouterr().out
        assert starts(tmp_path, "solo") == []            # nothing spawned
        again = winapi.SingleInstance(cfg.mutex_name)
        assert not again.acquire()
    finally:
        holder.release()
    fresh = winapi.SingleInstance(cfg.mutex_name)
    assert fresh.acquire()
    fresh.release()


def test_request_stop_when_not_running(capsys):
    assert supmain.request_stop(timeout=1) == 0
    assert "tidak sedang berjalan" in capsys.readouterr().out
    assert not (get_settings().data_dir / "supervisor.stop").exists()


def test_out_log_rotation(tmp_path):
    sup = Supervisor(get_settings(), make_cfg(tmp_path, {"big": "ok"}))
    log_dir = get_settings().log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    p = log_dir / "big.out.log"
    p.write_bytes(b"x" * (supmain.OUT_LOG_MAX_BYTES + 1))
    assert sup._out_log("big") == p
    assert not p.exists() and (log_dir / "big.out.log.1").exists()


def test_default_spawn_command_and_flags():
    cmd = supmain.default_spawn_cmd("market")
    assert cmd == [sys.executable, "-m", "starlight_agent", "worker", "market"]
    if os.name == "nt":
        assert winapi.child_creationflags() == (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)
    sup = Supervisor(get_settings())
    assert set(sup.children) == set(supmain.WORKERS)


@pytest.mark.skipif(os.name != "nt", reason="Windows API")
def test_keep_awake_and_job_object():
    assert winapi.keep_awake(True)
    assert winapi.keep_awake(False)
    job = winapi.JobObject()
    assert job.active
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert job.assign(p)
        job.close()                                      # kill-on-close
        assert p.wait(10) is not None
    finally:
        if p.poll() is None:
            p.kill()
    # terminate() kills the whole tree: a grandchild spawned by the child dies too
    job2 = winapi.JobObject()
    code = ("import subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']);"
            "print(c.pid, flush=True); time.sleep(30)")
    p2 = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert job2.assign(p2)
        grandchild = int(p2.stdout.readline())
        assert psutil.pid_exists(grandchild)
        assert job2.terminate()
        p2.wait(10)
        psutil.Process(grandchild).wait(10) if psutil.pid_exists(grandchild) else None
        assert not psutil.pid_exists(grandchild)
    finally:
        job2.close()
        if p2.poll() is None:
            p2.kill()


def test_status_text_lists_workers():
    execute("INSERT INTO workers(name, pid, status, heartbeat_at, restarts, last_error) "
            "VALUES ('market', 1234, 'crashed', ?, 2, 'ConnectError')", (utcnow(),))
    txt = supmain.status_text()
    assert "SUPERVISOR: NOT RUNNING" in txt
    assert "market" in txt and "crashed" in txt and "ConnectError" in txt
    assert "ROBOT TOKO" in txt
    assert supmain.print_status() == 0
    assert get_setting("supervisor.heartbeat") is None
