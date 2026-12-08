"""Alternative READ-ONLY public market-data sources, used when Bybit is unreachable (ISP block).

* ``GateFuturesSource``  - Gate.io USDT perpetual futures (closest to Bybit linear perpetuals)
* ``BinanceSpotSource``  - Binance public market-data mirror (data-api.binance.vision), spot prices
* ``ChainSource``        - tries sources in order (bybit -> gate -> binance by default)

Public market endpoints only: no API key, no signing, no account/order endpoints. Like
BybitPublicSource, each client hard-whitelists the paths it may call, so none of this can trade.

Symbols are Bybit-style (``BTCUSDT``). Bybit's scaled contracts (``1000PEPEUSDT``) are mapped to the
base asset on the other venue and prices are multiplied back, so stored candles stay comparable.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import httpx

from .sources import (INTERVAL_MS, Kline, MarketDataError, MarketDataSource, SourceApiError,
                      SourceUnreachable, _f)
from .util import ms_to_iso

log = logging.getLogger("market.alt_sources")

_SCALED = re.compile(r"^(1000000|100000|10000|1000)([A-Z0-9]+)USDT$")
UA = {"User-Agent": "starlight-agent/0.1 (read-only market data)"}


def split_symbol(symbol: str) -> tuple[str, float]:
    """'1000PEPEUSDT' -> ('PEPE', 1000.0); 'BTCUSDT' -> ('BTC', 1.0)."""
    s = symbol.upper()
    m = _SCALED.match(s)
    if m:
        return m.group(2), float(m.group(1))
    if not s.endswith("USDT") or len(s) <= 4:
        raise SourceApiError(f"simbol tidak didukung: {symbol}")
    return s[:-4], 1.0


def _scale(v: float | None, mult: float) -> float | None:
    return v * mult if v is not None else None


class _HttpSource(MarketDataSource):
    allowed_paths: frozenset[str] = frozenset()

    def __init__(self, base_url: str, proxy: str | None = None, *, timeout: float = 10.0,
                 min_interval: float = 0.2, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self._min_interval = min_interval
        self._last_req = 0.0
        self._lock = asyncio.Lock()
        kw: dict[str, Any] = {"base_url": self.base_url, "timeout": httpx.Timeout(timeout), "headers": UA}
        if proxy:
            kw["proxy"] = proxy
        if transport is not None:
            kw["transport"] = transport
        self._client = httpx.AsyncClient(**kw)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: dict[str, Any]) -> Any:
        if path not in self.allowed_paths:          # hard guard: public market endpoints only
            raise ValueError(f"endpoint not allowed: {path}")
        async with self._lock:
            wait = self._min_interval - (time.monotonic() - self._last_req)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_req = time.monotonic()
        try:
            resp = await self._client.get(path, params={k: v for k, v in params.items() if v is not None})
        except httpx.TransportError as e:
            raise SourceUnreachable(f"{self.name}: {type(e).__name__}: {e}"[:300]) from e
        if resp.status_code in (403, 418, 429, 451) or resp.status_code >= 500:
            raise SourceUnreachable(f"{self.name}: HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as e:
            raise SourceUnreachable(f"{self.name}: non-JSON response (blocked?)") from e
        if resp.status_code >= 400:
            msg = body.get("label") or body.get("msg") if isinstance(body, dict) else None
            raise SourceApiError(f"{self.name}: HTTP {resp.status_code} {msg or ''}".strip())
        return body


# ------------------------------------------------------------------ Gate.io USDT perpetuals

GATE_INTERVALS = {"1": "1m", "5": "5m", "15": "15m", "30": "30m", "60": "1h", "240": "4h", "D": "1d"}


class GateFuturesSource(_HttpSource):
    name = "gate"
    allowed_paths = frozenset({"/api/v4/futures/usdt/tickers", "/api/v4/futures/usdt/candlesticks",
                               "/api/v4/futures/usdt/funding_rate"})

    def __init__(self, base_url: str = "https://api.gateio.ws", proxy: str | None = None, **kw):
        super().__init__(base_url, proxy, **kw)

    @staticmethod
    def contract(symbol: str) -> tuple[str, float]:
        base, mult = split_symbol(symbol)
        return f"{base}_USDT", mult

    async def get_ticker(self, symbol: str) -> dict | None:
        c, mult = self.contract(symbol)
        rows = await self._get("/api/v4/futures/usdt/tickers", {"contract": c})
        if not rows:
            return None
        return self.parse_ticker(rows[0], symbol, mult)

    @staticmethod
    def parse_ticker(t: dict, symbol: str, mult: float = 1.0) -> dict:
        return {
            "symbol": symbol,
            "last_price": _scale(_f(t.get("last")), mult),
            "mark_price": _scale(_f(t.get("mark_price")), mult),
            "index_price": _scale(_f(t.get("index_price")), mult),
            "price_change_24h_pct": _f(t.get("change_percentage")),    # already a percentage
            "high_24h": _scale(_f(t.get("high_24h")), mult),
            "low_24h": _scale(_f(t.get("low_24h")), mult),
            "volume_24h": _f(t.get("volume_24h_base")),
            "turnover_24h": _f(t.get("volume_24h_quote")),
            "open_interest": None,
            "funding_rate": _f(t.get("funding_rate")),
            "next_funding_at": None,
        }

    @staticmethod
    def parse_klines(rows: list, mult: float = 1.0) -> list[Kline]:
        out = []
        for r in rows or []:
            try:
                out.append(Kline(int(r["t"]) * 1000, float(r["o"]) * mult, float(r["h"]) * mult,
                                 float(r["l"]) * mult, float(r["c"]) * mult, _f(r.get("v")), _f(r.get("sum"))))
            except (TypeError, ValueError, KeyError):
                continue
        out.sort(key=lambda k: k.open_time_ms)
        return out

    async def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int,
                         max_pages: int = 50) -> list[Kline]:
        gi, step = GATE_INTERVALS.get(interval), INTERVAL_MS.get(interval)
        if gi is None or step is None:
            raise SourceApiError(f"gate: interval {interval} tidak didukung")
        c, mult = self.contract(symbol)
        found: dict[int, Kline] = {}
        cursor, pages = start_ms, 0
        while cursor <= end_ms and pages < max_pages:
            window_end = min(end_ms, cursor + 1999 * step)          # Gate: max 2000 points per query
            rows = await self._get("/api/v4/futures/usdt/candlesticks",
                                   {"contract": c, "interval": gi, "from": cursor // 1000, "to": window_end // 1000})
            for k in self.parse_klines(rows, mult):
                if start_ms <= k.open_time_ms <= end_ms:
                    found[k.open_time_ms] = k
            pages += 1
            cursor = window_end + step
        return [found[t] for t in sorted(found)]

    async def get_funding(self, symbol: str, limit: int = 1) -> list[dict]:
        c, _ = self.contract(symbol)
        rows = await self._get("/api/v4/futures/usdt/funding_rate", {"contract": c, "limit": limit})
        out = [{"funding_rate": _f(r.get("r")), "ts_ms": int(r.get("t") or 0) * 1000} for r in rows or []]
        return sorted(out, key=lambda x: x["ts_ms"], reverse=True)


# ------------------------------------------------------------------ Binance spot (public mirror)

BINANCE_INTERVALS = {"1": "1m", "3": "3m", "5": "5m", "15": "15m", "30": "30m", "60": "1h", "120": "2h",
                     "240": "4h", "D": "1d"}


class BinanceSpotSource(_HttpSource):
    name = "binance_spot"
    allowed_paths = frozenset({"/api/v3/ticker/24hr", "/api/v3/klines"})

    def __init__(self, base_url: str = "https://data-api.binance.vision", proxy: str | None = None, **kw):
        super().__init__(base_url, proxy, **kw)

    @staticmethod
    def pair(symbol: str) -> tuple[str, float]:
        base, mult = split_symbol(symbol)
        return f"{base}USDT", mult

    async def get_ticker(self, symbol: str) -> dict | None:
        p, mult = self.pair(symbol)
        t = await self._get("/api/v3/ticker/24hr", {"symbol": p})
        if not isinstance(t, dict) or not t.get("lastPrice"):
            return None
        return {
            "symbol": symbol,
            "last_price": _scale(_f(t.get("lastPrice")), mult),
            "mark_price": None, "index_price": None,
            "price_change_24h_pct": _f(t.get("priceChangePercent")),
            "high_24h": _scale(_f(t.get("highPrice")), mult),
            "low_24h": _scale(_f(t.get("lowPrice")), mult),
            "volume_24h": _f(t.get("volume")),
            "turnover_24h": _f(t.get("quoteVolume")),
            "open_interest": None, "funding_rate": None, "next_funding_at": None,
        }

    async def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int,
                         max_pages: int = 50) -> list[Kline]:
        bi, step = BINANCE_INTERVALS.get(interval), INTERVAL_MS.get(interval)
        if bi is None or step is None:
            raise SourceApiError(f"binance: interval {interval} tidak didukung")
        p, mult = self.pair(symbol)
        found: dict[int, Kline] = {}
        cursor, pages = start_ms, 0
        while cursor <= end_ms and pages < max_pages:
            window_end = min(end_ms, cursor + 999 * step)
            rows = await self._get("/api/v3/klines", {"symbol": p, "interval": bi, "startTime": cursor,
                                                      "endTime": window_end, "limit": 1000})
            for r in rows or []:
                try:
                    k = Kline(int(r[0]), float(r[1]) * mult, float(r[2]) * mult, float(r[3]) * mult,
                              float(r[4]) * mult, _f(r[5]), _f(r[7]) if len(r) > 7 else None)
                except (TypeError, ValueError, IndexError):
                    continue
                if start_ms <= k.open_time_ms <= end_ms:
                    found[k.open_time_ms] = k
            pages += 1
            cursor = window_end + step
        return [found[t] for t in sorted(found)]


# ------------------------------------------------------------------ chain

class ChainSource(MarketDataSource):
    """Try sources in order. A source that is unreachable is skipped for ``cooldown`` seconds.

    Raises SourceUnreachable only if no source could be reached at all; SourceApiError if every
    reachable source rejected the request (e.g. unknown symbol)."""

    def __init__(self, sources: list[MarketDataSource], cooldown: float = 300.0):
        self.sources = sources
        self.cooldown = cooldown
        self._down_until: dict[str, float] = {}
        self.last_used: str | None = None

    @property
    def name(self) -> str:  # type: ignore[override]
        return self.last_used or "+".join(s.name for s in self.sources)

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        return {s.name: ("cooldown" if self._down_until.get(s.name, 0) > now else "ok") for s in self.sources}

    async def _call(self, method: str, *args: Any) -> Any:
        now = time.monotonic()
        api_err: MarketDataError | None = None
        unreach: MarketDataError | None = None
        candidates = [s for s in self.sources if self._down_until.get(s.name, 0) <= now] or list(self.sources)
        for src in candidates:
            try:
                out = await getattr(src, method)(*args)
            except SourceUnreachable as e:
                self._down_until[src.name] = time.monotonic() + self.cooldown
                unreach = e
                continue
            except SourceApiError as e:
                api_err = e
                continue
            if out is None and method == "get_ticker":
                api_err = SourceApiError(f"{src.name}: simbol {args[0]} tidak ada")
                continue
            self.last_used = src.name
            return out
        if api_err is not None:
            raise api_err
        raise unreach or SourceUnreachable("tidak ada sumber data pasar")

    async def get_ticker(self, symbol: str) -> dict | None:
        try:
            return await self._call("get_ticker", symbol)
        except SourceApiError:
            return None

    async def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int) -> list[Kline]:
        return await self._call("get_klines", symbol, interval, start_ms, end_ms)

    async def get_funding(self, symbol: str, limit: int = 1) -> list[dict]:
        try:
            return await self._call("get_funding", symbol, limit)
        except MarketDataError:
            return []

    async def get_open_interest(self, symbol: str, interval_time: str = "1h", limit: int = 1) -> list[dict]:
        try:
            return await self._call("get_open_interest", symbol, interval_time, limit)
        except MarketDataError:
            return []

    async def aclose(self) -> None:
        for s in self.sources:
            await s.aclose()


def build_market_source(settings) -> MarketDataSource:
    """STARLIGHT_MARKET_SOURCE: auto (bybit -> gate -> binance) | bybit | gate | binance."""
    from .sources import build_bybit_source

    proxy = settings.market_proxy or None
    kind = (getattr(settings, "market_source", "auto") or "auto").lower()
    if kind == "bybit":
        return build_bybit_source(settings)
    if kind == "gate":
        return GateFuturesSource(proxy=proxy)
    if kind in ("binance", "binance_spot"):
        return BinanceSpotSource(proxy=proxy)
    return ChainSource([build_bybit_source(settings), GateFuturesSource(proxy=proxy), BinanceSpotSource(proxy=proxy)])


__all__ = ["GateFuturesSource", "BinanceSpotSource", "ChainSource", "build_market_source", "split_symbol",
           "ms_to_iso"]
