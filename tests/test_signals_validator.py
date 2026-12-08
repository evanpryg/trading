import pytest

from starlight_agent.modules.signals.models import ParsedSignal
from starlight_agent.modules.signals.validator import validate


def sig(**kw):
    base = dict(pair="BTCUSDT", direction="long", entry_low=92400, entry_high=92600, stop_loss=91900,
                take_profits=[93000, 93500], leverage=10)
    base.update(kw)
    return ParsedSignal(**base)


def codes(errors):
    return {e.split(":", 1)[0] for e in errors}


def test_valid_long_and_short():
    assert validate(sig()) == []
    assert validate(sig(direction="short", entry_low=92400, entry_high=92600, stop_loss=93100,
                        take_profits=[92000, 91500])) == []


@pytest.mark.parametrize("kw,code", [
    ({"stop_loss": 92500}, "sl_side"),                                   # SL inside entry zone (long)
    ({"take_profits": [92500, 93000]}, "tp_side"),                       # TP not above entry
    ({"take_profits": [93500, 93000]}, "tp_order"),                      # TPs not ascending
    ({"direction": "short"}, "sl_side"),                                 # long levels labelled short
    ({"entry_low": 92700, "entry_high": 92600}, "entry"),                # low > high
    ({"entry_low": None, "entry_high": None}, "entry"),                  # no entry
    ({"entry_low": 92500, "entry_high": 92500, "stop_loss": 92480}, "sl_distance"),  # 0.02 % away
    ({"stop_loss": 40000}, "sl_distance"),                               # > 50 % away
    ({"leverage": 200}, "leverage"),
    ({"leverage": 0.5}, "leverage"),
    ({"take_profits": []}, "tp"),
    ({"take_profits": [93000 + i * 100 for i in range(11)]}, "tp"),
    ({"pair": "BTC"}, "pair"),
    ({"pair": "BTCEUR"}, "pair"),
    ({"stop_loss": -5}, "angka"),
    ({"take_profits": [float("nan")]}, "angka"),
    ({"entry_low": 60000, "entry_high": 92600}, "entry"),               # zone wider than 30 %
])
def test_rules(kw, code):
    assert code in codes(validate(sig(**kw)))


def test_short_rules():
    s = sig(direction="short", stop_loss=93100, take_profits=[91500, 92000])
    assert "tp_order" in codes(validate(s))
    s = sig(direction="short", stop_loss=92000, take_profits=[92500, 91500])
    assert {"sl_side", "tp_side"} <= codes(validate(s))


def test_missing_sl_and_leverage_allowed():
    assert validate(sig(stop_loss=None, leverage=None)) == []


def test_price_sanity():
    assert validate(sig(), reference_price=92000) == []
    assert "price" in codes(validate(sig(), reference_price=60000))
    assert "price" in codes(validate(sig(), reference_price=150000))
