"""Market commands (read-only DB reports, executed by the 'core' worker)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ...db import loads, parse_iso, query, query_one
from ...orchestrator.registry import CommandContext, CommandRegistry, CommandResult, NoParams
from .util import fmt_big, fmt_pct, fmt_price, fmt_wib, normalize_symbol

OVERVIEW_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
TREND_ICON = {"up": "📈 naik", "down": "📉 turun", "sideways": "➖ sideways", None: "? (data kurang)"}
READ_ONLY_NOTE = "ℹ️ Data pasar read-only (Bybit publik), bukan saran keuangan."


class PriceParams(BaseModel):
    symbols: list[str] = Field(default_factory=list, description="Simbol, mis. ['BTC','ETHUSDT']. Kosong = watchlist.")
    symbol: str | None = Field(default=None, description="Satu simbol (alternatif dari symbols)")

    @field_validator("symbols", mode="before")
    @classmethod
    def _split(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [p for p in v.replace(",", " ").split() if p]
        return v or []

    def resolved(self, default: tuple[str, ...]) -> list[str]:
        raw = list(self.symbols)
        if self.symbol:
            raw.append(self.symbol)
        out: list[str] = []
        for s in raw or list(default):
            n = normalize_symbol(s)
            if n and n not in out:
                out.append(n)
        return out[:15]


def market_health(settings) -> dict[str, Any]:
    """State of the market worker + freshness of the stored data."""
    w = query_one("SELECT status, heartbeat_at, info_json, last_error FROM workers WHERE name='market'")
    info = loads(w["info_json"], {}) if w else {}
    last = query_one("SELECT MAX(ts) AS ts FROM market_snapshots")
    last_ts = last["ts"] if last else None
    age = None
    if last_ts:
        age = (datetime.now(timezone.utc) - parse_iso(last_ts)).total_seconds()
    stale_after = max(180, settings.market_poll_seconds * 3)
    return {
        "worker_status": w["status"] if w else "never_started",
        "heartbeat_at": w["heartbeat_at"] if w else None,
        "state": info.get("state") or ("unknown" if w else "not_running"),
        "error": info.get("error"),
        "next_retry_in_sec": info.get("next_retry_in_sec"),
        "symbol_errors": info.get("symbol_errors"),
        "last_ok_at": info.get("last_ok_at"),
        "last_snapshot_at": last_ts,
        "snapshot_age_sec": age,
        "stale": age is None or age > stale_after,
    }


def _snapshot(symbol: str) -> dict | None:
    r = query_one("SELECT * FROM market_snapshots WHERE symbol=? ORDER BY ts DESC LIMIT 1", (symbol,))
    return dict(r) if r else None


def _stale_note(h: dict[str, Any]) -> str | None:
    if not h["stale"]:
        return None
    why = {"unreachable": "sumber data tidak terjangkau", "degraded": "sumber data bermasalah",
           "not_running": "worker market belum berjalan"}.get(h["state"], "data belum diperbarui")
    when = fmt_wib(h["last_snapshot_at"]) if h["last_snapshot_at"] else "belum pernah"
    return f"⚠️ Data tidak real-time ({why}). Update terakhir: {when}."


def _price_line(s: dict) -> str:
    funding = s.get("funding_rate")
    return (f"*{s['symbol']}* {fmt_price(s.get('last_price'))} ({fmt_pct(s.get('price_change_24h_pct'))} 24j)\n"
            f"  Funding {fmt_pct(funding * 100 if funding is not None else None, 4)} | OI {fmt_big(s.get('open_interest'))}"
            f" | Tren 1j: {TREND_ICON.get(s.get('trend'), s.get('trend'))}")


async def market_price(ctx: CommandContext, p: PriceParams) -> CommandResult:
    symbols = p.resolved(ctx.settings.market_symbols)
    h = market_health(ctx.settings)
    lines, data, missing = ["💹 *Harga pasar*"], [], []
    for sym in symbols:
        s = _snapshot(sym)
        if s is None:
            missing.append(sym)
            continue
        lines.append(_price_line(s))
        data.append(s)
    if missing:
        lines.append(f"Belum ada data untuk: {', '.join(missing)} (akan dipantau bila ada di watchlist/sinyal).")
    note = _stale_note(h)
    if note:
        lines.append(note)
    elif data:
        lines.append(f"Update: {fmt_wib(max(d['ts'] for d in data))}")
    lines.append(READ_ONLY_NOTE)
    return CommandResult(text="\n".join(lines), data={"snapshots": data, "missing": missing, "health": h})


async def market_overview(ctx: CommandContext, p: NoParams) -> CommandResult:
    h = market_health(ctx.settings)
    lines, data = ["🌐 *Ringkasan pasar*"], {}
    for sym in OVERVIEW_SYMBOLS:
        s = _snapshot(sym)
        if s:
            lines.append(_price_line(s))
            data[sym] = s
        else:
            lines.append(f"*{sym}* belum ada data")
    watch = [r["symbol"] for r in query("SELECT DISTINCT symbol FROM market_snapshots") if r["symbol"] not in OVERVIEW_SYMBOLS]
    wl_lines = []
    for sym in sorted(watch)[:20]:
        s = _snapshot(sym)
        if s:
            data[sym] = s
            wl_lines.append(f"• {sym} {fmt_price(s.get('last_price'))} ({fmt_pct(s.get('price_change_24h_pct'))}) "
                            f"{TREND_ICON.get(s.get('trend'), '')}")
    if wl_lines:
        lines.append("\n*Watchlist / pair sinyal:*")
        lines.extend(wl_lines)
    trends = [s.get("trend") for s in data.values()]
    if trends:
        lines.append(f"Tren 1j: {trends.count('up')} naik, {trends.count('down')} turun, "
                     f"{trends.count('sideways')} sideways")
    note = _stale_note(h)
    lines.append(note or f"Update: {fmt_wib(h['last_snapshot_at'])}")
    lines.append(READ_ONLY_NOTE)
    return CommandResult(text="\n".join(lines), data={"snapshots": data, "health": h})


async def market_status(ctx: CommandContext, p: NoParams) -> CommandResult:
    h = market_health(ctx.settings)
    icon = {"ok": "🟢", "degraded": "🟡", "unreachable": "🔴"}.get(h["state"], "⚪")
    cov = query("SELECT interval, COUNT(DISTINCT symbol) AS syms, COUNT(*) AS n, MIN(open_time_ms) AS first, "
                "MAX(open_time_ms) AS last FROM market_klines GROUP BY interval ORDER BY interval")
    snaps = query_one("SELECT COUNT(*) AS n, COUNT(DISTINCT symbol) AS syms FROM market_snapshots")
    lines = [
        "📡 *Status data pasar*",
        f"{icon} Sumber: Bybit V5 publik ({ctx.settings.market_base_url}) - status *{h['state']}*",
        f"Worker: {h['worker_status']} | heartbeat {fmt_wib(h['heartbeat_at'])}",
        f"Snapshot terakhir: {fmt_wib(h['last_snapshot_at']) if h['last_snapshot_at'] else 'belum ada'}"
        f" ({snaps['n']} snapshot, {snaps['syms']} simbol)",
    ]
    if h["error"]:
        lines.append(f"Error: {str(h['error'])[:200]}")
    if h["next_retry_in_sec"] and h["state"] == "unreachable":
        lines.append(f"Coba lagi dalam ~{h['next_retry_in_sec']} detik (backoff otomatis).")
    if h["symbol_errors"]:
        lines.append("Simbol bermasalah: " + ", ".join(sorted(h["symbol_errors"])[:10]))
    for r in cov:
        label = {"1": "1m", "60": "1j"}.get(r["interval"], r["interval"])
        lines.append(f"Kline {label}: {r['n']} candle, {r['syms']} simbol, {fmt_wib(r['first'])} → {fmt_wib(r['last'])}")
    if ctx.settings.market_proxy:
        lines.append("Proxy: aktif (khusus klien market)")
    return CommandResult(text="\n".join(lines), data={"health": h, "klines": [dict(r) for r in cov]})


def register(reg: CommandRegistry) -> None:
    reg.command("market.price", module="core", permission="market.read", params=PriceParams,
                summary="Harga terkini, perubahan 24 jam, funding, open interest & tren untuk simbol tertentu",
                examples=["harga btc sekarang berapa?", "cek harga ETH dan SOL",
                          "berapa funding rate BTCUSDT?", "tren solana gimana?"],
                keywords=["harga", "price", "funding", "open interest", "oi", "tren", "trend", "btc", "eth", "sol",
                          "berapa harga"])(market_price)
    reg.command("market.overview", module="core", permission="market.read",
                summary="Ringkasan pasar: BTC, ETH, SOL + watchlist dan pair sinyal aktif",
                examples=["gimana kondisi market hari ini?", "ringkasan pasar crypto",
                          "overview market dong", "pasar lagi naik atau turun?"],
                keywords=["market", "pasar", "overview", "ringkasan pasar", "kondisi market", "summary"])(market_overview)
    reg.command("market.status", module="core", permission="market.read",
                summary="Kesehatan sumber data pasar (Bybit publik): status, error, data terakhir",
                examples=["status data market", "apakah data bybit jalan?", "sumber data pasar error?"],
                keywords=["status market", "data pasar", "bybit", "sumber data", "market status",
                          "data source"])(market_status)
