"""Paper-trading commands. Every output states it is a simulation, not financial advice."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from ...core.activity import activity, audit
from ...core.settings_store import set_setting
from ...db import execute, query, query_one, utcnow
from ...orchestrator.registry import CommandContext, CommandRegistry, CommandResult, NoParams
from ..market.util import fmt_price, fmt_usd, fmt_wib
from .analytics import DISCLAIMER, breakdown, fmt_num, load_closed, period_range, total_realized
from .backtest import default_source, format_report, run_backtest
from .store import delete_trades

REASON_ID = {"tp": "semua TP", "sl": "SL", "sl_after_tp": "SL setelah TP", "not_filled": "tidak terisi",
             "manual": "manual", "expired": "kedaluwarsa"}


def resolve_group(group: int | str | None) -> tuple[int | None, str | None]:
    """chat id or (part of) a group title -> (chat_id, label)."""
    if group is None or group == "":
        return None, None
    if isinstance(group, int) or (isinstance(group, str) and group.lstrip("-").isdigit()):
        gid = int(group)
        r = query_one("SELECT title FROM monitored_groups WHERE chat_id=?", (gid,))
        return gid, (r["title"] if r and r["title"] else str(gid))
    like = f"%{group.strip()}%"
    r = query_one("SELECT chat_id, title FROM monitored_groups WHERE title LIKE ? ORDER BY chat_id LIMIT 1", (like,))
    if r is None:
        r = query_one("SELECT source_chat_id AS chat_id, source_title AS title FROM trading_signals "
                      "WHERE source_title LIKE ? ORDER BY id DESC LIMIT 1", (like,))
    if r is None:
        return -1, str(group)          # unknown group -> matches nothing
    return int(r["chat_id"]), r["title"] or str(r["chat_id"])


class StatsParams(BaseModel):
    period: str = Field(default="minggu ini", description="'hari ini' | 'minggu ini' | 'bulan ini' | 'semua' | '7 hari'")
    days: int | None = Field(default=None, ge=1, le=3650, description="N hari terakhir (menggantikan period)")
    group: int | str | None = Field(default=None, description="ID chat atau nama grup sumber sinyal")
    backtest_run: str | None = Field(default=None, description="ID run backtest (default: simulasi live)")


class HistoryParams(BaseModel):
    limit: int = Field(default=10, ge=1, le=50)
    period: str | None = None
    group: int | str | None = None


class BacktestParams(BaseModel):
    days: int = Field(default=30, ge=1, le=365)
    group: int | str | None = None


class ResetParams(BaseModel):
    include_backtest: bool = Field(default=False, description="Ikut hapus hasil backtest")

    @field_validator("include_backtest", mode="before")
    @classmethod
    def _b(cls, v: Any) -> Any:
        return False if v is None else v


def _stats_text(label: str, s: dict[str, Any], group_label: str | None, equity: float | None,
                by_group: dict[str, dict[str, Any]] | None, title: str = "📊 *Statistik paper trading*") -> str:
    lines = [f"{title} - {label}{f' | grup {group_label}' if group_label else ''}"]
    if s["trades"] == 0 and s["not_filled"] == 0:
        lines.append("Belum ada trade simulasi yang selesai pada periode ini.")
    else:
        lines += [
            f"Trade selesai: {s['trades']} (order tidak terisi: {s['not_filled']})",
            f"🎯 Mencapai target (min. TP1): *{s['tp1_reached']}* dari {s['trades']} | full TP: {s['full_tp']} | kena SL: {s['stopped']}",
            f"Win rate: *{fmt_num(s['win_rate'], 1, '%')}* ({s['wins']} menang / {s['losses']} kalah)",
            f"Profit factor: {fmt_num(s['profit_factor'])} | expectancy: {fmt_usd(s['expectancy'])} | avg R: {fmt_num(s['avg_r'])}",
            f"Net PnL: {fmt_usd(s['total_net_pnl'])} (fee {fmt_usd(s['total_fees'])}) | max DD: {fmt_usd(s['max_drawdown'])} "
            f"({fmt_num(s['max_drawdown_pct'], 1, '%')})",
        ]
    if by_group and len(by_group) > 1:
        lines.append("Per grup:")
        top = sorted(by_group.items(), key=lambda kv: -kv[1]["trades"])[:5]
        for name, g in top:
            lines.append(f"• {name}: {g['trades']} trade, TP1 {g['tp1_reached']}, WR {fmt_num(g['win_rate'], 0, '%')}, "
                         f"PnL {fmt_usd(g['total_net_pnl'])}")
    if equity is not None:
        lines.append(f"Ekuitas simulasi saat ini: {fmt_usd(equity)}")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


async def paper_stats(ctx: CommandContext, p: StatsParams) -> CommandResult:
    since, label = period_range(p.period, p.days)
    gid, glabel = resolve_group(p.group)
    mode = "backtest" if p.backtest_run else "live_sim"
    trades = load_closed(since=since, group=gid, mode=mode, backtest_run=p.backtest_run)
    start = float(ctx.settings.paper_start_balance)
    bd = breakdown(trades, start)
    s = bd["overall"]
    equity = None if p.backtest_run else start + total_realized("live_sim")
    title = f"📊 *Statistik backtest {p.backtest_run}*" if p.backtest_run else "📊 *Statistik paper trading*"
    text = _stats_text(label, s, glabel, equity, bd["by_group"], title)
    return CommandResult(text=text, data={"period": label, "since": since.isoformat() if since else None,
                                          "group": gid, "mode": mode, **bd})


async def paper_positions(ctx: CommandContext, p: NoParams) -> CommandResult:
    rows = query("SELECT t.*, s.source_title FROM paper_trades t LEFT JOIN trading_signals s ON s.id=t.signal_id "
                 "WHERE t.mode='live_sim' AND t.status IN ('open','pending') ORDER BY t.status, t.id")
    if not rows:
        return CommandResult(text=f"📒 Tidak ada posisi simulasi yang terbuka atau menunggu.\n{DISCLAIMER}", data=[])
    open_rows = [r for r in rows if r["status"] == "open"]
    pend_rows = [r for r in rows if r["status"] == "pending"]
    lines = ["📒 *Posisi paper trading*"]
    total_u = 0.0
    if open_rows:
        lines.append(f"Terbuka ({len(open_rows)}):")
        for r in open_rows:
            total_u += r["unrealized_pnl"] or 0
            lines.append(f"• #{r['id']} {r['symbol']} {r['direction'].upper()} entry {fmt_price(r['fill_price'])} → "
                         f"{fmt_price(r['last_price'])} | uPnL {fmt_usd(r['unrealized_pnl'])} | SL {fmt_price(r['stop_loss'])}"
                         f" | TP {r['tp_hit']} tercapai")
    if pend_rows:
        lines.append(f"Menunggu entry ({len(pend_rows)}):")
        for r in pend_rows:
            lines.append(f"• #{r['id']} {r['symbol']} {r['direction'].upper()} zona {fmt_price(r['entry_low'])}-"
                         f"{fmt_price(r['entry_high'])} | kedaluwarsa {fmt_wib(r['expires_at'])}")
    equity = float(ctx.settings.paper_start_balance) + total_realized("live_sim")
    lines.append(f"Total uPnL: {fmt_usd(total_u)} | ekuitas (realized): {fmt_usd(equity)}")
    lines.append(DISCLAIMER)
    keep = ("id", "symbol", "direction", "status", "entry_low", "entry_high", "fill_price", "last_price", "stop_loss",
            "tp_hit", "qty", "remaining_qty", "unrealized_pnl", "realized_pnl", "expires_at", "source_title")
    return CommandResult(text="\n".join(lines), data=[{k: r[k] for k in keep} for r in rows])


async def paper_history(ctx: CommandContext, p: HistoryParams) -> CommandResult:
    since, label = period_range(p.period) if p.period else (None, "terbaru")
    gid, glabel = resolve_group(p.group)
    trades = load_closed(since=since, group=gid)
    trades = trades[-p.limit:][::-1]
    if not trades:
        return CommandResult(text=f"📜 Belum ada riwayat trade simulasi ({label}).\n{DISCLAIMER}", data=[])
    lines = [f"📜 *Riwayat paper trading* ({label}{f', grup {glabel}' if glabel else ''})"]
    for t in trades:
        r = f"{t['r_multiple']:+.2f}R" if t.get("r_multiple") is not None else ""
        lines.append(f"• #{t['id']} {t['symbol']} {t['direction'].upper()} - {REASON_ID.get(t['exit_reason'], t['exit_reason'])}"
                     f" | {fmt_usd(t['net_pnl'])} {r} | {fmt_wib(t['closed_at'])}")
    lines.append(DISCLAIMER)
    keep = ("id", "symbol", "direction", "exit_reason", "net_pnl", "r_multiple", "tp_hit", "closed_at", "source_title")
    return CommandResult(text="\n".join(lines), data=[{k: t.get(k) for k in keep} for t in trades])


async def paper_backtest(ctx: CommandContext, p: BacktestParams) -> CommandResult:
    gid, _ = resolve_group(p.group)
    src = ctx.resources.get("backtest_source")
    own = src is None
    if own:
        src = default_source(ctx.settings)
    try:
        res = await run_backtest(days=p.days, group=gid, source=src)
    finally:
        if own:
            await src.aclose()
    activity("paper", "backtest", f"Backtest {res['run_id']} selesai: {res['trades']} trade", actor=ctx.user.actor)
    data = {k: v for k, v in res.items() if k != "results"}
    return CommandResult(text=format_report(res), data=data)


async def paper_reset(ctx: CommandContext, p: ResetParams) -> CommandResult:
    n = delete_trades("live_sim")
    m = 0
    if p.include_backtest:
        m = delete_trades("backtest")
        execute("DELETE FROM paper_backtest_runs")
    set_setting("paper.reset_at", utcnow(), by=ctx.user.actor)
    audit(ctx.user.actor, "paper.reset", "success", details={"live_sim_deleted": n, "backtest_deleted": m})
    activity("paper", "reset", f"Paper trading direset: {n} trade simulasi dihapus", actor=ctx.user.actor)
    return CommandResult(
        text=(f"🧹 Paper trading direset: {n} trade simulasi dihapus"
              f"{f', {m} trade backtest dihapus' if p.include_backtest else ''}. Sinyal lama tidak dibuka ulang; "
              f"ekuitas kembali ke {fmt_usd(ctx.settings.paper_start_balance)}.\n{DISCLAIMER}"),
        data={"live_sim_deleted": n, "backtest_deleted": m})


def _reset_confirm(p: BaseModel) -> str:
    extra = " dan semua hasil backtest" if getattr(p, "include_backtest", False) else ""
    row = query_one("SELECT COUNT(*) AS n FROM paper_trades WHERE mode='live_sim'")
    return f"Hapus semua {row['n'] if row else 0} trade simulasi (live_sim){extra}. Statistik paper kembali ke nol."


def register(reg: CommandRegistry) -> None:
    reg.command("paper.stats", module="core", permission="paper.read", params=StatsParams,
                summary="Statistik paper trading: berapa sinyal mencapai target, win rate, PF, drawdown per periode/grup",
                examples=["berapa banyak sinyal yang berhasil mencapai target dalam simulasi minggu ini?",
                          "win rate paper trading bulan ini", "statistik simulasi hari ini",
                          "performa sinyal grup X 30 hari terakhir"],
                keywords=["statistik", "stats", "win rate", "winrate", "performa", "mencapai target", "berhasil",
                          "profit factor", "drawdown", "simulasi", "paper"])(paper_stats)
    reg.command("paper.positions", module="core", permission="paper.read",
                summary="Posisi paper trading yang terbuka / menunggu entry beserta PnL belum terealisasi",
                examples=["posisi simulasi apa saja yang masih terbuka?", "lihat posisi paper",
                          "ada order simulasi yang pending?"],
                keywords=["posisi", "positions", "open", "terbuka", "pending", "unrealized", "floating"])(paper_positions)
    reg.command("paper.history", module="core", permission="paper.read", params=HistoryParams,
                summary="Riwayat trade simulasi yang sudah selesai",
                examples=["riwayat paper trading", "10 trade simulasi terakhir", "history simulasi minggu ini"],
                keywords=["riwayat", "history", "histori", "trade terakhir", "closed"])(paper_history)
    reg.command("paper.backtest", module="paper", permission="paper.manage", params=BacktestParams,
                summary="Backtest: putar ulang sinyal tersimpan terhadap data candle historis (simulasi)",
                examples=["backtest sinyal 30 hari terakhir", "jalankan backtest 7 hari",
                          "uji ulang sinyal grup X sebulan"],
                keywords=["backtest", "uji ulang", "replay", "simulasi historis"])(paper_backtest)
    reg.command("paper.reset", module="paper", permission="paper.reset", params=ResetParams, destructive=True,
                confirm_text=_reset_confirm,
                summary="Reset paper trading: hapus semua trade simulasi (perlu konfirmasi)",
                examples=["reset paper trading", "hapus semua trade simulasi", "mulai ulang simulasi dari nol"],
                keywords=["reset paper", "reset simulasi", "hapus simulasi", "mulai ulang"])(paper_reset)
