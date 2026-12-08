from dataclasses import replace
from datetime import datetime, timezone

from starlight_agent.config import get_settings
from starlight_agent.db import execute, query_one, utcnow
from starlight_agent.modules.signals import engine
from starlight_agent.modules.signals.ai_extract import AISignalExtraction, ai_extract

TEXT = "Bitcoin longs from ninety-two five, stop at 92000, first target 93000 (BTCUSDT) SL"


class FakeAI:
    def __init__(self, out, available=True):
        self.out = out
        self.available = available
        self.calls = []

    async def parse(self, *, system, user_text, output_model, purpose, effort="low", max_tokens=4000):
        self.calls.append({"system": system, "user_text": user_text, "model": output_model, "purpose": purpose})
        return self.out


GOOD = AISignalExtraction(is_signal=True, pair="BTC/USDT", direction="long", entry_low=92500, entry_high=92500,
                          stop_loss=92000, take_profits=[93000], leverage=None)


async def test_ai_extract_valid_result_capped_confidence():
    fake = FakeAI(GOOD)
    s = await ai_extract(TEXT, client=fake)
    assert s is not None and s.parser == "ai" and s.pair == "BTCUSDT"
    assert s.confidence <= 0.75
    assert fake.calls[0]["user_text"] == TEXT and fake.calls[0]["model"] is AISignalExtraction


async def test_ai_result_must_pass_validator():
    bad = GOOD.model_copy(update={"stop_loss": 94000})        # SL above entry for a long
    assert await ai_extract(TEXT, client=FakeAI(bad)) is None
    assert await ai_extract(TEXT, client=FakeAI(GOOD.model_copy(update={"is_signal": False}))) is None
    assert await ai_extract(TEXT, client=FakeAI(None)) is None          # refusal / quota / disabled


async def test_ai_not_called_when_unavailable_or_disabled():
    fake = FakeAI(GOOD, available=False)
    assert await ai_extract(TEXT, client=fake) is None and fake.calls == []
    settings = replace(get_settings(), ai_signal_parsing=False)
    fake2 = FakeAI(GOOD)
    assert await ai_extract(TEXT, client=fake2, settings=settings) is None and fake2.calls == []


async def test_engine_uses_ai_only_when_regex_fails():
    execute("INSERT INTO monitored_groups(chat_id, title, added_at) VALUES (-1, 'G', ?)", (utcnow(),))
    now = datetime(2026, 12, 8, 4, tzinfo=timezone.utc)
    for mid, text in [(1, TEXT), (2, "BTCUSDT LONG\nEntry: 92500\nSL: 92000\nTP: 93000"), (3, "TP1 hit ✅"),
                      (4, "gm semua")]:
        execute("INSERT INTO telegram_messages(chat_id, message_id, date, text, created_at) VALUES (-1,?,?,?,?)",
                (mid, "2026-12-08T03:00:00+00:00", text, utcnow()))
    fake = FakeAI(GOOD)
    await engine.process_pending(ai=fake, now=now)
    assert len(fake.calls) == 1                                 # only the unparseable signal-like text
    r1 = query_one("SELECT * FROM trading_signals WHERE message_id=1")
    assert r1["parser"] == "ai" and r1["confidence"] <= 0.75
    r2 = query_one("SELECT * FROM trading_signals WHERE message_id=2")
    assert r2["parser"] == "regex" and r2["status"] == "duplicate"   # same call as the AI-parsed one
