"""Strategy Lab bot commands. Read-only except lab.refresh (public GETs of chart pages)."""
from __future__ import annotations

from pydantic import BaseModel, Field

from ...orchestrator.registry import CommandContext, CommandRegistry, CommandResult, NoParams
from . import evaluate as E
from . import service as S


class LeaderboardParams(BaseModel):
    mode: str = Field("forward", description="'forward' (uji maju, default), 'backtest' (data historis situs) atau 'regime' (uji pasar naik/turun)")


def cmd_leaderboard(ctx: CommandContext, p: LeaderboardParams) -> CommandResult:
    mode = (p.mode or "forward").strip().lower()
    if mode in ("regime", "rezim", "pasar", "kondisi", "pasar naik", "bull"):
        r = S.regime_result()
        if r is None:
            return CommandResult(text="Riwayat kripto panjang belum diunduh; worker lab akan mengunduhnya sebentar lagi. "
                                      "Coba lagi dalam beberapa menit.", data=None)
        return CommandResult(text=S.format_regimes(r), data=r)
    if mode in ("backtest", "historis", "history", "bt"):
        r = E.backtest()
        return CommandResult(text=S.format_backtest(r), data=r)
    start, end = S.forward_window()
    if start is None:
        return CommandResult(text="Uji maju belum dimulai (worker lab belum berjalan).", data=None)
    f = E.forward(int(start))
    return CommandResult(text=S.format_forward(f, end), data=f)


def cmd_backtest(ctx: CommandContext, p: NoParams) -> CommandResult:
    return cmd_leaderboard(ctx, LeaderboardParams(mode="backtest"))


def cmd_regime(ctx: CommandContext, p: NoParams) -> CommandResult:
    return cmd_leaderboard(ctx, LeaderboardParams(mode="regime"))


def cmd_today(ctx: CommandContext, p: NoParams) -> CommandResult:
    flips, standing = E.signal_flips()
    bt = E.backtest()
    names = set(S.notify_strategies(bt))
    f_all, s_all = flips, standing
    flips = [s for s in flips if s["strategy"] in names]
    standing = [s for s in standing if s["strategy"] in names]
    text = ("📡 *Sinyal simulasi hari ini*\nStrategi dipantau: " + ", ".join(S.BY_NAME[n].label for n in names)
            + "\n" + S.proof_note(bt, names) + "\n\n" + S.format_flips(flips, standing)
            + f"\n\n(Semua strategi: {len(f_all)} perubahan, {len(s_all)} posisi aktif.)\n" + S.DISCLAIMER)
    return CommandResult(text=text, data={"flips": f_all, "standing": s_all})


async def cmd_refresh(ctx: CommandContext, p: NoParams) -> CommandResult:
    res = await S.refresh_and_record()
    bad = ", ".join(f"{k.split(':')[1]}" for k in res["failed"]) or "-"
    return CommandResult(text=f"🔄 Data situs diperbarui: {res['ok']} aset ok, gagal: {bad}; sinyal baru: {res['new_signals']}.",
                         data=res)


def register(reg: CommandRegistry) -> None:
    reg.command(
        "lab.leaderboard", module="core", permission="signals.read", params=LeaderboardParams,
        summary="Peringkat strategi simulasi pada uji maju 2 minggu",
        examples=["peringkat strategi", "hasil uji maju strategi"],
        keywords=["peringkat strategi", "leaderboard", "uji maju", "forward test", "strategi mana", "hasil strategi"],
    )(cmd_leaderboard)
    reg.command(
        "lab.backtest", module="core", permission="signals.read",
        summary="Peringkat strategi pada data historis 2 tahun dari situs",
        examples=["backtest strategi"],
        keywords=["backtest strategi", "strategi historis", "uji data historis"],
    )(cmd_backtest)
    reg.command(
        "lab.regime", module="core", permission="signals.read",
        summary="Uji strategi kripto di periode pasar naik dan turun sejak 2020",
        examples=["uji strategi di pasar naik"],
        keywords=["uji pasar naik", "uji rezim", "pasar naik", "uji kondisi pasar", "pasar naik turun"],
    )(cmd_regime)
    reg.command(
        "lab.today", module="core", permission="signals.read",
        summary="Sinyal simulasi hari ini dari strategi terbaik (beli/keluar + posisi aktif)",
        examples=["sinyal hari ini dari strategi", "ada sinyal beli hari ini?", "posisi strategi sekarang"],
        keywords=["sinyal strategi", "sinyal simulasi", "sinyal beli", "posisi strategi", "sinyal lab"],
    )(cmd_today)
    reg.command(
        "lab.refresh", module="lab", permission="signals.manage",
        summary="Ambil ulang data harian dari purbayasadewa.id sekarang",
        examples=["perbarui data strategi", "refresh data situs"],
        keywords=["perbarui data strategi", "refresh data situs", "refresh lab"],
    )(cmd_refresh)
