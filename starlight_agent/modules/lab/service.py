"""Daily job + message formatting for the Strategy Lab (shared by the lab worker and the bot commands)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from ...core.activity import activity
from ...core.notify import notify
from ...core.settings_store import get_setting, set_setting
from ...db import dumps, execute, loads, parse_iso, query, query_one, utcnow
from . import data as D
from . import evaluate as E
from . import regimes as R
from .strategies import BY_NAME, VERSION

log = logging.getLogger("lab")

DISCLAIMER = ("⚠️ Simulasi dari data harian purbayasadewa.id, bukan saran investasi. Hasil lalu tidak menjamin hasil "
              "nanti; biaya (fee/slippage) adalah asumsi.")
FORWARD_DAYS_DEFAULT = 14
# A strategy is only called "lolos" when it clears ALL of these; otherwise it is just a candidate or a loser.
PASS_MIN_CONSISTENCY, PASS_MIN_PF, PASS_MIN_OOS_PF = 0.55, 1.3, 1.0
PASS_MIN_OOS_TRADES = 20      # an out-of-sample PF from a dozen trades is noise

WIB = timezone(timedelta(hours=7), "WIB")


# ----------------------------------------------------------------------------- formatting

def pct(x: float | None, d: int = 1, sign: bool = True) -> str:
    if x is None:
        return "-"
    return f"{x * 100:+.{d}f}%" if sign else f"{x * 100:.{d}f}%"


def pf_s(x: float | None) -> str:
    return "-" if x is None else ("∞" if x == float("inf") else f"{x:.2f}")


def passes(s: dict) -> bool:
    return bool(s["enough_data"] and (s["consistency"] or 0) >= PASS_MIN_CONSISTENCY
                and (s["pf"] or 0) >= PASS_MIN_PF and (s["oos_pf"] or 0) >= PASS_MIN_OOS_PF
                and (s.get("oos_trades") or 0) >= PASS_MIN_OOS_TRADES)


def fmt_price(x: float | None) -> str:
    if x is None:
        return "-"
    return f"{x:,.2f}" if x >= 100 else f"{x:,.4f}".rstrip("0").rstrip(".")


def forward_window() -> tuple[int | None, int | None]:
    return get_setting("lab.forward_start_ms"), get_setting("lab.forward_end_ms")


def ensure_forward_window(now_ms: int | None = None) -> tuple[int, int]:
    """Start the forward test once (and restart it only if the strategy VERSION changed)."""
    start, end = forward_window()
    if start is None or get_setting("lab.forward_version") != VERSION:
        now_ms = now_ms or E.now_ms()
        days = int(get_setting("lab.forward_days") or FORWARD_DAYS_DEFAULT)
        start, end = now_ms, now_ms + days * D.DAY_MS
        set_setting("lab.forward_start_ms", start, by="lab")
        set_setting("lab.forward_end_ms", end, by="lab")
        set_setting("lab.forward_version", VERSION, by="lab")
        set_setting("lab.final_report_sent", False, by="lab")
        activity("lab", "forward_start", f"Forward test dimulai (versi strategi {VERSION}, {days} hari)")
    return int(start), int(end)


def format_backtest(r: dict, top: int = 12) -> str:
    bh = r["benchmark"]
    rows = r["strategies"][:top]
    lines = [f"🧪 *Strategy Lab — backtest* ({len(r['assets'])} aset, ±2 tahun data harian situs)",
             f"Pembanding buy&hold: portofolio {pct(bh['portfolio_return'])}, drawdown maks {pct(bh['portfolio_mdd'], 0, False)}",
             "Urutan: konsistensi (porsi aset×periode yang untung). *OOS* = 40% data terakhir."]
    any_pass = False
    for i, s in enumerate(rows, 1):
        ok = passes(s)
        any_pass |= ok
        tag = "✅ lolos" if ok else ("⏳ sampel kecil" if not s["enough_data"] else "❌ belum lolos")
        bh_note = ""
        if s.get("kinds"):
            bh_note = f" [vs buy&hold {'/'.join(s['kinds'])} {pct(s.get('bh_portfolio_return'))}]"
        lines.append(f"{i}. *{s['label']}* {tag}{bh_note}\n   konsistensi {pct(s['consistency'], 0, False)} · PF {pf_s(s['pf'])} · "
                     f"WR {pct(s['win_rate'], 0, False)} · {s['trades']} trade · OOS PF {pf_s(s['oos_pf'])} · "
                     f"portofolio {pct(s['portfolio_return'])} (DD {pct(s['portfolio_mdd'], 0, False)})")
    lines.append("")
    if any_pass:
        lines.append("Ada strategi yang lolos syarat (konsistensi ≥55%, PF ≥1,3, OOS PF ≥1 dari ≥20 trade OOS). Syarat ini "
                     "belum menjamin untung di depan; uji maju yang menentukan.")
    else:
        lines.append("Belum ada strategi yang terbukti konsisten di data ini (syarat: konsistensi ≥55%, PF ≥1,3, OOS PF ≥1 dari ≥20 trade OOS, "
                     "min. 30 trade). Periode ini juga pasar turun, jadi strategi hanya diuji di satu kondisi pasar.")
    if any(s.get("shorts") for s in rows):
        lines.append("⚠️ Strategi short/long-short diuji di periode kripto turun besar, jadi hasilnya cenderung terlihat bagus "
                     "dan belum teruji di pasar naik. Kelima koin bergerak searah, jadi sampel efektifnya kecil. Funding memakai riwayat nyata Gate.io bila tersedia. Ada 27 strategi yang "
                     "dibandingkan: makin banyak yang diuji, makin besar peluang satu terlihat bagus karena kebetulan.")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def format_forward(f: dict, end_ms: int | None = None) -> str:
    start = datetime.fromtimestamp(f["start_ms"] / 1000, WIB)
    left = ""
    if end_ms:
        d = (datetime.fromtimestamp(end_ms / 1000, WIB).date() - datetime.now(WIB).date()).days
        left = f", selesai {datetime.fromtimestamp(end_ms / 1000, WIB):%d/%m} ({max(d, 0)} hari lagi)"
    lines = [f"🔬 *Strategy Lab — uji maju* (mulai {start:%d/%m %H:%M} WIB{left}; {f['bars_elapsed']} bar harian terkumpul)",
             f"Pembanding buy&hold: {pct(f['benchmark']['portfolio_return'])}"]
    for i, s in enumerate(f["strategies"], 1):
        lines.append(f"{i}. *{s['label']}*: {pct(s['portfolio_return'])} · {s['trades']} trade selesai · "
                     f"WR {pct(s['win_rate'], 0, False)} · {s['open_positions']} posisi terbuka")
    if f["bars_elapsed"] < 10:
        lines.append("Data masih sangat sedikit; urutan di atas belum berarti apa-apa.")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def proof_note(bt: dict, names: set[str] | list[str]) -> str:
    """Say plainly whether the strategies behind a signal have cleared the backtest bar."""
    ok = [s["label"] for s in bt["strategies"] if s["name"] in set(names) and passes(s)]
    if ok:
        short_ok = any(s["shorts"] for s in bt["strategies"] if s["name"] in set(names) and passes(s))
        extra = (" Yang short lolos di pasar kripto yang turun besar; belum teruji di pasar naik." if short_ok else "")
        return "✅ Lolos syarat backtest: " + ", ".join(ok) + " (belum terbukti di uji maju)." + extra
    return ("⚠️ Belum ada strategi yang lolos backtest (PF ≥1,3, konsisten ≥55%, OOS PF ≥1). Sinyal di bawah hanya "
            "bahan uji maju; JANGAN dieksekusi dengan uang sungguhan sebelum ada yang terbukti.")


def format_flips(flips: list[dict], standing: list[dict]) -> str:
    lines = []
    if flips:
        lines.append("*Perubahan sinyal (bar terakhir):*")
        for s in flips:
            verb = {"enter": "BELI", "exit": "KELUAR (tutup long)", "short": "SHORT",
                    "cover": "TUTUP SHORT"}.get(s["action"], s["action"].upper())
            stop = f", stop ≈ {fmt_price(s['stop'])}" if s["action"] in ("enter", "short") and s["stop"] else ""
            lines.append(f"• {verb} *{s['name']}* — {s['label']} (harga {fmt_price(s['price'])}{stop})")
    else:
        lines.append("Tidak ada perubahan sinyal pada bar terakhir.")
    if standing:
        by = {}
        for s in standing:
            key = s["name"] + (" [short]" if s.get("side") == -1 else "")
            by.setdefault(key, []).append(s["strategy"])
        lines.append("*Posisi aktif menurut strategi:* " + "; ".join(f"{k} ({len(v)})" for k, v in sorted(by.items())))
    return "\n".join(lines)


# ----------------------------------------------------------------------------- daily job

def regime_result(max_age_hours: float = 24.0, force: bool = False) -> dict | None:
    """Latest regime test (cached in lab_runs; recomputed at most daily). None while the history is not downloaded."""
    if not R.history_ready():
        return None
    row = query_one("SELECT created_at, summary_json FROM lab_runs WHERE kind='regime' ORDER BY id DESC LIMIT 1")
    if row and not force:
        t = parse_iso(row["created_at"])
        if t and (datetime.now(timezone.utc) - t).total_seconds() < max_age_hours * 3600:
            return loads(row["summary_json"])
    res = R.run_regimes()
    execute("INSERT INTO lab_runs(kind, created_at, summary_json) VALUES ('regime', ?, ?)", (utcnow(), dumps(res)))
    return res


async def ensure_history() -> str | None:
    """Download the long crypto history once (retry at most every 6h while it is missing)."""
    if R.history_ready() and R.funding_ready():
        return None
    last = get_setting("lab.hist_try_ms")
    now = E.now_ms()
    if last and now - int(last) < 6 * 3_600_000:
        return None
    set_setting("lab.hist_try_ms", now, by="lab")
    res = {}
    if not R.history_ready():
        res.update(await R.fetch_history())
    if not R.funding_ready():
        res.update({f"funding:{k}": v for k, v in (await R.fetch_funding()).items()})
    bad = {k: v for k, v in res.items() if not v.startswith("ok")}
    activity("lab", "history", f"Riwayat kripto diunduh: {len(res) - len(bad)}/{len(res)} koin ok")
    return "ok" if not bad else f"gagal: {', '.join(bad)}"


def format_regimes(r: dict, top: int = 10) -> str:
    lines = ["🌗 *Strategy Lab — uji per kondisi pasar* (kripto BTC/ETH/BNB/SOL/XRP)",
             f"Sumber harga: {r['source']}. Funding short/long-short: {r.get('funding', '-')}. "
             "Periode ditetapkan sebelum melihat hasil.", "Pembanding buy&hold:"]
    for g in r["regimes"]:
        lines.append(f"• {g['label']}: {pct(g['bh_return'], 0)} (DD {pct(g['bh_mdd'], 0, False)}, {g['assets']} koin)")
    lines.append("")
    keys = [g["key"] for g in r["regimes"]]
    short = {g["key"]: g["label"].split(" (")[0] for g in r["regimes"]}
    robust = [s for s in r["strategies"] if s["robust"]]
    for i, s in enumerate(r["strategies"][:top], 1):
        tag = "✅ untung di semua periode" if s["robust"] else f"{s['regimes_profitable']}/{s['regimes_total']} periode untung"
        cells = " · ".join(f"{short[k]} {pct(s['per_regime'][k]['ret'], 0)}" for k in keys if s["per_regime"][k]["assets"])
        sens = ""
        if s.get("shorts") and s.get("scenarios"):
            sc = s["scenarios"]
            sens = (f"\n   funding: nyata {sc['real']['regimes_profitable']}/{sc['real']['regimes_total']} · "
                    f"diabaikan {sc['none']['regimes_profitable']}/{sc['none']['regimes_total']} · "
                    f"konservatif {sc['adverse']['regimes_profitable']}/{sc['adverse']['regimes_total']} periode untung")
        lines.append(f"{i}. *{s['label']}* — {tag}\n   {cells}{sens}")
    lines.append("")
    if robust:
        lines.append(f"Lolos semua periode: {', '.join(s['label'] for s in robust)} (dengan funding nyata).")
    else:
        lines.append("Tidak ada strategi yang untung di semua periode setelah funding nyata dihitung.")
    ignored = [s["label"] for s in r["strategies"] if s.get("shorts") and s["scenarios"]["none"]["robust"] and not s["robust"]]
    if ignored:
        lines.append("Hanya lolos jika funding diabaikan: " + ", ".join(ignored) + ". Jadi funding yang menggugurkannya.")
    lines.append("⚠️ Hanya 5 koin yang sekarang masih besar (bias penyintas, menguntungkan strategi beli). Periode terakhir sama "
                 "dengan jendela situs yang sudah dilihat sebelumnya, jadi bukan ujian yang benar-benar baru. Memilih 1 dari 27 "
                 "strategi setelah melihat hasil juga menambah risiko kebetulan.")
    lines.append("⚠️ Simulasi dari data harian Binance spot, bukan saran investasi. Hasil lalu tidak menjamin hasil nanti; "
                 "biaya (fee/slippage) adalah asumsi; funding memakai riwayat Gate.io, bukan bursa tempat Anda trading.")
    return "\n".join(lines)


def notify_strategies(backtest_result: dict | None = None) -> list[str]:
    """Strategies whose flips are pushed to Telegram: setting override, else the 3 most consistent in the backtest."""
    chosen = get_setting("lab.notify_strategies")
    if isinstance(chosen, list) and chosen:
        return [c for c in chosen if c in BY_NAME]
    r = backtest_result or E.backtest()
    rows = r["strategies"]
    reg = None
    try:
        reg = regime_result()
    except Exception:
        log.exception("regime test failed")
    robust = {s["name"] for s in (reg["strategies"] if reg else []) if s["robust"]}
    ordered = ([s for s in rows if s["name"] in robust] + [s for s in rows if passes(s) and s["name"] not in robust]
               + [s for s in rows if not passes(s) and s["name"] not in robust])          # robust, passers, then by rank
    return [s["name"] for s in ordered[:int(get_setting("lab.notify_top") or 3)]]


def record_signals() -> int:
    """Persist today's flips (idempotent). Returns how many were new."""
    flips, _ = E.signal_flips()
    new = 0
    for s in flips:
        cur = execute("INSERT OR IGNORE INTO lab_signals(bar_ms, strategy, symbol, action, price, stop, created_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (s["bar_ms"], s["strategy"], s["symbol"], s["action"], s["price"], s["stop"], utcnow()))
        new += cur.rowcount or 0
    return new


async def refresh_and_record() -> dict:
    res = await D.refresh_assets()
    failed = {k: v for k, v in res.items() if not v.startswith("ok")}
    new = record_signals()
    if failed and len(failed) >= len(res) // 2:
        activity("lab", "fetch_failed", f"Ambil data situs gagal untuk {len(failed)}/{len(res)} aset", level="warning")
    return {"ok": len(res) - len(failed), "failed": failed, "new_signals": new}


def send_daily_digest(force: bool = False) -> bool:
    """One message per day (after 07:00 WIB): new flips of the top strategies + forward-test standing."""
    now = datetime.now(WIB)
    today = now.date().isoformat()
    if not force and (now.hour < int(get_setting("lab.digest_hour_local") or 7) or get_setting("lab.last_digest") == today):
        return False
    start, end = ensure_forward_window()
    bt = E.backtest()
    names = set(notify_strategies(bt))
    flips, standing = E.signal_flips()
    flips = [s for s in flips if s["strategy"] in names]
    standing = [s for s in standing if s["strategy"] in names]
    fwd = E.forward(start)
    top = fwd["strategies"][:3]
    lines = ["📡 *Sinyal simulasi harian* (BUKAN perintah trading; Anda yang memutuskan)",
             "Strategi dipantau: " + ", ".join(BY_NAME[n].label for n in names), proof_note(bt, names), "",
             format_flips(flips, standing), "",
             f"*Uji maju* (hari ke-{fwd['bars_elapsed']}): buy&hold {pct(fwd['benchmark']['portfolio_return'])}"]
    for s in top:
        lines.append(f"• {s['label']}: {pct(s['portfolio_return'])} ({s['trades']} trade)")
    lines.append(DISCLAIMER)
    notify("\n".join(lines))
    set_setting("lab.last_digest", today, by="lab")
    execute("UPDATE lab_signals SET notified=1 WHERE notified=0")
    return True


def maybe_final_report(now_ms: int | None = None) -> bool:
    now_ms = now_ms or E.now_ms()
    start, end = forward_window()
    if start is None or end is None or now_ms < end or get_setting("lab.final_report_sent"):
        return False
    f = E.forward(int(start))
    bt = E.backtest()
    text = ("🏁 *Uji maju 2 minggu selesai*\n" + format_forward(f, None) +
            "\n\n*Catatan jujur:* ±10 bar harian dan beberapa trade per strategi terlalu sedikit untuk memilih pemenang. "
            "Pakai ini untuk memastikan strategi berperilaku seperti hasil backtest, bukan sebagai bukti untung. "
            "Perpanjang uji maju bila belum ada ≥30 trade selesai.\n\n" + format_backtest(bt, top=5))
    notify(text)
    set_setting("lab.final_report_sent", True, by="lab")
    activity("lab", "forward_done", "Laporan akhir uji maju terkirim")
    return True
