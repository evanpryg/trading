"""Reference (market) price at signal time from stored candles, without look-ahead."""
from datetime import datetime, timezone

from starlight_agent.db import execute
from starlight_agent.modules.signals.validator import kline_price, reference_price

AT = datetime(2026, 12, 1, 10, 30, 20, tzinfo=timezone.utc)
MS = int(AT.timestamp() * 1000)


def kl(symbol, interval, open_ms, o, c):
    execute("INSERT INTO market_klines(source, symbol, interval, open_time_ms, open, high, low, close) "
            "VALUES ('bybit',?,?,?,?,?,?,?)", (symbol, interval, open_ms, o, max(o, c), min(o, c), c))


def test_one_minute_candle_closed_before_signal():
    minute = MS // 60_000 * 60_000                     # candle containing AT: still forming, must be ignored
    kl("BTCUSDT", "1", minute - 60_000, 100, 101)
    kl("BTCUSDT", "1", minute, 101, 999)
    assert kline_price("BTCUSDT", AT) == 101
    assert reference_price("BTCUSDT", AT) == 101


def test_hour_candle_open_fallback_and_missing():
    hour = MS // 3_600_000 * 3_600_000
    kl("ETHUSDT", "60", hour, 2000, 2100)
    assert kline_price("ETHUSDT", AT) == 2000          # open, not the (future) close
    assert kline_price("SOLUSDT", AT) is None
