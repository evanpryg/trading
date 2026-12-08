"""READ-ONLY observation of the existing Starlight shop robot (F:\\02_PROJECT\\Bisnis\\starlight).

Nothing here writes to, signals, or holds files open in the robot directory:
* process check via psutil (read process name/cmdline/cwd only, never signal it)
* robot.log: open -> seek to the last ~8 KB -> read -> close immediately (the robot rotates the
  file by renaming it, so a lingering handle would break its rotation)
* Chrome DevTools: one GET http://127.0.0.1:9333/json/version (2 s timeout). Never the websocket,
  never /json/new, never any tab operation.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ...config import Settings
from ...core.logging_setup import redact
from ...db import to_iso

log = logging.getLogger("monitor.robot")

try:  # tzdata may be missing on Windows -> fixed UTC+7 (Indonesia has no DST)
    from zoneinfo import ZoneInfo

    WIB = ZoneInfo("Asia/Jakarta")
except Exception:  # pragma: no cover - depends on the machine
    WIB = timezone(timedelta(hours=7), "WIB")

TAIL_BYTES = 8192
CDP_PORT = 9333
STUCK_WINDOW_MIN = 15
STUCK_THRESHOLD = 5

# '[08/12, 21.05.26] Cek uang masuk: Chrome tidak menjawab: Page.enable'  (day/month, HH.MM.SS WIB)
LINE_RE = re.compile(r"^\s*\[(\d{1,2})/(\d{1,2}),?\s*(\d{1,2})[.:](\d{2})[.:](\d{2})\]\s?(.*)$")
BAD_RE = re.compile(r"tidak menjawab|gagal|error|timeout|exception", re.IGNORECASE)
CHROME_RE = re.compile(r"chrome tidak menjawab", re.IGNORECASE)


def now_wib() -> datetime:
    return datetime.now(WIB)


def to_wib(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(WIB)


def fmt_wib(dt: datetime | None, with_date: bool = False) -> str:
    if dt is None:
        return "-"
    d = to_wib(dt)
    return d.strftime("%d/%m %H.%M WIB" if with_date else "%H.%M WIB")


# --------------------------------------------------------------------------- log tail

def read_tail(path: Path, max_bytes: int = TAIL_BYTES) -> list[str]:
    """Last lines of a file, reading at most ``max_bytes``. The handle is closed before returning."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        start = max(0, size - max_bytes)
        f.seek(start)
        data = f.read(max_bytes)
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # first line is probably cut in half
    return [ln for ln in lines if ln.strip()]


def parse_line(line: str, now: datetime | None = None) -> tuple[datetime | None, str]:
    """Return (timestamp UTC or None, message). The year is implied: the current WIB year, or the
    previous one if that would put the line more than a day in the future (log read in January)."""
    m = LINE_RE.match(line)
    if not m:
        return None, line.strip()
    day, month, hh, mm, ss = (int(m.group(i)) for i in range(1, 6))
    ref = to_wib(now or datetime.now(timezone.utc))
    try:
        ts = datetime(ref.year, month, day, hh, mm, ss, tzinfo=WIB)
        if ts > ref + timedelta(days=1):
            ts = ts.replace(year=ref.year - 1)
    except ValueError:
        return None, m.group(6).strip()
    return ts.astimezone(timezone.utc), m.group(6).strip()


def analyze_log(lines: list[str], now: datetime, *, mtime: datetime | None = None,
                window_min: int = STUCK_WINDOW_MIN) -> dict[str, Any]:
    """Freshness + recent error counts of the robot log tail."""
    cutoff = now - timedelta(minutes=window_min)
    last_ts: datetime | None = None
    last_msg = ""
    bad_recent = chrome_recent = 0
    bad_tail = 0
    for line in lines:
        ts, msg = parse_line(line, now)
        if ts is not None:
            last_ts, last_msg = ts, msg
        is_bad = bool(BAD_RE.search(msg))
        bad_tail += is_bad
        # untimestamped continuation lines inherit the previous timestamp
        eff = ts or last_ts
        if is_bad and eff is not None and eff >= cutoff:
            bad_recent += 1
            if CHROME_RE.search(msg):
                chrome_recent += 1
    fresh = max([d for d in (last_ts, mtime) if d is not None], default=None)
    age_min = round((now - fresh).total_seconds() / 60, 1) if fresh else None
    return {
        "lines": len(lines),
        "last_line_at": to_iso(last_ts) if last_ts else None,
        "last_line": redact(last_msg)[:200],
        "mtime": to_iso(mtime) if mtime else None,
        "age_min": age_min,
        "errors_recent": bad_recent,
        "chrome_unresponsive_recent": chrome_recent,
        "errors_in_tail": bad_tail,
        "window_min": window_min,
    }


