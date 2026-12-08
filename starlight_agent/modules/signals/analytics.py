"""Signal history & source/group analytics (read-only DB queries).

Paper performance comes from paper_trade_results joined via paper_trades.signal_id; every function
works when no paper results exist yet (performance fields are then None / zero counts).
All numbers describe *claims made in Telegram groups* and *local simulations* - never advice.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from ...core.settings_store import get_setting
from ...db import loads, parse_iso, query, query_one, to_iso
from .models import split_errors
from .parser import normalize_pair

try:
    from zoneinfo import ZoneInfo
    WIB = ZoneInfo("Asia/Jakarta")
except Exception:  # tzdata missing on Windows
    WIB = timezone(timedelta(hours=7), "WIB")

DISCLAIMER = ("⚠️ Sinyal dari grup Telegram adalah klaim yang belum terverifikasi, bukan saran trading/investasi. "
              "Hasil paper trading hanya simulasi lokal.")

# ----------------------------------------------------------------------------- time & formatting


def to_wib(value: str | datetime | None, fmt: str = "%d/%m %H:%M") -> str:
    dt = parse_iso(value) if isinstance(value, str) else value
    if dt is None:
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(WIB).strftime(fmt)


def fmt_price(x: float | None) -> str:
    if x is None:
        return "-"
    x = float(x)
    if abs(x) >= 1:
        s = f"{x:,.4f}".rstrip("0").rstrip(".")
    else:
        s = f"{x:.8f}".rstrip("0").rstrip(".")
    return s


def _pct(x: float | None, digits: int = 2) -> str:
    return "-" if x is None else f"{x:.{digits}f}%"


_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y")


def _parse_local_date(s: str) -> datetime | None:
    s = s.strip()
    for f in _DATE_FORMATS:
        try:
            return datetime.strptime(s, f).replace(tzinfo=WIB)
        except ValueError:
            continue
    return None


_REL = re.compile(r"^(\d{1,4})\s*(jam|j|h|hour|hours|hari|d|day|days|minggu|w|week|weeks|bulan|bln|month|months)$")


def resolve_period(period: str | None = None, date_from: str | None = None, date_to: str | None = None,
                   now: datetime | None = None) -> tuple[datetime | None, datetime | None, str]:
    """Natural period -> (since_utc, until_utc, Indonesian label). None bound = open."""
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(WIB)
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    if date_from or date_to:
        since = _parse_local_date(date_from) if date_from else None
        until = _parse_local_date(date_to) if date_to else None
        if until is not None:
            until = until + timedelta(days=1)
        label = f"{date_from or '…'} s/d {date_to or 'sekarang'}"
        return (since.astimezone(timezone.utc) if since else None,
                until.astimezone(timezone.utc) if until else None, label)
    p = (period or "").strip().lower().replace("_", " ")
    if p in ("", "semua", "all", "semua waktu", "all time"):
        return None, None, "semua waktu"
    if p in ("hari ini", "today", "hariini"):
        return midnight.astimezone(timezone.utc), None, "hari ini"
    if p in ("kemarin", "yesterday"):
        return (midnight - timedelta(days=1)).astimezone(timezone.utc), midnight.astimezone(timezone.utc), "kemarin"
    if p in ("minggu ini", "this week", "pekan ini"):
        start = midnight - timedelta(days=midnight.weekday())
        return start.astimezone(timezone.utc), None, "minggu ini"
    if p in ("minggu lalu", "last week", "pekan lalu"):
        start = midnight - timedelta(days=midnight.weekday() + 7)
        return start.astimezone(timezone.utc), (start + timedelta(days=7)).astimezone(timezone.utc), "minggu lalu"
    if p in ("bulan ini", "this month"):
        start = midnight.replace(day=1)
        return start.astimezone(timezone.utc), None, "bulan ini"
    if p in ("bulan lalu", "last month", "prev month", "previous month"):
        end = midnight.replace(day=1)
        start = (end - timedelta(days=1)).replace(day=1)
        return start.astimezone(timezone.utc), end.astimezone(timezone.utc), "bulan lalu"
    p2 = re.sub(r"^(?:last|terakhir)\s+", "", re.sub(r"\s+(?:terakhir|last)$", "", p))
    m = _REL.match(p2)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        if unit in ("jam", "j", "h", "hour", "hours"):
            delta, word = timedelta(hours=n), "jam"
        elif unit in ("minggu", "w", "week", "weeks"):
            delta, word = timedelta(weeks=n), "minggu"
        elif unit in ("bulan", "bln", "month", "months"):
            delta, word = timedelta(days=30 * n), "bulan"
        else:
            delta, word = timedelta(days=n), "hari"
        return now - delta, None, f"{n} {word} terakhir"
    # unknown -> last 7 days, but say so
    return now - timedelta(days=7), None, "7 hari terakhir"


# ----------------------------------------------------------------------------- groups


def find_group_ids(token: str | int | None) -> list[int]:
    """Chat id or (case-insensitive) title substring -> list of chat ids seen in signals/groups."""
    if token is None or str(token).strip() == "":
        return []
    t = str(token).strip()
    if re.fullmatch(r"-?\d+", t):
        return [int(t)]
    like = f"%{t.lower()}%"
    ids: list[int] = []
    for sql in ("SELECT chat_id AS id FROM monitored_groups WHERE lower(title) LIKE ?",
                "SELECT chat_id AS id FROM telegram_chats WHERE lower(title) LIKE ?",
                "SELECT DISTINCT source_chat_id AS id FROM trading_signals WHERE lower(source_title) LIKE ?"):
        try:
            for r in query(sql, (like,)):
                if r["id"] not in ids:
                    ids.append(int(r["id"]))
        except Exception:
            continue
    return ids


def group_title(chat_id: int) -> str:
    for sql in ("SELECT title FROM monitored_groups WHERE chat_id=?", "SELECT title FROM telegram_chats WHERE chat_id=?",
                "SELECT source_title AS title FROM trading_signals WHERE source_chat_id=? AND source_title IS NOT NULL "
                "ORDER BY id DESC LIMIT 1"):
        row = query_one(sql, (chat_id,))
        if row and row["title"]:
            return str(row["title"])
    return str(chat_id)


# ----------------------------------------------------------------------------- signal rows


def enrich(row: Any) -> dict[str, Any]:
    d = dict(row)
    tps = loads(d.get("take_profits_json"), []) or []
    errors, notes = split_errors(loads(d.get("validation_errors"), []) or [])
    lo, hi = d.get("entry_low"), d.get("entry_high")
    mid = None
    if lo is not None or hi is not None:
        lo = hi if lo is None else lo
        hi = lo if hi is None else hi
        mid = (lo + hi) / 2.0
    sl = d.get("stop_loss")
    sl_pct = abs(mid - sl) / mid * 100 if mid and sl is not None else None
    tp1_pct = abs(tps[0] - mid) / mid * 100 if mid and tps else None
    tpl_pct = abs(tps[-1] - mid) / mid * 100 if mid and tps else None
    d.update(
        take_profits=tps, errors=errors, notes=notes, entry_mid=mid, sl_pct=sl_pct, tp1_pct=tp1_pct,
        tp_last_pct=tpl_pct,
        rr_tp1=(tp1_pct / sl_pct) if sl_pct and tp1_pct is not None else None,
        rr_tp_last=(tpl_pct / sl_pct) if sl_pct and tpl_pct is not None else None,
        conflicts=loads(d.get("conflicts_with"), []) or [],
    )
    return d


def _where(since: datetime | None, until: datetime | None, chat_ids: Iterable[int] | None, pair: str | None,
           status: str | None, alias: str = "") -> tuple[str, list[Any]]:
    a = f"{alias}." if alias else ""
    clauses, params = [], []
    if since is not None:
        clauses.append(f"{a}received_at >= ?")
        params.append(to_iso(since))
    if until is not None:
        clauses.append(f"{a}received_at < ?")
        params.append(to_iso(until))
    ids = list(chat_ids or [])
    if ids:
        clauses.append(f"{a}source_chat_id IN ({','.join('?' * len(ids))})")
        params.extend(ids)
    if pair:
        clauses.append(f"{a}pair = ?")
        params.append(pair)
    if status:
        clauses.append(f"{a}status = ?")
        params.append(status)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def list_signals(*, since: datetime | None = None, until: datetime | None = None,
                 chat_ids: Iterable[int] | None = None, pair: str | None = None, status: str | None = None,
                 limit: int = 20) -> tuple[list[dict[str, Any]], int]:
    """(newest-first rows, total count matching)."""
    where, params = _where(since, until, chat_ids, pair, status)
    total = query_one(f"SELECT COUNT(*) AS n FROM trading_signals{where}", tuple(params))["n"]
    rows = query(f"SELECT * FROM trading_signals{where} ORDER BY received_at DESC, id DESC LIMIT ?",
                 (*params, int(limit)))
    return [enrich(r) for r in rows], int(total)


def signal_detail(signal_id: int) -> dict[str, Any] | None:
    row = query_one("SELECT * FROM trading_signals WHERE id=?", (signal_id,))
    if row is None:
        return None
    d = enrich(row)
    trades = query("SELECT pt.id, pt.status, pt.mode, pt.fill_price, pt.tp_hit, pt.realized_pnl, pt.unrealized_pnl, "
                   "r.exit_reason, r.net_pnl, r.r_multiple FROM paper_trades pt LEFT JOIN paper_trade_results r "
                   "ON r.paper_trade_id=pt.id WHERE pt.signal_id=? ORDER BY pt.id", (signal_id,))
    d["paper_trades"] = [dict(t) for t in trades]
    if d.get("duplicate_of"):
        orig = query_one("SELECT id, source_chat_id, source_title, received_at FROM trading_signals WHERE id=?",
                         (d["duplicate_of"],))
        d["duplicate_source"] = dict(orig) if orig else None
    return d


# ----------------------------------------------------------------------------- paper performance


def _empty_perf() -> dict[str, Any]:
    return {"trades": 0, "not_filled": 0, "wins": 0, "losses": 0, "win_rate": None, "profit_factor": None,
            "net_pnl": 0.0, "avg_r": None}


def _perf_from(rows: list[Any]) -> dict[str, Any]:
    perf = _empty_perf()
    gross_win = gross_loss = 0.0
    rs: list[float] = []
    for r in rows:
        if r["exit_reason"] == "not_filled":
            perf["not_filled"] += 1
            continue
        perf["trades"] += 1
        pnl = float(r["net_pnl"] or 0)
        perf["net_pnl"] += pnl
        if pnl > 0:
            perf["wins"] += 1
            gross_win += pnl
        elif pnl < 0:
            perf["losses"] += 1
            gross_loss += -pnl
        if r["r_multiple"] is not None:
            rs.append(float(r["r_multiple"]))
    if perf["trades"]:
        perf["win_rate"] = perf["wins"] / perf["trades"]
    if gross_loss > 0:
        perf["profit_factor"] = gross_win / gross_loss
    elif gross_win > 0:
        perf["profit_factor"] = float("inf")
    if rs:
        perf["avg_r"] = sum(rs) / len(rs)
    perf["net_pnl"] = round(perf["net_pnl"], 6)
    return perf


def paper_performance(*, since: datetime | None = None, until: datetime | None = None,
                      chat_ids: Iterable[int] | None = None, pair: str | None = None,
                      mode: str | None = None) -> dict[int, dict[str, Any]]:
    """Per source_chat_id paper results for signals in the window. {} when there are none."""
    where, params = _where(since, until, chat_ids, pair, None, alias="s")
    if mode:
        where += (" AND " if where else " WHERE ") + "pt.mode = ?"
        params.append(mode)
    rows = query(
        "SELECT s.source_chat_id, r.exit_reason, r.net_pnl, r.r_multiple FROM paper_trade_results r "
        "JOIN paper_trades pt ON pt.id=r.paper_trade_id JOIN trading_signals s ON s.id=pt.signal_id" + where,
        tuple(params))
    by: dict[int, list[Any]] = {}
    for r in rows:
        by.setdefault(int(r["source_chat_id"]), []).append(r)
    return {cid: _perf_from(rs) for cid, rs in by.items()}


def fmt_paper(perf: dict[str, Any] | None) -> str:
    """Short Indonesian summary of a (JSON-safe) paper performance dict."""
    if not perf or not (perf.get("trades") or perf.get("not_filled")):
        return "paper: belum ada hasil"
    if not perf.get("trades"):
        return f"paper: {perf['not_filled']} tidak terisi"
    pf = "∞" if perf.get("profit_factor_infinite") else (
        "-" if perf.get("profit_factor") is None else f"{perf['profit_factor']:.2f}")
    wr = "-" if perf.get("win_rate") is None else f"{perf['win_rate'] * 100:.0f}%"
    return f"paper: {perf['trades']} trade, WR {wr}, PF {pf}, PnL {perf['net_pnl']:+.2f}"


def _json_safe_perf(perf: dict[str, Any] | None) -> dict[str, Any] | None:
    if perf is None:
        return None
    out = dict(perf)
    if out.get("profit_factor") == float("inf"):
        out["profit_factor"] = None
        out["profit_factor_infinite"] = True
    return out


# ----------------------------------------------------------------------------- stats per group


def group_stats(*, since: datetime | None = None, until: datetime | None = None,
                chat_ids: Iterable[int] | None = None, pair: str | None = None) -> list[dict[str, Any]]:
    where, params = _where(since, until, chat_ids, pair, None, alias="s")
    rows = query(
        "SELECT s.source_chat_id AS chat_id, MAX(s.source_title) AS title, COUNT(*) AS total, "
        "SUM(s.status='invalid') AS invalid, SUM(s.status='duplicate') AS duplicates, "
        "SUM(s.status='conflicting') AS conflicting, "
        "SUM(s.status='conflicting' OR (s.conflicts_with IS NOT NULL AND s.conflicts_with NOT IN ('', '[]'))) "
        "AS in_conflict, "
        "SUM(s.status IN ('valid','active','closed','expired')) AS valid_like, "
        "SUM(s.status='duplicate' AND o.source_chat_id IS NOT NULL AND o.source_chat_id != s.source_chat_id) "
        "AS cross_dups, AVG(s.confidence) AS avg_conf "
        "FROM trading_signals s LEFT JOIN trading_signals o ON o.id=s.duplicate_of" + where +
        " GROUP BY s.source_chat_id ORDER BY total DESC", tuple(params))
    perf = paper_performance(since=since, until=until, chat_ids=chat_ids, pair=pair)
    out = []
    for r in rows:
        total = int(r["total"] or 0)
        invalid = int(r["invalid"] or 0)
        cid = int(r["chat_id"])
        out.append({
            "chat_id": cid, "title": r["title"] or group_title(cid), "total": total,
            "valid_like": int(r["valid_like"] or 0), "invalid": invalid,
            "valid_ratio": (total - invalid) / total if total else None,
            "duplicates": int(r["duplicates"] or 0), "cross_group_duplicates": int(r["cross_dups"] or 0),
            "conflicting": int(r["conflicting"] or 0), "in_conflict": int(r["in_conflict"] or 0),
            "avg_confidence": round(float(r["avg_conf"] or 0), 3),
            "paper": _json_safe_perf(perf.get(cid)),
        })
    return out


def status_counts(*, since: datetime | None = None, until: datetime | None = None,
                  chat_ids: Iterable[int] | None = None, pair: str | None = None) -> dict[str, int]:
    where, params = _where(since, until, chat_ids, pair, None)
    return {r["status"]: int(r["n"]) for r in
            query(f"SELECT status, COUNT(*) AS n FROM trading_signals{where} GROUP BY status", tuple(params))}


# ----------------------------------------------------------------------------- pair analysis


def _avg(values: list[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def analyze_pair(pair: str, *, chat_ids: Iterable[int] | None = None, since: datetime | None = None,
                 until: datetime | None = None) -> dict[str, Any]:
    """Compare groups' signals for one pair: counts, direction agreement/conflicts, average levels, R:R,
    paper performance (if any)."""
    pair = normalize_pair(pair) or pair.upper()
    ids = list(chat_ids or [])
    where, params = _where(since, until, ids, pair, None)
    rows = [enrich(r) for r in query(f"SELECT * FROM trading_signals{where} ORDER BY received_at, id", tuple(params))]
    usable = [r for r in rows if r["status"] != "invalid"]
    perf = paper_performance(since=since, until=until, chat_ids=ids or None, pair=pair)

    groups: dict[int, dict[str, Any]] = {}
    for cid in ids:
        groups[cid] = {"chat_id": cid, "rows": []}
    for r in rows:
        groups.setdefault(int(r["source_chat_id"]), {"chat_id": int(r["source_chat_id"]), "rows": []})["rows"].append(r)

    out_groups = []
    for cid, g in groups.items():
        rs = g["rows"]
        ok = [r for r in rs if r["status"] != "invalid"]
        latest = ok[-1] if ok else None
        out_groups.append({
            "chat_id": cid,
            "title": (rs[-1]["source_title"] if rs and rs[-1]["source_title"] else group_title(cid)),
            "total": len(rs), "invalid": len(rs) - len(ok),
            "long": sum(1 for r in ok if r["direction"] == "long"),
            "short": sum(1 for r in ok if r["direction"] == "short"),
            "avg_entry": _avg([r["entry_mid"] for r in ok]),
            "avg_sl_pct": _avg([r["sl_pct"] for r in ok]),
            "avg_tp1_pct": _avg([r["tp1_pct"] for r in ok]),
            "avg_tp_last_pct": _avg([r["tp_last_pct"] for r in ok]),
            "avg_rr_tp1": _avg([r["rr_tp1"] for r in ok]),
            "avg_rr_tp_last": _avg([r["rr_tp_last"] for r in ok]),
            "latest": ({"id": latest["id"], "direction": latest["direction"], "received_at": latest["received_at"],
                        "entry_low": latest["entry_low"], "entry_high": latest["entry_high"],
                        "stop_loss": latest["stop_loss"], "take_profits": latest["take_profits"],
                        "status": latest["status"]} if latest else None),
            "paper": _json_safe_perf(perf.get(cid)),
        })

    # cross-group direction agreement within the conflict window
    window = timedelta(minutes=float(get_setting("signals.conflict_window_minutes") or 240))
    agree = disagree = 0
    conflict_pairs: list[list[int]] = []
    times = [(parse_iso(r["received_at"]), r) for r in usable]
    for i, (ti, ri) in enumerate(times):
        for tj, rj in times[i + 1:]:
            if ri["source_chat_id"] == rj["source_chat_id"] or ti is None or tj is None:
                continue
            if abs(tj - ti) > window:
                continue
            if ri["direction"] == rj["direction"]:
                agree += 1
            else:
                disagree += 1
                conflict_pairs.append([ri["id"], rj["id"]])
    longs = sum(1 for r in usable if r["direction"] == "long")
    shorts = len(usable) - longs
    return {
        "pair": pair, "total": len(rows), "usable": len(usable), "long": longs, "short": shorts,
        "groups": out_groups, "agreements": agree, "conflicts": disagree, "conflict_pairs": conflict_pairs[:50],
        "window_minutes": window.total_seconds() / 60,
        "has_paper": any(g["paper"] for g in out_groups),
    }


__all__ = ["resolve_period", "find_group_ids", "group_title", "list_signals", "signal_detail", "group_stats",
           "analyze_pair", "paper_performance", "fmt_paper", "status_counts", "to_wib", "fmt_price", "DISCLAIMER", "WIB"]
