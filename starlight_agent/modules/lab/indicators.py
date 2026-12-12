"""Plain-python indicators over lists of floats. Index i only uses data up to and including i (no look-ahead).
Warm-up positions are None."""
from __future__ import annotations

from typing import Sequence

Series = list


def sma(x: Sequence[float], n: int) -> Series:
    out: Series = [None] * len(x)
    s = 0.0
    for i, v in enumerate(x):
        s += v
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(x: Sequence[float], n: int) -> Series:
    out: Series = [None] * len(x)
    if len(x) < n:
        return out
    k = 2.0 / (n + 1)
    e = sum(x[:n]) / n
    out[n - 1] = e
    for i in range(n, len(x)):
        e = x[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi(close: Sequence[float], n: int = 14) -> Series:
    out: Series = [None] * len(close)
    if len(close) <= n:
        return out
    gain = loss = 0.0
    for i in range(1, n + 1):
        d = close[i] - close[i - 1]
        gain += max(d, 0.0)
        loss += max(-d, 0.0)
    gain /= n
    loss /= n
    out[n] = 100.0 if loss == 0 else 100.0 - 100.0 / (1 + gain / loss)
    for i in range(n + 1, len(close)):
        d = close[i] - close[i - 1]
        gain = (gain * (n - 1) + max(d, 0.0)) / n
        loss = (loss * (n - 1) + max(-d, 0.0)) / n
        out[i] = 100.0 if loss == 0 else 100.0 - 100.0 / (1 + gain / loss)
    return out


def atr(high: Sequence[float], low: Sequence[float], close: Sequence[float], n: int = 14) -> Series:
    out: Series = [None] * len(close)
    if len(close) <= n:
        return out
    tr = [high[0] - low[0]]
    for i in range(1, len(close)):
        tr.append(max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1])))
    a = sum(tr[1:n + 1]) / n
    out[n] = a
    for i in range(n + 1, len(close)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def stdev(x: Sequence[float], n: int) -> Series:
    out: Series = [None] * len(x)
    for i in range(n - 1, len(x)):
        w = x[i - n + 1:i + 1]
        m = sum(w) / n
        out[i] = (sum((v - m) ** 2 for v in w) / n) ** 0.5
    return out


def highest(x: Sequence[float], n: int, shift: int = 1) -> Series:
    """Highest value of the previous n bars (excluding the current one when shift=1)."""
    out: Series = [None] * len(x)
    for i in range(n - 1 + shift, len(x)):
        out[i] = max(x[i - n + 1 - shift:i + 1 - shift])
    return out


def lowest(x: Sequence[float], n: int, shift: int = 1) -> Series:
    out: Series = [None] * len(x)
    for i in range(n - 1 + shift, len(x)):
        out[i] = min(x[i - n + 1 - shift:i + 1 - shift])
    return out


def macd(close: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[Series, Series]:
    ef, es = ema(close, fast), ema(close, slow)
    line: Series = [None if a is None or b is None else a - b for a, b in zip(ef, es)]
    first = next((i for i, v in enumerate(line) if v is not None), None)
    sig: Series = [None] * len(close)
    if first is not None:
        e = ema([v for v in line[first:]], signal)
        for j, v in enumerate(e):
            sig[first + j] = v
    return line, sig
