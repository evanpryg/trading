"""Fixed-parameter classic strategies. Parameters are textbook defaults, frozen in code and NOT tuned on the data:
tuning on two years of one market is how backtests lie. Changing any parameter means bumping VERSION, which restarts
the forward test so old and new rules are never mixed.

Each strategy maps closed daily bars -> desired position per bar close (1 long, -1 short, 0 flat). The original nine
are long-only (spot / IDX cash trading). Short and long/short variants mirror the same rules and run on CRYPTO ONLY:
IDX retail cannot short and the site's virtual account is spot. The simulator fills at the NEXT bar's open.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import indicators as ind

VERSION = "1"
WARMUP = 100            # every strategy is evaluated from the same bar index, so comparisons are fair

Bars = dict   # {'open': [...], 'high': [...], 'low': [...], 'close': [...]}


@dataclass(frozen=True)
class Strategy:
    name: str
    label: str
    rule: str
    fn: Callable[[Bars], list[int]]
    kinds: tuple[str, ...] | None = None      # None = every tradable asset; else only these asset kinds
    shorts: bool = False


def _state_machine(n: int, enter: list[bool], exit_: list[bool]) -> list[int]:
    pos, out = 0, []
    for i in range(n):
        if pos == 0 and enter[i]:
            pos = 1
        elif pos == 1 and exit_[i]:
            pos = 0
        out.append(pos)
    return out


def _gt(a, b) -> bool:
    return a is not None and b is not None and a > b


def _lt(a, b) -> bool:
    return a is not None and b is not None and a < b


def sma_cross(b: Bars) -> list[int]:
    f, s = ind.sma(b["close"], 20), ind.sma(b["close"], 50)
    return [1 if _gt(f[i], s[i]) else 0 for i in range(len(f))]


def ema_cross(b: Bars) -> list[int]:
    f, s = ind.ema(b["close"], 12), ind.ema(b["close"], 26)
    return [1 if _gt(f[i], s[i]) else 0 for i in range(len(f))]


def trend_sma100(b: Bars) -> list[int]:
    s = ind.sma(b["close"], 100)
    return [1 if _gt(b["close"][i], s[i]) else 0 for i in range(len(s))]


def momentum_90(b: Bars) -> list[int]:
    c = b["close"]
    return [1 if i >= 90 and c[i] > c[i - 90] else 0 for i in range(len(c))]


def donchian_20_10(b: Bars) -> list[int]:
    c = b["close"]
    hh, ll = ind.highest(b["high"], 20), ind.lowest(b["low"], 10)
    return _state_machine(len(c), [_gt(c[i], hh[i]) for i in range(len(c))], [_lt(c[i], ll[i]) for i in range(len(c))])


def rsi_meanrev(b: Bars) -> list[int]:
    r = ind.rsi(b["close"], 14)
    return _state_machine(len(r), [_lt(r[i], 30) for i in range(len(r))], [_gt(r[i], 55) for i in range(len(r))])


def bollinger_meanrev(b: Bars) -> list[int]:
    c = b["close"]
    m, sd = ind.sma(c, 20), ind.stdev(c, 20)
    lower = [None if m[i] is None else m[i] - 2 * sd[i] for i in range(len(c))]
    return _state_machine(len(c), [_lt(c[i], lower[i]) for i in range(len(c))],
                          [_gt(c[i], m[i]) for i in range(len(c))])


def macd_cross(b: Bars) -> list[int]:
    line, sig = ind.macd(b["close"])
    return [1 if _gt(line[i], sig[i]) else 0 for i in range(len(line))]


def trend_pullback(b: Bars) -> list[int]:
    c = b["close"]
    s, r = ind.sma(c, 100), ind.rsi(c, 14)
    en = [_gt(c[i], s[i]) and _lt(r[i], 40) for i in range(len(c))]
    ex = [_lt(c[i], s[i]) or _gt(r[i], 60) for i in range(len(c))]
    return _state_machine(len(c), en, ex)


# ----------------------------------------------------------------------------- short mirrors (0 or -1)

def sma_cross_s(b: Bars) -> list[int]:
    f, s = ind.sma(b["close"], 20), ind.sma(b["close"], 50)
    return [-1 if _lt(f[i], s[i]) else 0 for i in range(len(f))]


def ema_cross_s(b: Bars) -> list[int]:
    f, s = ind.ema(b["close"], 12), ind.ema(b["close"], 26)
    return [-1 if _lt(f[i], s[i]) else 0 for i in range(len(f))]


def trend_sma100_s(b: Bars) -> list[int]:
    s = ind.sma(b["close"], 100)
    return [-1 if _lt(b["close"][i], s[i]) else 0 for i in range(len(s))]


def momentum_90_s(b: Bars) -> list[int]:
    c = b["close"]
    return [-1 if i >= 90 and c[i] < c[i - 90] else 0 for i in range(len(c))]


def donchian_20_10_s(b: Bars) -> list[int]:
    c = b["close"]
    ll, hh = ind.lowest(b["low"], 20), ind.highest(b["high"], 10)
    return [-x for x in _state_machine(len(c), [_lt(c[i], ll[i]) for i in range(len(c))],
                                       [_gt(c[i], hh[i]) for i in range(len(c))])]


def rsi_meanrev_s(b: Bars) -> list[int]:
    r = ind.rsi(b["close"], 14)
    return [-x for x in _state_machine(len(r), [_gt(r[i], 70) for i in range(len(r))],
                                       [_lt(r[i], 45) for i in range(len(r))])]


def bollinger_meanrev_s(b: Bars) -> list[int]:
    c = b["close"]
    m, sd = ind.sma(c, 20), ind.stdev(c, 20)
    upper = [None if m[i] is None else m[i] + 2 * sd[i] for i in range(len(c))]
    return [-x for x in _state_machine(len(c), [_gt(c[i], upper[i]) for i in range(len(c))],
                                       [_lt(c[i], m[i]) for i in range(len(c))])]


def macd_cross_s(b: Bars) -> list[int]:
    line, sig = ind.macd(b["close"])
    return [-1 if _lt(line[i], sig[i]) else 0 for i in range(len(line))]


def trend_pullback_s(b: Bars) -> list[int]:
    c = b["close"]
    s, r = ind.sma(c, 100), ind.rsi(c, 14)
    en = [_lt(c[i], s[i]) and _gt(r[i], 60) for i in range(len(c))]
    ex = [_gt(c[i], s[i]) or _lt(r[i], 40) for i in range(len(c))]
    return [-x for x in _state_machine(len(c), en, ex)]


def buy_hold(b: Bars) -> list[int]:
    return [1] * len(b["close"])


STRATEGIES: list[Strategy] = [
    Strategy("sma_cross", "SMA 20/50 cross", "Beli saat SMA20 di atas SMA50, keluar saat di bawah", sma_cross),
    Strategy("ema_cross", "EMA 12/26 cross", "Beli saat EMA12 di atas EMA26, keluar saat di bawah", ema_cross),
    Strategy("trend_sma100", "Tren SMA100", "Beli saat harga di atas SMA100, keluar saat di bawah", trend_sma100),
    Strategy("momentum_90", "Momentum 90 hari", "Beli saat harga lebih tinggi dari 90 hari lalu", momentum_90),
    Strategy("donchian", "Breakout Donchian 20/10", "Beli saat tembus high 20 hari, keluar saat tembus low 10 hari",
             donchian_20_10),
    Strategy("macd", "MACD 12/26/9", "Beli saat MACD di atas garis sinyal, keluar saat di bawah", macd_cross),
    Strategy("rsi_meanrev", "RSI 14 rebound", "Beli saat RSI < 30, keluar saat RSI > 55", rsi_meanrev),
    Strategy("bollinger", "Bollinger rebound", "Beli saat close di bawah band bawah (20,2), keluar di garis tengah",
             bollinger_meanrev),
    Strategy("trend_pullback", "Pullback dalam tren", "Beli saat di atas SMA100 dan RSI < 40; keluar RSI > 60 atau di bawah SMA100",
             trend_pullback),
]
CRYPTO = ("crypto",)
_SHORT_FNS = {
    "sma_cross": sma_cross_s, "ema_cross": ema_cross_s, "trend_sma100": trend_sma100_s, "momentum_90": momentum_90_s,
    "donchian": donchian_20_10_s, "macd": macd_cross_s, "rsi_meanrev": rsi_meanrev_s, "bollinger": bollinger_meanrev_s,
    "trend_pullback": trend_pullback_s,
}
_SHORT_RULE = {
    "sma_cross": "Short saat SMA20 di bawah SMA50", "ema_cross": "Short saat EMA12 di bawah EMA26",
    "trend_sma100": "Short saat harga di bawah SMA100", "momentum_90": "Short saat harga lebih rendah dari 90 hari lalu",
    "donchian": "Short saat tembus low 20 hari, tutup saat tembus high 10 hari",
    "macd": "Short saat MACD di bawah garis sinyal", "rsi_meanrev": "Short saat RSI > 70, tutup saat RSI < 45",
    "bollinger": "Short saat close di atas band atas (20,2), tutup di garis tengah",
    "trend_pullback": "Short saat di bawah SMA100 dan RSI > 60; tutup RSI < 40 atau di atas SMA100",
}


def _combine(long_fn, short_fn):
    return lambda b: [x + y for x, y in zip(long_fn(b), short_fn(b))]      # rules never fire both at once


SHORT_STRATEGIES: list[Strategy] = []
LS_STRATEGIES: list[Strategy] = []
for _st in list(STRATEGIES):
    _sf = _SHORT_FNS[_st.name]
    SHORT_STRATEGIES.append(Strategy(f"{_st.name}_short", f"{_st.label} · short", _SHORT_RULE[_st.name], _sf,
                                     kinds=CRYPTO, shorts=True))
    LS_STRATEGIES.append(Strategy(f"{_st.name}_ls", f"{_st.label} · long/short", _st.rule + "; " + _SHORT_RULE[_st.name],
                                  _combine(_st.fn, _sf), kinds=CRYPTO, shorts=True))
STRATEGIES = STRATEGIES + SHORT_STRATEGIES + LS_STRATEGIES

BENCHMARK = Strategy("buy_hold", "Buy & hold (pembanding)", "Beli di awal dan tahan", buy_hold)
BY_NAME = {s.name: s for s in STRATEGIES}
