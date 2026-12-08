"""Read-only queries behind the dashboard pages.

Everything here reads the shared SQLite DB directly and returns JSON-serialisable dicts. No other
team's analytics module is imported (they may not exist yet): the paper statistics are computed here
from paper_trades / paper_trade_results with small, self-contained helpers.
Timestamps leave as UTC ISO strings; the browser renders them in WIB.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from ..config import get_settings
from ..core.logging_setup import redact
from ..core.settings_store import DEFAULTS, get_setting
from ..db import MODULES, loads, query, query_one, to_iso

try:  # Windows without the tzdata package has no IANA database
    from zoneinfo import ZoneInfo

    WIB = ZoneInfo("Asia/Jakarta")
except Exception:  # pragma: no cover - depends on the host
    WIB = timezone(timedelta(hours=7), "WIB")

STALE_HEARTBEAT_SEC = 60          # a running worker silent for longer than this is shown as 'tidak merespons'
CRITICAL_MODULES = ("core", "dashboard", "telegram_bot")
SIGNAL_STATUSES = ("new", "valid", "invalid", "duplicate", "conflicting", "expired", "active", "closed")
ROLES = ("owner", "admin", "viewer")


# ------------------------------------------------------------------ small helpers

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def age_sec(ts: str | None, now: datetime | None = None) -> int | None:
    dt = _parse(ts)
    if dt is None:
        return None
    return max(0, int(((now or now_utc()) - dt).total_seconds()))


def wib_day_start_utc(day: str) -> str:
    """'YYYY-MM-DD' interpreted as a WIB calendar day -> UTC ISO of its first instant."""
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=WIB)
    return to_iso(d)


def wib_today(now: datetime | None = None) -> str:
    return (now or now_utc()).astimezone(WIB).strftime("%Y-%m-%d")


def _scalar_items(d: Any, limit: int = 12) -> dict[str, Any]:
    """Only flat scalar values, strings truncated and redacted (worker info, robot status)."""
    out: dict[str, Any] = {}
    if not isinstance(d, dict):
        return out
    for k, v in d.items():
        if len(out) >= limit:
            break
        if isinstance(v, bool) or isinstance(v, (int, float)) or v is None:
            out[str(k)] = v
        elif isinstance(v, str):
            out[str(k)] = redact(v)[:300]
    return out


def _clean(text: str | None, n: int = 500) -> str | None:
    return redact(text)[:n] if text else text


def _rows(sql: str, params: tuple | dict = ()) -> list[dict]:
    return [dict(r) for r in query(sql, params)]


def _count(sql: str, params: tuple = ()) -> int:
    row = query_one(sql, params)
    return int(row[0] or 0) if row else 0


def setting_row(key: str) -> tuple[Any, str | None]:
    row = query_one("SELECT value_json, updated_at FROM system_settings WHERE key=?", (key,))
    if row is None:
        return None, None
    return loads(row["value_json"]), row["updated_at"]


# ------------------------------------------------------------------ workers

def workers() -> list[dict]:
    now = now_utc()
    rows = {r["name"]: dict(r) for r in query("SELECT * FROM workers")}
    mods = {r["name"]: dict(r) for r in query("SELECT name, enabled, description FROM modules")}
    try:
        from ..workers.registry import WORKERS
        names = list(WORKERS)
    except Exception:  # pragma: no cover
        names = []
    for n in rows:
        if n not in names:
            names.append(n)
    out = []
    for name in names:
        r = rows.get(name)
        info = loads(r["info_json"], {}) if r else {}
        hb_age = age_sec(r["heartbeat_at"], now) if r else None
        status = r["status"] if r else "stopped"
        health = _health(status, hb_age, info, bool(mods.get(name, {}).get("enabled", 1)))
        out.append({
            "name": name,
            "description": mods.get(name, {}).get("description") or MODULES.get(name, ""),
            "enabled": bool(mods.get(name, {}).get("enabled", 1)),
            "status": status,
            "pid": r["pid"] if r else None,
            "started_at": r["started_at"] if r else None,
            "heartbeat_at": r["heartbeat_at"] if r else None,
            "heartbeat_age_sec": hb_age,
            "restarts": r["restarts"] if r else 0,
            "last_error": _clean(r["last_error"], 300) if r else None,
            "state": (info or {}).get("state") if isinstance(info, dict) else None,
            "info": _scalar_items(info),
            "health": health,
        })
    return out


def _health(status: str, hb_age: int | None, info: Any, enabled: bool) -> str:
    """ok | warn | error | off - one word the UI maps to a labelled status mark."""
    if not enabled or status == "disabled":
        return "off"
    if status in ("crashed", "crashloop"):
        return "error"
    if status == "stopped":
        return "off"
    state = info.get("state") if isinstance(info, dict) else None
    if status == "running" and hb_age is not None and hb_age > STALE_HEARTBEAT_SEC:
        return "error"
    if state in ("unreachable", "not_configured", "error", "degraded") or status in ("starting", "stopping"):
        return "warn"
    return "ok"


def worker_info(name: str) -> dict:
    r = query_one("SELECT status, heartbeat_at, info_json, last_error FROM workers WHERE name=?", (name,))
    if r is None:
        return {"status": "stopped", "state": None, "info": {}, "heartbeat_age_sec": None, "last_error": None}
    info = loads(r["info_json"], {}) or {}
    return {
        "status": r["status"],
        "state": info.get("state") if isinstance(info, dict) else None,
        "info": _scalar_items(info),
        "heartbeat_age_sec": age_sec(r["heartbeat_at"]),
        "last_error": _clean(r["last_error"], 300),
    }


# ------------------------------------------------------------------ A. overview

_STAT_KEYS = {
    "cpu": ("cpu_pct", "cpu_percent", "cpu"),
    "ram": ("ram_pct", "ram_percent", "memory_pct", "memory_percent", "mem_pct", "ram", "memory"),
    "disk": ("disk_pct", "disk_percent", "disk"),
    "battery": ("battery_pct", "battery_percent", "battery"),
}


def _pick_pct(d: dict, names: Iterable[str]) -> float | None:
    for n in names:
        if n not in d:
            continue
        v = d[n]
        if isinstance(v, dict):
            for k in ("percent", "pct", "used_pct", "value"):
                if isinstance(v.get(k), (int, float)) and not isinstance(v.get(k), bool):
                    return float(v[k])
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def system_stats() -> dict:
    raw, updated = setting_row("system.stats")
    if not isinstance(raw, dict):
        return {"available": False, "updated_at": updated}
    out: dict[str, Any] = {"available": True,
                           "updated_at": raw.get("ts") or raw.get("checked_at") or raw.get("updated_at") or updated}
    for key, names in _STAT_KEYS.items():
        out[key] = _pick_pct(raw, names)
    # monitor worker format: "disks": [{"path", "total_gb", "free_gb", "percent"?}, ...]
    disks = raw.get("disks") if isinstance(raw.get("disks"), list) else []
    out["disks"] = [{"path": str(d.get("path", "?"))[:8], "free_gb": d.get("free_gb"), "total_gb": d.get("total_gb")}
                    for d in disks if isinstance(d, dict)]
    if out["disk"] is None and out["disks"]:
        used = [100 - 100 * d["free_gb"] / d["total_gb"] for d in out["disks"]
                if isinstance(d.get("free_gb"), (int, float)) and d.get("total_gb")]
        out["disk"] = round(max(used), 1) if used else None
    plugged = None
    for n in ("plugged", "power_plugged", "charging"):
        if isinstance(raw.get(n), bool):
            plugged = raw[n]
        elif isinstance(raw.get("battery"), dict) and isinstance(raw["battery"].get(n), bool):
            plugged = raw["battery"][n]
    out["plugged"] = plugged
    out["age_sec"] = age_sec(out["updated_at"])
    return out


def robot_status() -> dict:
    raw, updated = setting_row("robot.status")
    if raw is None:
        return {"available": False}
    if not isinstance(raw, dict):
        return {"available": True, "state": str(raw)[:120], "fields": {}, "updated_at": updated, "age_sec": age_sec(updated)}
    state = raw.get("state") or raw.get("status") or raw.get("health")
    ts = raw.get("ts") or raw.get("checked_at") or raw.get("updated_at") or updated
    fields = {k: v for k, v in _scalar_items(raw, 10).items() if k not in ("state", "status", "health", "ts")}
    return {"available": True, "state": str(state) if state is not None else None, "fields": fields,
            "updated_at": ts, "age_sec": age_sec(ts)}


def overview() -> dict:
    now = now_utc()
    ws = workers()
    since = to_iso(now - timedelta(hours=24))
    task_counts = {r["status"]: r["n"] for r in query("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")}
    wa = query_one("SELECT enabled, description FROM modules WHERE name='whatsapp'")
    activity = _rows("SELECT id, ts, level, module, action, message, actor FROM activity_logs ORDER BY id DESC LIMIT 12")
    for a in activity:
        a["message"] = _clean(a["message"], 300)
    return {
        "now": to_iso(now),
        "workers": ws,
        "tasks": {
            "active": sum(task_counts.get(s, 0) for s in ("queued", "running", "awaiting_confirmation")),
            "queued": task_counts.get("queued", 0),
            "running": task_counts.get("running", 0),
            "awaiting_confirmation": task_counts.get("awaiting_confirmation", 0),
            "failed_24h": _count("SELECT COUNT(*) FROM tasks WHERE status='failed' AND updated_at >= ?", (since,)),
        },
        "errors_24h": _count("SELECT COUNT(*) FROM activity_logs WHERE level='error' AND ts >= ?", (since,)),
        "signals_today": _count("SELECT COUNT(*) FROM trading_signals WHERE received_at >= ?",
                                (wib_day_start_utc(wib_today(now)),)),
        "stats": system_stats(),
        "telegram": {"bot": worker_info("telegram_bot"), "user": worker_info("telegram_user")},
        "whatsapp": {"enabled": bool(wa["enabled"]) if wa else False,
                     "description": (wa["description"] if wa else "") or "belum diimplementasikan",
                     "implemented": False},
        "robot": robot_status(),
        "activity": activity,
    }


# ------------------------------------------------------------------ B. communication

def communication(days: int = 14) -> dict:
    now = now_utc()
    first_day = (now.astimezone(WIB) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    since = wib_day_start_utc(first_day)
    per_day_rows = {r["d"]: r["n"] for r in query(
        "SELECT date(date, '+7 hours') AS d, COUNT(*) AS n FROM telegram_messages WHERE date >= ? GROUP BY d", (since,))}
    per_day = []
    start = datetime.strptime(first_day, "%Y-%m-%d")
    for i in range(days):
        d = (start + timedelta(days=i)).strftime("%Y-%m-%d")
        per_day.append({"day": d, "count": int(per_day_rows.get(d, 0))})

    since_24h = to_iso(now - timedelta(hours=24))
    since_7d = to_iso(now - timedelta(days=7))
    stats = {
        "total": _count("SELECT COUNT(*) FROM telegram_messages"),
        "last_24h": _count("SELECT COUNT(*) FROM telegram_messages WHERE date >= ?", (since_24h,)),
        "last_7d": _count("SELECT COUNT(*) FROM telegram_messages WHERE date >= ?", (since_7d,)),
        "edited": _count("SELECT COUNT(*) FROM telegram_messages WHERE edit_date IS NOT NULL"),
        "deleted": _count("SELECT COUNT(*) FROM telegram_messages WHERE is_deleted=1"),
        "with_signal": _count("SELECT COUNT(*) FROM telegram_messages WHERE has_signal=1"),
        "unchecked": _count("SELECT COUNT(*) FROM telegram_messages WHERE signal_checked=0"),
        "chats": _count("SELECT COUNT(*) FROM telegram_chats WHERE is_deleted=0"),
    }
    by_type = {r["type"]: r["n"] for r in query(
        "SELECT type, COUNT(*) AS n FROM telegram_chats WHERE is_deleted=0 GROUP BY type")}

    groups = _rows(
        """
        SELECT g.chat_id, COALESCE(g.title, c.title) AS title, g.enabled, g.parse_signals, g.added_by, g.added_at,
               g.notes, c.username, c.type, c.last_message_at,
               (SELECT COUNT(*) FROM telegram_messages m WHERE m.chat_id=g.chat_id AND m.date >= ?) AS messages_7d,
               (SELECT COUNT(*) FROM trading_signals s WHERE s.source_chat_id=g.chat_id) AS signals_total
        FROM monitored_groups g LEFT JOIN telegram_chats c ON c.chat_id=g.chat_id
        ORDER BY g.enabled DESC, messages_7d DESC, title
        """, (since_7d,))
    top_groups = sorted(
        ({"chat_id": g["chat_id"], "title": g["title"] or str(g["chat_id"]), "messages_7d": g["messages_7d"]}
         for g in groups if g["messages_7d"]),
        key=lambda g: -g["messages_7d"])[:6]
    picker = _rows(
        """
        SELECT chat_id, title, username, type, last_message_at FROM telegram_chats
        WHERE is_deleted=0 AND type IN ('group','supergroup','channel')
          AND chat_id NOT IN (SELECT chat_id FROM monitored_groups)
        ORDER BY (last_message_at IS NULL), last_message_at DESC LIMIT 300
        """)

    threshold = float(get_setting("telegram.spam_threshold") or 0.6)
    inactive_days = int(get_setting("telegram.inactive_days") or 60)
    inactive_cutoff = to_iso(now - timedelta(days=inactive_days))
    spam = _rows(
        """
        SELECT chat_id, type, title, username, spam_score, spam_reasons, last_message_at, unread_count,
               last_message_preview FROM telegram_chats
        WHERE is_deleted=0 AND is_monitored=0 AND spam_score >= ?
          AND chat_id NOT IN (SELECT chat_id FROM monitored_groups)
        ORDER BY spam_score DESC, last_message_at DESC LIMIT 100
        """, (threshold,))
    for s in spam:
        reasons = loads(s.pop("spam_reasons"), []) or []
        s["spam_reasons"] = [str(x)[:80] for x in reasons][:5] if isinstance(reasons, list) else []
        s["last_message_preview"] = _clean(s["last_message_preview"], 140)
    inactive = _rows(
        """
        SELECT chat_id, type, title, username, last_message_at, unread_count, category FROM telegram_chats
        WHERE is_deleted=0 AND is_monitored=0 AND type IN ('user','bot','group','supergroup','channel')
          AND chat_id NOT IN (SELECT chat_id FROM monitored_groups)
          AND (last_message_at IS NULL OR last_message_at < ?)
        ORDER BY (last_message_at IS NULL) DESC, last_message_at LIMIT 100
        """, (inactive_cutoff,))
    return {
        "per_day": per_day,
        "stats": stats,
        "chats_by_type": by_type,
        "groups": groups,
        "top_groups": top_groups,
        "picker": picker,
        "spam": {"threshold": threshold, "rows": spam},
        "inactive": {"days": inactive_days, "rows": inactive},
        "telegram_user": worker_info("telegram_user"),
        "whatsapp": {"implemented": False, "message": "WhatsApp belum diimplementasikan (phase terpisah)."},
    }


# ------------------------------------------------------------------ C. signals

def signal_filters_where(group: int | None, pair: str | None, status: str | None,
                         date_from: str | None, date_to: str | None) -> tuple[str, list]:
    where, params = [], []
    if group is not None:
        where.append("s.source_chat_id = ?")
        params.append(group)
    if pair:
        where.append("s.pair LIKE ?")
        params.append(f"%{pair.strip().upper()}%")
    if status:
        where.append("s.status = ?")
        params.append(status)
    if date_from:
        where.append("s.received_at >= ?")
        params.append(wib_day_start_utc(date_from))
    if date_to:
        end = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
        where.append("s.received_at < ?")
        params.append(wib_day_start_utc(end.strftime("%Y-%m-%d")))
    return (" WHERE " + " AND ".join(where)) if where else "", params


def _signal_out(r: dict) -> dict:
    r = dict(r)
    r["take_profits"] = loads(r.pop("take_profits_json", "[]"), []) or []
    errs = loads(r.pop("validation_errors", None), []) or []
    r["validation_errors"] = errs if isinstance(errs, list) else [str(errs)]
    cw = loads(r.pop("conflicts_with", None), []) or []
    r["conflicts_with"] = cw if isinstance(cw, list) else []
    return r


def signals(group: int | None = None, pair: str | None = None, status: str | None = None,
            date_from: str | None = None, date_to: str | None = None, limit: int = 100, offset: int = 0) -> dict:
    where, params = signal_filters_where(group, pair, status, date_from, date_to)
    total = _count(f"SELECT COUNT(*) FROM trading_signals s{where}", tuple(params))
    rows = _rows(
        f"""
        SELECT s.id, s.source_chat_id, COALESCE(s.source_title, g.title, c.title) AS source_title, s.message_id,
               s.sender_name, s.received_at, s.pair, s.direction, s.entry_low, s.entry_high, s.stop_loss,
               s.take_profits_json, s.leverage, s.confidence, s.status, s.validation_errors, s.parser,
               s.duplicate_of, s.conflicts_with, s.expires_at, s.updated_at,
               (SELECT pt.status FROM paper_trades pt WHERE pt.signal_id=s.id AND pt.mode='live_sim'
                ORDER BY pt.id DESC LIMIT 1) AS paper_status,
               (SELECT r.net_pnl FROM paper_trades pt JOIN paper_trade_results r ON r.paper_trade_id=pt.id
                WHERE pt.signal_id=s.id AND pt.mode='live_sim' ORDER BY pt.id DESC LIMIT 1) AS paper_net_pnl
        FROM trading_signals s
        LEFT JOIN monitored_groups g ON g.chat_id=s.source_chat_id
        LEFT JOIN telegram_chats c ON c.chat_id=s.source_chat_id
        {where}
        ORDER BY s.received_at DESC, s.id DESC LIMIT ? OFFSET ?
        """, tuple(params) + (limit, offset))
    # counts per status follow every filter except the status itself (they label the status tabs)
    where_ns, params_ns = signal_filters_where(group, pair, None, date_from, date_to)
    status_counts = {r["status"]: r["n"] for r in query(
        f"SELECT s.status, COUNT(*) AS n FROM trading_signals s{where_ns} GROUP BY s.status", tuple(params_ns))}
    groups = _rows(
        """
        SELECT s.source_chat_id AS chat_id, COALESCE(MAX(s.source_title), MAX(g.title), MAX(c.title)) AS title,
               COUNT(*) AS n
        FROM trading_signals s LEFT JOIN monitored_groups g ON g.chat_id=s.source_chat_id
        LEFT JOIN telegram_chats c ON c.chat_id=s.source_chat_id
        GROUP BY s.source_chat_id ORDER BY n DESC
        """)
    return {
        "total": total, "limit": limit, "offset": offset,
        "rows": [_signal_out(r) for r in rows],
        "status_counts": {s: int(status_counts.get(s, 0)) for s in SIGNAL_STATUSES},
        "all_count": sum(int(v) for v in status_counts.values()),
        "groups": groups,
        "statuses": list(SIGNAL_STATUSES),
    }


def _signal_brief(sid: int) -> dict | None:
    r = query_one("SELECT id, pair, direction, status, received_at, source_title FROM trading_signals WHERE id=?", (sid,))
    return dict(r) if r else None


def signal_detail(signal_id: int) -> dict | None:
    r = query_one("SELECT * FROM trading_signals WHERE id=?", (signal_id,))
    if r is None:
        return None
    sig = _signal_out(dict(r))
    sig["raw_text"] = r["raw_text"]
    sig["duplicate_of_signal"] = _signal_brief(r["duplicate_of"]) if r["duplicate_of"] else None
    sig["duplicates"] = _rows(
        "SELECT id, pair, direction, status, received_at, source_title FROM trading_signals WHERE duplicate_of=? "
        "ORDER BY received_at", (signal_id,))
    sig["conflicts"] = [b for b in (_signal_brief(int(x)) for x in sig["conflicts_with"]
                                    if isinstance(x, (int, str)) and str(x).isdigit()) if b]
    msg = query_one("SELECT date, edit_date, is_deleted, deleted_at, sender_name FROM telegram_messages "
                    "WHERE chat_id=? AND message_id=?", (r["source_chat_id"], r["message_id"]))
    sig["source_message"] = dict(msg) if msg else None
    trades = _rows(
        """
        SELECT pt.id, pt.status, pt.symbol, pt.direction, pt.fill_price, pt.qty, pt.notional, pt.leverage,
               pt.tp_hit, pt.unrealized_pnl, pt.realized_pnl, pt.last_price, pt.opened_at, pt.closed_at, pt.mode,
               r.exit_price, r.exit_reason, r.net_pnl, r.fees, r.r_multiple, r.duration_sec
        FROM paper_trades pt LEFT JOIN paper_trade_results r ON r.paper_trade_id=pt.id
        WHERE pt.signal_id=? ORDER BY pt.id DESC LIMIT 10
        """, (signal_id,))
    sig["paper_trades"] = trades
    return sig


# ------------------------------------------------------------------ D. research

def _latest_snapshots() -> list[dict]:
    return _rows(
        """
        SELECT s.* FROM market_snapshots s
        JOIN (SELECT symbol, MAX(ts) AS ts FROM market_snapshots GROUP BY symbol) m
          ON m.symbol=s.symbol AND m.ts=s.ts
        """)


def market() -> dict:
    settings = get_settings()
    snaps = {}
    for s in _latest_snapshots():
        snaps.setdefault(s["symbol"], s)        # several sources/categories: keep the first
    order = list(settings.market_symbols) + sorted(k for k in snaps if k not in settings.market_symbols)
    cards = []
    for sym in order[:8]:
        s = snaps.get(sym)
        kl = query("SELECT open_time_ms, close FROM market_klines WHERE symbol=? AND interval='60' "
                   "ORDER BY open_time_ms DESC LIMIT 48", (sym,))
        closes = [{"t": k["open_time_ms"], "c": k["close"]} for k in reversed(kl)]
        cards.append({
            "symbol": sym,
            "has_data": s is not None,
            "last_price": s["last_price"] if s else None,
            "change_24h_pct": s["price_change_24h_pct"] if s else None,
            "funding_rate": s["funding_rate"] if s else None,
            "open_interest": s["open_interest"] if s else None,
            "volume_24h": s["volume_24h"] if s else None,
            "high_24h": s["high_24h"] if s else None,
            "low_24h": s["low_24h"] if s else None,
            "trend": s["trend"] if s else None,
            "ts": s["ts"] if s else None,
            "age_sec": age_sec(s["ts"]) if s else None,
            "klines_60m": closes,
        })
    return {"worker": worker_info("market"), "cards": cards}


def _group_names() -> dict[int, str]:
    names: dict[int, str] = {}
    for r in query("SELECT chat_id, title FROM telegram_chats WHERE title IS NOT NULL"):
        names[r["chat_id"]] = r["title"]
    for r in query("SELECT source_chat_id, MAX(source_title) AS t FROM trading_signals GROUP BY source_chat_id"):
        if r["t"]:
            names[r["source_chat_id"]] = r["t"]
    for r in query("SELECT chat_id, title FROM monitored_groups WHERE title IS NOT NULL"):
        names[r["chat_id"]] = r["title"]
    return names


def paper_stats(start_balance: float, closed: list[dict]) -> dict:
    """Pure: performance numbers from closed trades ordered by close time (net_pnl, closed_at)."""
    decided = [t for t in closed if t.get("exit_reason") != "not_filled"]
    wins = [t["net_pnl"] for t in decided if (t["net_pnl"] or 0) > 0]
    losses = [t["net_pnl"] for t in decided if (t["net_pnl"] or 0) < 0]
    gross_win, gross_loss = sum(wins), sum(losses)
    net = sum((t["net_pnl"] or 0) for t in closed)
    equity = start_balance
    peak = start_balance
    max_dd = 0.0
    max_dd_pct = 0.0
    curve = [{"t": None, "equity": round(start_balance, 2)}]
    for t in closed:
        equity += t["net_pnl"] or 0
        curve.append({"t": t["closed_at"], "equity": round(equity, 2)})
        peak = max(peak, equity)
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
            max_dd_pct = (dd / peak * 100) if peak > 0 else 0.0
    return {
        "start_balance": start_balance,
        "equity": round(equity, 2),
        "net_pnl": round(net, 2),
        "trades_closed": len(closed),
        "trades_decided": len(decided),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (len(wins) / (len(wins) + len(losses))) if (wins or losses) else None,
        "profit_factor": (gross_win / abs(gross_loss)) if gross_loss < 0 else None,
        "gross_win": round(gross_win, 2),
        "gross_loss": round(gross_loss, 2),
        "max_drawdown": round(max_dd, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "curve": curve,
    }


def _breakdown(closed: list[dict], key, names: dict | None = None) -> list[dict]:
    buckets: dict[Any, dict] = {}
    for t in closed:
        k = key(t)
        b = buckets.setdefault(k, {"key": k, "trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0})
        b["trades"] += 1
        pnl = t["net_pnl"] or 0
        if t.get("exit_reason") != "not_filled":
            b["wins"] += pnl > 0
            b["losses"] += pnl < 0
        b["net_pnl"] += pnl
    out = []
    for b in buckets.values():
        dec = b["wins"] + b["losses"]
        b["win_rate"] = (b["wins"] / dec) if dec else None
        b["net_pnl"] = round(b["net_pnl"], 2)
        b["label"] = (names or {}).get(b["key"]) or (str(b["key"]) if b["key"] is not None else "Tanpa grup")
        out.append(b)
    return sorted(out, key=lambda b: -b["net_pnl"])


def research() -> dict:
    settings = get_settings()
    closed = _rows(
        """
        SELECT pt.id, pt.signal_id, pt.source_chat_id, pt.symbol, pt.direction, r.net_pnl, r.exit_reason,
               r.closed_at, r.r_multiple, s.parser
        FROM paper_trades pt JOIN paper_trade_results r ON r.paper_trade_id=pt.id
        LEFT JOIN trading_signals s ON s.id=pt.signal_id
        WHERE pt.mode='live_sim' ORDER BY r.closed_at, pt.id
        """)
    names = _group_names()
    stats = paper_stats(float(settings.paper_start_balance), closed)
    open_rows = _rows(
        """
        SELECT pt.id, pt.signal_id, pt.source_chat_id, pt.symbol, pt.direction, pt.status, pt.entry_low,
               pt.entry_high, pt.fill_price, pt.last_price, pt.qty, pt.notional, pt.leverage, pt.stop_loss,
               pt.take_profits_json, pt.tp_hit, pt.unrealized_pnl, pt.realized_pnl, pt.opened_at, pt.created_at
        FROM paper_trades pt WHERE pt.mode='live_sim' AND pt.status IN ('open','pending')
        ORDER BY COALESCE(pt.opened_at, pt.created_at) DESC LIMIT 100
        """)
    for o in open_rows:
        o["take_profits"] = loads(o.pop("take_profits_json", "[]"), []) or []
        o["group"] = names.get(o["source_chat_id"]) if o["source_chat_id"] is not None else None
    stats["unrealized_pnl"] = round(sum((o["unrealized_pnl"] or 0) for o in open_rows if o["status"] == "open"), 2)
    stats["open_positions"] = sum(1 for o in open_rows if o["status"] == "open")
    stats["pending_orders"] = sum(1 for o in open_rows if o["status"] == "pending")
    recent_closed = list(reversed(closed[-8:]))
    for c in recent_closed:
        c["group"] = names.get(c["source_chat_id"]) if c["source_chat_id"] is not None else None
    return {
        "simulation": True,
        "market": market(),
        "paper": {
            "stats": stats,
            "open": open_rows,
            "recent_closed": recent_closed,
            "by_group": _breakdown(closed, lambda t: t["source_chat_id"], names),
            "by_type": _breakdown(closed, lambda t: t["direction"], {"long": "Long", "short": "Short"}),
            "auto_open": bool(get_setting("paper.auto_open")),
            "worker": worker_info("paper"),
        },
    }


# ------------------------------------------------------------------ E. system

SETTING_GROUPS = (
    ("schedule.", "Jadwal"), ("telegram.", "Telegram"), ("signals.", "Sinyal"),
    ("paper.", "Paper trading"), ("robot.", "Robot toko"), ("ratelimit.", "Batas"),
)

SETTING_LABELS = {
    "schedule.backup_hour_local": "Jam backup harian (WIB, 0-23)",
    "schedule.signal_expiry_hours": "Sinyal kedaluwarsa setelah (jam)",
    "schedule.message_retention_days": "Simpan pesan non-sinyal (hari)",
    "schedule.chat_sync_minutes": "Sinkronisasi daftar chat (menit)",
    "telegram.inactive_days": "Chat dianggap tidak aktif setelah (hari)",
    "telegram.spam_threshold": "Ambang skor spam (0-1)",
    "signals.duplicate_window_minutes": "Jendela duplikat (menit)",
    "signals.conflict_window_minutes": "Jendela konflik (menit)",
    "signals.min_confidence": "Keyakinan parser minimum (0-1)",
    "paper.auto_open": "Buka paper trade otomatis",
    "paper.max_open_trades": "Maksimum posisi terbuka",
    "paper.trade_expiry_hours": "Paper trade kedaluwarsa setelah (jam)",
    "robot.alerts": "Peringatan robot toko",
    "ratelimit.commands_per_minute": "Perintah per menit per pengguna",
}

# inclusive bounds for numeric settings (validated on write)
SETTING_BOUNDS: dict[str, tuple[float, float]] = {
    "schedule.backup_hour_local": (0, 23),
    "schedule.signal_expiry_hours": (1, 24 * 30),
    "schedule.message_retention_days": (1, 3650),
    "schedule.chat_sync_minutes": (5, 24 * 60),
    "telegram.inactive_days": (1, 3650),
    "telegram.spam_threshold": (0, 1),
    "signals.duplicate_window_minutes": (1, 24 * 60 * 7),
    "signals.conflict_window_minutes": (1, 24 * 60 * 7),
    "signals.min_confidence": (0, 1),
    "paper.max_open_trades": (0, 500),
    "paper.trade_expiry_hours": (1, 24 * 60),
    "ratelimit.commands_per_minute": (1, 600),
}


def setting_type(key: str) -> str:
    v = DEFAULTS[key]
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    return "str"


def settings_view() -> list[dict]:
    stored = {r["key"]: dict(r) for r in query("SELECT key, value_json, updated_at, updated_by FROM system_settings")}
    out = []
    for key, default in DEFAULTS.items():
        row = stored.get(key)
        value = loads(row["value_json"], default) if row else default
        group = next((g for p, g in SETTING_GROUPS if key.startswith(p)), "Lainnya")
        lo_hi = SETTING_BOUNDS.get(key)
        out.append({
            "key": key, "label": SETTING_LABELS.get(key, key), "group": group, "type": setting_type(key),
            "value": value, "default": default, "is_default": row is None,
            "min": lo_hi[0] if lo_hi else None, "max": lo_hi[1] if lo_hi else None,
            "updated_at": row["updated_at"] if row else None, "updated_by": row["updated_by"] if row else None,
        })
    return out


def modules_view() -> list[dict]:
    ws = {w["name"]: w for w in workers()}
    out = []
    for r in query("SELECT name, enabled, description, updated_at, updated_by FROM modules ORDER BY rowid"):
        w = ws.get(r["name"])
        out.append({
            "name": r["name"], "enabled": bool(r["enabled"]), "description": r["description"],
            "updated_at": r["updated_at"], "updated_by": r["updated_by"],
            "critical": r["name"] in CRITICAL_MODULES,
            "has_worker": w is not None,
            "worker_status": w["status"] if w else None,
            "health": w["health"] if w else ("off" if not r["enabled"] else None),
            "state": w["state"] if w else None,
        })
    return out


def pending_confirmations() -> list[dict]:
    rows = _rows(
        """
        SELECT c.token, c.task_id, c.action, c.summary, c.status, c.expires_at, c.created_at, c.user_id,
               t.kind, t.module, t.status AS task_status, u.display_name, u.username
        FROM confirmations c JOIN tasks t ON t.id=c.task_id LEFT JOIN users u ON u.id=c.user_id
        WHERE c.status='pending' ORDER BY c.id DESC LIMIT 50
        """)
    now = now_utc()
    for r in rows:
        exp = _parse(r["expires_at"])
        r["expired"] = bool(exp and exp < now)
        r["requested_by"] = r.pop("display_name") or r.pop("username", None) or ("dashboard/sistem" if not r["user_id"] else f"user {r['user_id']}")
        r.pop("username", None)
    return rows


def users_view() -> dict:
    users = _rows("SELECT id, telegram_user_id, username, display_name, role, is_active, created_at FROM users ORDER BY id")
    perms: dict[str, list[str]] = {r: [] for r in ROLES}
    for r in query("SELECT role, permission FROM role_permissions ORDER BY role, permission"):
        perms.setdefault(r["role"], []).append(r["permission"])
    owners = sum(1 for u in users if u["role"] == "owner" and u["is_active"])
    return {"users": users, "role_permissions": perms, "roles": list(ROLES), "active_owners": owners}


def system(command_catalog: list[dict] | None = None) -> dict:
    errors = _rows("SELECT id, ts, level, module, action, message FROM activity_logs WHERE level IN ('error','warning') "
                   "ORDER BY id DESC LIMIT 60")
    for e in errors:
        e["message"] = _clean(e["message"], 500)
    tasks = _rows("SELECT id, kind, module, status, attempts, max_attempts, error, created_at, updated_at FROM tasks "
                  "ORDER BY id DESC LIMIT 25")
    for t in tasks:
        t["error"] = _clean(t["error"], 300)
    audits = _rows("SELECT id, ts, actor, action, target, outcome FROM audit_logs ORDER BY id DESC LIMIT 30")
    return {
        "modules": modules_view(),
        "settings": settings_view(),
        "errors": errors,
        "log_files": log_files(),
        "confirmations": pending_confirmations(),
        "tasks": tasks,
        "audit": audits,
        "access": users_view(),
        "commands": command_catalog or [],
    }


# ------------------------------------------------------------------ logs

def log_files() -> list[dict]:
    d = get_settings().log_dir
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.log")):
        try:
            st = p.stat()
        except OSError:
            continue
        out.append({"name": p.name, "size": st.st_size,
                    "modified": to_iso(datetime.fromtimestamp(st.st_mtime, timezone.utc))})
    return out


def tail_log(name: str, lines: int = 200) -> list[str] | None:
    """Last N lines of logs/<name>.log, redacted. None when the name is not a log file in the log dir."""
    d: Path = get_settings().log_dir
    if not name or "/" in name or "\\" in name or ".." in name or not name.endswith(".log"):
        return None
    p = (d / name)
    try:
        if p.resolve().parent != d.resolve() or not p.is_file():
            return None
    except OSError:
        return None
    chunk = 64 * 1024
    data = b""
    with open(p, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        while pos > 0 and data.count(b"\n") <= lines:
            step = min(chunk, pos)
            pos -= step
            fh.seek(pos)
            data = fh.read(step) + data
            if len(data) > 4 * 1024 * 1024:
                break
    text = data.decode("utf-8", errors="replace")
    out = text.splitlines()[-lines:]
    return [redact(line)[:2000] for line in out]
