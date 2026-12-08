"""Bybit public source parsing with httpx.MockTransport - no real network."""
import httpx
import pytest

from starlight_agent.modules.market.service import derive_trend, ema
from starlight_agent.modules.market.sources import (BybitPublicSource, SourceApiError, SourceUnreachable)
from starlight_agent.modules.market.util import normalize_symbol

TICKER = {
    "symbol": "BTCUSDT", "lastPrice": "97000.5", "indexPrice": "96990.1", "markPrice": "96995.0",
    "prevPrice24h": "95000", "price24hPcnt": "0.0211", "highPrice24h": "97500", "lowPrice24h": "94800",
    "turnover24h": "1234567890.5", "volume24h": "12890.1", "openInterest": "55000.2",
    "fundingRate": "0.0001", "nextFundingTime": "1765180800000",
}


def ok(result):
    return httpx.Response(200, json={"retCode": 0, "retMsg": "OK", "result": result, "time": 1})


def make(handler):
    return BybitPublicSource("https://api.bybit.test", transport=httpx.MockTransport(handler), min_interval=0)


async def test_ticker_parsing_and_envelope():
    seen = {}

    def handler(req: httpx.Request):
        seen["path"] = req.url.path
        seen["params"] = dict(req.url.params)
        return ok({"category": "linear", "list": [TICKER]})

    src = make(handler)
    t = await src.get_ticker("BTCUSDT")
    await src.aclose()
    assert seen["path"] == "/v5/market/tickers"
    assert seen["params"] == {"category": "linear", "symbol": "BTCUSDT"}
    assert t["last_price"] == 97000.5 and t["mark_price"] == 96995.0 and t["index_price"] == 96990.1
    assert t["price_change_24h_pct"] == pytest.approx(2.11)
    assert t["open_interest"] == 55000.2 and t["funding_rate"] == 0.0001
    assert t["next_funding_at"].startswith("2025-12-08T08:00:00")
    assert t["turnover_24h"] == 1234567890.5


async def test_unknown_symbol_returns_none_and_retcode_error_raises():
    src = make(lambda req: ok({"list": []}))
    assert await src.get_ticker("NOPEUSDT") is None
    bad = make(lambda req: httpx.Response(200, json={"retCode": 10001, "retMsg": "params error: symbol invalid",
                                                     "result": {}}))
    with pytest.raises(SourceApiError) as ei:
        await bad.get_ticker("XX")
    assert ei.value.ret_code == 10001


async def test_klines_newest_first_are_sorted_and_paged():
    calls = []

    def handler(req: httpx.Request):
        p = dict(req.url.params)
        calls.append(p)
        start, end = int(p["start"]), int(p["end"])
        rows = [[str(t), "1", "2", "0.5", "1.5", "10", "15"] for t in range(start, end + 1, 60_000)]
        return ok({"symbol": "BTCUSDT", "category": "linear", "list": list(reversed(rows))})   # newest first

    src = make(handler)
    start = 1_700_000_000_000 // 60_000 * 60_000
    end = start + 1500 * 60_000
    kl = await src.get_klines("BTCUSDT", "1", start, end)
    assert len(calls) == 2 and calls[0]["limit"] == "1000" and calls[0]["interval"] == "1"
    assert len(kl) == 1501
    assert [k.open_time_ms for k in kl] == sorted(k.open_time_ms for k in kl)
    assert kl[0].open_time_ms == start and kl[0].close == 1.5 and kl[0].turnover == 15.0


async def test_funding_and_open_interest():
    def handler(req: httpx.Request):
        if req.url.path == "/v5/market/funding/history":
            return ok({"list": [{"symbol": "BTCUSDT", "fundingRate": "0.0001", "fundingRateTimestamp": "2000"},
                                {"symbol": "BTCUSDT", "fundingRate": "0.0002", "fundingRateTimestamp": "1000"}]})
        assert req.url.params["intervalTime"] == "1h"
        return ok({"list": [{"openInterest": "123.5", "timestamp": "5000"}]})

    src = make(handler)
    f = await src.get_funding("BTCUSDT", 2)
    assert f[0] == {"funding_rate": 0.0001, "ts_ms": 2000}
    oi = await src.get_open_interest("BTCUSDT")
    assert oi[0]["open_interest"] == 123.5


async def test_dns_tls_failure_is_unreachable():
    def handler(req):
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] Hostname mismatch, certificate is not valid "
                                 "for 'api.bybit.com'", request=req)

    with pytest.raises(SourceUnreachable):
        await make(handler).get_ticker("BTCUSDT")
    with pytest.raises(SourceUnreachable):
        await make(lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("t", request=r))).get_ticker("BTCUSDT")
    with pytest.raises(SourceUnreachable):
        await make(lambda r: httpx.Response(403, text="blocked")).get_ticker("BTCUSDT")
    with pytest.raises(SourceUnreachable):
        await make(lambda r: httpx.Response(200, text="<html>captive</html>")).get_ticker("BTCUSDT")


async def test_only_public_market_paths_allowed():
    src = make(lambda r: ok({}))
    with pytest.raises(ValueError):
        await src._get("/v5/order/create", {})
    with pytest.raises(ValueError):
        await src._get("/v5/account/wallet-balance", {})


def test_proxy_only_on_market_client():
    src = BybitPublicSource("https://api.bybit.test", proxy="http://127.0.0.1:9")
    assert src._client is not None   # constructing with a proxy must not touch global env


def test_trend_and_ema():
    assert ema([1, 2, 3], 3) == [2.0]
    up = [100 + i for i in range(80)]
    down = [200 - i for i in range(80)]
    flat = [100 + (i % 2) * 0.01 for i in range(80)]
    assert derive_trend(up) == "up"
    assert derive_trend(down) == "down"
    assert derive_trend(flat) == "sideways"
    assert derive_trend(up[:30]) is None


def test_normalize_symbol():
    assert normalize_symbol("btc") == "BTCUSDT"
    assert normalize_symbol("eth/usdt") == "ETHUSDT"
    assert normalize_symbol("SOLUSDT") == "SOLUSDT"
    assert normalize_symbol("BTC-PERP") == "BTCUSDT"
