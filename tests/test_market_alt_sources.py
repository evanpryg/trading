"""Alternative public market-data sources (Gate futures, Binance spot) and the fallback chain."""
import json

import httpx
import pytest

from starlight_agent.modules.market.alt_sources import (BinanceSpotSource, ChainSource, GateFuturesSource,
                                                        build_market_source, split_symbol)
from starlight_agent.modules.market.sources import MemoryKlineSource, SourceApiError, SourceUnreachable, Kline


def transport(handler):
    return httpx.MockTransport(handler)


def test_split_symbol():
    assert split_symbol("BTCUSDT") == ("BTC", 1.0)
    assert split_symbol("1000PEPEUSDT") == ("PEPE", 1000.0)
    with pytest.raises(SourceApiError):
        split_symbol("BTCUSD")


async def test_gate_ticker_and_klines_scaled():
    def h(req: httpx.Request):
        assert req.url.path.startswith("/api/v4/futures/usdt/")
        if req.url.path.endswith("/tickers"):
            assert req.url.params["contract"] == "PEPE_USDT"
            return httpx.Response(200, json=[{"last": "0.000004", "change_percentage": "2.5", "funding_rate": "0.0001",
                                              "high_24h": "0.000005", "low_24h": "0.000003"}])
        if req.url.path.endswith("/candlesticks"):
            return httpx.Response(200, json=[{"t": 120, "o": "0.000002", "h": "0.000003", "l": "0.000001",
                                              "c": "0.000002", "v": 5, "sum": "1"},
                                             {"t": 60, "o": "0.000001", "h": "0.000002", "l": "0.000001",
                                              "c": "0.000002", "v": 3, "sum": "1"}])
        return httpx.Response(404)

    g = GateFuturesSource(transport=transport(h), min_interval=0)
    t = await g.get_ticker("1000PEPEUSDT")
    assert t["last_price"] == pytest.approx(0.004) and t["price_change_24h_pct"] == 2.5
    kl = await g.get_klines("1000PEPEUSDT", "1", 60_000, 120_000)
    assert [k.open_time_ms for k in kl] == [60_000, 120_000] and kl[0].open == pytest.approx(0.001)
    with pytest.raises(SourceApiError):
        await g.get_klines("BTCUSDT", "3", 0, 1)            # interval not offered by Gate
    await g.aclose()


async def test_gate_unknown_contract_is_api_error_and_block_is_unreachable():
    g = GateFuturesSource(transport=transport(lambda r: httpx.Response(400, json={"label": "CONTRACT_NOT_FOUND"})),
                          min_interval=0)
    with pytest.raises(SourceApiError):
        await g.get_ticker("NOPEUSDT")

    def boom(req):
        raise httpx.ConnectError("certificate verify failed: Hostname mismatch")

    g2 = GateFuturesSource(transport=transport(boom), min_interval=0)
    with pytest.raises(SourceUnreachable):
        await g2.get_ticker("BTCUSDT")
    blocked = GateFuturesSource(transport=transport(lambda r: httpx.Response(200, text="<html>Internet Positif</html>")),
                                min_interval=0)
    with pytest.raises(SourceUnreachable):
        await blocked.get_ticker("BTCUSDT")


async def test_binance_spot_klines():
    def h(req):
        assert req.url.path == "/api/v3/klines" and req.url.params["symbol"] == "ETHUSDT"
        return httpx.Response(200, json=[[60_000, "10", "12", "9", "11", "100", 119_999, "1100"]])

    b = BinanceSpotSource(transport=transport(h), min_interval=0)
    kl = await b.get_klines("ETHUSDT", "1", 60_000, 60_000)
    assert kl == [Kline(60_000, 10.0, 12.0, 9.0, 11.0, 100.0, 1100.0)]


async def test_guard_rejects_non_market_paths():
    g = GateFuturesSource(transport=transport(lambda r: httpx.Response(200, json=[])), min_interval=0)
    with pytest.raises(ValueError):
        await g._get("/api/v4/futures/usdt/orders", {})


class Down(MemoryKlineSource):
    name = "bybit"

    async def get_klines(self, *a):
        raise SourceUnreachable("blocked")

    async def get_ticker(self, s):
        raise SourceUnreachable("blocked")


class Unknown(MemoryKlineSource):
    name = "gate"

    async def get_klines(self, *a):
        raise SourceApiError("CONTRACT_NOT_FOUND")

    async def get_ticker(self, s):
        raise SourceApiError("CONTRACT_NOT_FOUND")


async def test_chain_falls_back_and_cools_down():
    good = MemoryKlineSource({("BTCUSDT", "1"): [Kline(60_000, 1, 2, 0.5, 1.5)]}, {"BTCUSDT": {"symbol": "BTCUSDT"}})
    good.name = "binance_spot"
    down = Down()
    calls = []
    orig = down.get_klines

    async def counted(*a):
        calls.append(1)
        return await orig(*a)
    down.get_klines = counted
    chain = ChainSource([down, Unknown(), good])
    kl = await chain.get_klines("BTCUSDT", "1", 0, 120_000)
    assert len(kl) == 1 and chain.last_used == "binance_spot" and chain.name == "binance_spot"
    await chain.get_klines("BTCUSDT", "1", 0, 120_000)
    assert len(calls) == 1                              # bybit skipped while cooling down
    assert chain.status()["bybit"] == "cooldown"
    assert await chain.get_ticker("BTCUSDT") == {"symbol": "BTCUSDT"}


async def test_chain_errors():
    with pytest.raises(SourceUnreachable):
        await ChainSource([Down()]).get_klines("BTCUSDT", "1", 0, 1)
    with pytest.raises(SourceApiError):                 # reachable source rejected the symbol
        await ChainSource([Down(), Unknown()]).get_klines("XUSDT", "1", 0, 1)
    assert await ChainSource([Down(), Unknown()]).get_ticker("XUSDT") is None


def test_build_market_source_kinds():
    from dataclasses import replace
    from starlight_agent.config import get_settings

    s = get_settings()
    assert isinstance(build_market_source(replace(s, market_source="auto")), ChainSource)
    assert [x.name for x in build_market_source(replace(s, market_source="auto")).sources] == \
        ["bybit", "gate", "binance_spot"]
    assert isinstance(build_market_source(replace(s, market_source="gate")), GateFuturesSource)
    assert isinstance(build_market_source(replace(s, market_source="binance")), BinanceSpotSource)


async def test_backtest_fallback_keeps_secondary_after_symbol_error():
    from starlight_agent.modules.paper.backtest import FallbackSource

    empty = MemoryKlineSource()
    good = MemoryKlineSource({("BTCUSDT", "1"): [Kline(60_000, 1, 2, 0.5, 1.5)]})
    fb = FallbackSource(empty, ChainSource([Unknown(), good]))
    # NOPE is unknown to Unknown() and absent from good -> good returns [] (no error): fine
    fb2 = FallbackSource(empty, ChainSource([Unknown()]))
    assert await fb2.get_klines("NOPEUSDT", "1", 0, 120_000) == []
    assert fb2.secondary is not None and "NOPEUSDT/1" in fb2.symbol_errors   # source kept
    assert len(await fb.get_klines("BTCUSDT", "1", 0, 120_000)) == 1
    down = FallbackSource(empty, ChainSource([Down()]))
    assert await down.get_klines("BTCUSDT", "1", 0, 120_000) == []
    assert down.secondary is None                                            # unreachable -> disabled