def read_robot_log(robot_dir: Path, now: datetime) -> dict[str, Any]:
    path = robot_dir / ".data" / "robot.log"
    try:
        st = path.stat()
        mtime = datetime.fromtimestamp(st.st_mtime, timezone.utc)
        lines = read_tail(path)
    except FileNotFoundError:
        return {"exists": False}
    except OSError as e:  # e.g. momentarily locked during the robot's rename-rotation
        return {"exists": True, "error": f"{type(e).__name__}: {e}"[:200]}
    out = analyze_log(lines, now, mtime=mtime)
    out["exists"] = True
    out["size"] = st.st_size
    return out


# --------------------------------------------------------------------------- process

def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p)) if p else ""


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def find_robot_processes(robot_dir: Path) -> list[dict[str, Any]]:
    """node processes running robot.mjs that belong to robot_dir. Read-only (psutil)."""
    import psutil

    root = _norm(str(robot_dir))
    found = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if "node" not in (p.info.get("name") or "").lower():
                continue
            cmd = p.cmdline()
            if not any("robot.mjs" in a.lower() for a in cmd):
                continue
            try:
                cwd = p.cwd()
            except (psutil.AccessDenied, psutil.ZombieProcess, OSError):
                cwd = ""
            related = bool(cwd) and _within(_norm(cwd), root)
            related = related or any(_within(_norm(a), root) for a in cmd if ("\\" in a or "/" in a))
            if not related and cwd:
                continue  # some other project's robot.mjs
            found.append({"pid": p.pid, "cmdline": redact(" ".join(cmd))[:200], "cwd_known": bool(cwd),
                          "started_at": to_iso(datetime.fromtimestamp(p.create_time(), timezone.utc))})
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
    return found


# --------------------------------------------------------------------------- chrome devtools

def check_cdp(port: int = CDP_PORT, timeout: float = 2.0, transport=None) -> dict[str, Any]:
    """Single GET to the robot Chrome's /json/version on localhost. Never touches tabs/websocket."""
    import httpx

    url = f"http://127.0.0.1:{int(port)}/json/version"
    try:
        with httpx.Client(timeout=timeout, trust_env=False, transport=transport) as c:
            r = c.get(url)
        if r.status_code != 200:
            return {"ok": False, "error": f"HTTP {r.status_code}"}
        data = r.json()
        return {"ok": True, "browser": str(data.get("Browser", ""))[:80]}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}"[:80]}


# --------------------------------------------------------------------------- assessment

def assess(robot_dir_exists: bool, processes: list[dict], logi: dict, cdp: dict | None,
           stale_minutes: int, threshold: int = STUCK_THRESHOLD) -> tuple[str, str]:
    """-> (state, Indonesian summary). States: not_installed, down, stuck, quiet, ok."""
    if not robot_dir_exists:
        return "not_installed", "folder robot tidak ditemukan"
    if not processes:
        return "down", "proses robot (node robot.mjs) tidak berjalan"
    errs = int(logi.get("errors_recent") or 0)
    chrome = int(logi.get("chrome_unresponsive_recent") or 0)
    if errs >= threshold:
        extra = f", {chrome}x 'Chrome tidak menjawab'" if chrome else ""
        cdp_txt = "" if cdp is None else (" Chrome CDP tidak menjawab." if not cdp.get("ok") else "")
        return "stuck", (f"robot tampak macet: {errs} baris error dalam {logi.get('window_min', STUCK_WINDOW_MIN)} "
                         f"menit terakhir{extra}.{cdp_txt}")
    age = logi.get("age_min")
    if age is not None and age > stale_minutes:
        return "quiet", f"proses hidup, log sepi {age:.0f} menit (normal bila tidak ada order)"
    if not logi.get("exists", True):
        return "ok", "proses hidup (robot.log belum ada)"
    return "ok", "proses hidup, log aktif"


def collect_robot_status(settings: Settings, now: datetime | None = None, *,
                         proc_finder: Callable[[Path], list[dict]] = find_robot_processes,
                         cdp_checker: Callable[[], dict] | None = check_cdp) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    robot_dir = Path(settings.robot_dir)
    exists = robot_dir.is_dir()
    procs: list[dict] = []
    logi: dict[str, Any] = {}
    cdp = None
    if exists:
        try:
            procs = proc_finder(robot_dir)
        except Exception as e:
            log.warning("process scan failed: %s", e)
        logi = read_robot_log(robot_dir, now)
        if cdp_checker is not None:
            cdp = cdp_checker()
    state, summary = assess(exists, procs, logi, cdp, settings.robot_stale_minutes)
    return {
        "checked_at": to_iso(now),
        "state": state,
        "summary": summary,
        "process_alive": bool(procs),
        "processes": procs[:3],
        "log": logi,
        "cdp": cdp,
        "stale_minutes": settings.robot_stale_minutes,
    }
