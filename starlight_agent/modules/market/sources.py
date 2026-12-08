"""Market data sources (READ-ONLY).

Contract #5:
  * ``MarketDataSource``  - async get_ticker / get_klines / get_funding / get_open_interest
  * ``BybitPublicSource`` - Bybit V5 *public market* endpoints only:
        /v5/market/tickers, /v5/market/kline, /v5/market/funding/history, /v5/market/open-interest
    No API key, no signing, no order/position/account endpoints - this module cannot trade.
  * ``DbKlineSource``     - reads market_klines / market_snapshots written by the market worker
                            (used by backtests and when the exchange is unreachable).

Network failures (DNS block, TLS name mismatch, timeouts, proxy errors, HTTP 403/5xx) are raised
as ``SourceUnreachable`` so the worker can back off instead of crash-looping. A non-zero Bybit
``retCode`` is ``SourceApiError`` (e.g. unknown symbol).
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict, dataclass
from typing import Any

import httpx

from ...db import query, query_one
from .util import iso_to_ms, ms_to_iso

log = logging.getLogger("market.sources")

INTERVAL_MS: dict[str, int] = {
    "1": 60_000, "3": 180_000, "5": 300_000, "15": 900_000, "30": 1_800_000,
    "60": 3_600_000, "120": 7_200_000, "240": 14_400_000, "D": 86_400_000,
}
ALLOWED_PATHS = frozenset({"/v5/market/tickers", "/v5/market/kline", "/v5/market/funding/history",
                           "/v5/market/open-interest"})


class MarketDataError(Exception):
    pass


class SourceUnreachable(MarketDataError):
    """DNS/TLS/connect/timeout/proxy failure or the endpoint is blocked."""


class SourceApiError(MarketDataError):
    """The API answered but refused the request (retCode != 0, 4xx)."""

    def __init__(self, message: str, ret_code: int | None = None):
        super().__init__(message)
        self.ret_code = ret_code


@dataclass(frozen=True)
class Kline:
    open_time_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    turnover: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _f(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class MarketDataSource:
    """Abstract async source. Klines are always returned oldest-first."""

    name = "abstract"

    async def get_ticker(self, symbol: str) -> dict | None:
        raise NotImplementedError

    async def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int) -> list[Kline]:
        raise NotImplementedError

    async def get_funding(self, symbol: str, limit: int = 1) -> list[dict]:
        return []

    async def get_open_interest(self, symbol: str, interval_time: str = "1h", limit: int = 1) -> list[dict]:
        return []

    async def aclose(self) -> None:
        return None


# ------------------------------------------------------------------ Bybit (public market data only)

class BybitPublicSource(MarketDataSource):
    name = "bybit"

    def __init__(self, base_url: str = "https://api.bybit.com", proxy: str | None = None, *,
                 category: str = "linear", timeout: float = 10.0, min_interval: float = 0.2,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.category = category
        self._min_interval = min_interval          # 0.2s -> at most 5 requests/second
        self._last_req = 0.0
        self._lock = asyncio.Lock()
        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": httpx.Timeout(timeout),
            "headers": {"User-Agent": "starlight-agent/0.1 (read-only market data)"},
        }
        if proxy:
            kwargs["proxy"] = proxy                 # proxy applies to this client only
        if transport is not None:
            kwargs["transport"] = transport
        self._client = httpx.AsyncClient(**kwargs)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _throttle(self) -> None:
        async with self._lock:
            wait = self._min_interval - (time.monotonic() - self._last_req)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_req = time.monotonic()

    async def _get(self, path: str, params: dict[str, Any]) -> dict:
        if path not in ALLOWED_PATHS:  # hard guard: only public market endpoints
            raise ValueError(f"endpoint not allowed: {path}")
        await self._throttle()
        try:
            resp = await self._client.get(path, params={k: v for k, v in params.items() if v is not None})
        except httpx.TransportError as e:  # ConnectError (DNS/TLS), timeouts, proxy errors, ...
            raise SourceUnreachable(f"{type(e).__name__}: {e}"[:300]) from e
        if resp.status_code in (403, 451) or resp.status_code >= 500:
            raise SourceUnreachable(f"HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise SourceApiError(f"HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as e:
            raise SourceUnreachable("non-JSON response (blocked or captive portal?)") from e
        if not isinstance(body, dict):
            raise SourceApiError("unexpected response shape")
        code = body.get("retCode")
        if code != 0:
            raise SourceApiError(f"retCode {code}: {body.get('retMsg')}", ret_code=code if isinstance(code, int) else None)
        result = body.get("result") or {}
        return result if isinstance(result, dict) else {}

    async def get_ticker(self, symbol: str) -> dict | None:
        res = await self._get("/v5/market/tickers", {"category": self.category, "symbol": symbol})
        items = res.get("list") or []
        if not items:
            return None
        return self.parse_ticker(items[0])

    @staticmethod
    def parse_ticker(t: dict) -> dict:
        pct = _f(t.get("price24hPcnt"))
        nft = t.get("nextFundingTime")
        nft_ms = int(nft) if isinstance(nft, (str, int)) and str(nft).isdigit() and int(nft) > 0 else None
        return {
            "symbol": t.get("symbol"),
            "last_price": _f(t.get("lastPrice")),
            "mark_price": _f(t.get("markPrice")),
            "index_price": _f(t.get("indexPrice")),
            "price_change_24h_pct": pct * 100 if pct is not None else None,   # Bybit gives a fraction
            "high_24h": _f(t.get("highPrice24h")),
            "low_24h": _f(t.get("lowPrice24h")),
            "volume_24h": _f(t.get("volume24h")),
            "turnover_24h": _f(t.get("turnover24h")),
            "open_interest": _f(t.get("openInterest")),
            "funding_rate": _f(t.get("fundingRate")),
            "next_funding_at": ms_to_iso(nft_ms),
        }

    @staticmethod
    def parse_klines(rows: list) -> list[Kline]:
        out = []
        for r in rows or []:
            try:
                out.append(Kline(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                                 _f(r[5]) if len(r) > 5 else None, _f(r[6]) if len(r) > 6 else None))
            except (TypeError, ValueError, IndexError):
                continue
        out.sort(key=lambda k: k.open_time_ms)       # Bybit returns newest-first
        return out

    async def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int,
                         max_pages: int = 50) -> list[Kline]:
        """All candles with start <= open_time <= end, oldest-first. Pages forward in 1000-bar windows."""
        step = INTERVAL_MS.get(interval)
        if step is None:
            raise ValueError(f"unsupported interval {interval}")
        found: dict[int, Kline] = {}
        cursor = start_ms
        pages = 0
        while cursor <= end_ms and pages < max_pages:
            window_end = min(end_ms, cursor + 999 * step)
            res = await self._get("/v5/market/kline", {"category": self.category, "symbol": symbol,
                                                       "interval": interval, "start": cursor,
                                                       "end": window_end, "limit": 1000})
            for k in self.parse_klines(res.get("list") or []):
                if start_ms <= k.open_time_ms <= end_ms:
                    found[k.open_time_ms] = k
            pages += 1
            cursor = window_end + step
        return [found[t] for t in sorted(found)]

    async def get_funding(self, symbol: str, limit: int = 1) -> list[dict]:
        res = await self._get("/v5/market/funding/history",
                              {"category": self.category, "symbol": symbol, "limit": limit})
        out = [{"funding_rate": _f(r.get("fundingRate")), "ts_ms": int(r.get("fundingRateTimestamp") or 0)}
               for r in res.get("list") or []]
        return sorted(out, key=lambda x: x["ts_ms"], reverse=True)

    async def get_open_interest(self, symbol: str, interval_time: str = "1h", limit: int = 1) -> list[dict]:
        res = await self._get("/v5/market/open-interest", {"category": self.category, "symbol": symbol,
                                                           "intervalTime": interval_time, "limit": limit})
        out = [{"open_interest": _f(r.get("openInterest")), "ts_ms": int(r.get("timestamp") or 0)}
               for r in res.get("list") or []]
        return sorted(out, key=lambda x: x["ts_ms"], reverse=True)


# ------------------------------------------------------------------ local DB

class DbKlineSource(MarketDataSource):
    """Reads what the market worker stored. Never touches the network."""

    name = "db"

    def __init__(self, source: str = "bybit"):
        self.source = source

    async def get_ticker(self, symbol: str) -> dict | None:
        r = query_one("SELECT * FROM market_snapshots WHERE symbol=? ORDER BY ts DESC LIMIT 1", (symbol,))
        return dict(r) if r else None

    def klines_sync(self, symbol: str, interval: str, start_ms: int, end_ms: int) -> list[Kline]:
        rows = query("SELECT open_time_ms, open, high, low, close, volume, turnover FROM market_klines "
                     "WHERE source=? AND symbol=? AND interval=? AND open_time_ms BETWEEN ? AND ? "
                     "ORDER BY open_time_ms", (self.source, symbol, interval, start_ms, end_ms))
        return [Kline(r[0], r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows]

    async def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int) -> list[Kline]:
        return self.klines_sync(symbol, interval, start_ms, end_ms)

    async def get_funding(self, symbol: str, limit: int = 1) -> list[dict]:
        rows = query("SELECT funding_rate, ts FROM market_snapshots WHERE symbol=? AND funding_rate IS NOT NULL "
                     "ORDER BY ts DESC LIMIT ?", (symbol, limit))
        return [{"funding_rate": r["funding_rate"], "ts_ms": iso_to_ms(r["ts"])} for r in rows]

    async def get_open_interest(self, symbol: str, interval_time: str = "1h", limit: int = 1) -> list[dict]:
        rows = query("SELECT open_interest, ts FROM market_snapshots WHERE symbol=? AND open_interest IS NOT NULL "
                     "ORDER BY ts DESC LIMIT ?", (symbol, limit))
        return [{"open_interest": r["open_interest"], "ts_ms": iso_to_ms(r["ts"])} for r in rows]


class MemoryKlineSource(MarketDataSource):
    """In-memory source (tests, ad-hoc backtests over a given candle list)."""

    name = "memory"

    def __init__(self, klines: dict[tuple[str, str], list[Kline]] | None = None,
                 tickers: dict[str, dict] | None = None):
        self.klines = klines or {}
        self.tickers = tickers or {}

    async def get_ticker(self, symbol: str) -> dict | None:
        return self.tickers.get(symbol)

    async def get_klines(self, symbol: str, interval: str, start_ms: int, end_ms: int) -> list[Kline]:
        return sorted((k for k in self.klines.get((symbol, interval), [])
                       if start_ms <= k.open_time_ms <= end_ms), key=lambda k: k.open_time_ms)


def build_bybit_source(settings) -> BybitPublicSource:
    return BybitPublicSource(settings.market_base_url, settings.market_proxy or None)
