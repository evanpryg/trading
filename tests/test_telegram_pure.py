"""Pure telegram-module logic: spam heuristics, asset matching, categorisation, text helpers."""
from datetime import datetime, timedelta, timezone

import pytest

from starlight_agent.modules.telegram.chats import ChatInfo, categorise, dialog_to_chatinfo, entity_type
from starlight_agent.modules.telegram.search import normalise_asset, text_mentions_asset
from starlight_agent.modules.telegram.spam import find_phrases, has_spam_link, score_chat
from starlight_agent.modules.telegram.util import chunk_text, flood_seconds, to_telethon_md

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


# ---------------------------------------------------------------- spam

def test_spam_unknown_private_with_promo_is_candidate():
    c = ChatInfo(chat_id=5001, type="user", title="Mbak Rina", unread_count=3,
                 last_message_preview="Investasi modal kecil profit harian 10%! join t.me/joinchat/abc",
                 last_message_at=iso(1))
    v = score_chat(c)
    assert v.score >= 0.6
    assert any("bukan kontak" in r for r in v.reasons)
    assert any("investasi" in r for r in v.reasons)
    assert any("tautan" in r for r in v.reasons)


def test_spam_contact_conversation_is_not_candidate():
    c = ChatInfo(chat_id=5002, type="user", title="Ibu", is_contact=True, last_message_out=True,
                 last_message_preview="nanti malam makan di rumah ya", last_message_at=iso(0.1))
    v = score_chat(c)
    assert v.score < 0.3 and v.reasons == []


def test_spam_contact_halves_score_and_scam_flag_counts():
    base = dict(chat_id=5003, type="user", title="X", last_message_preview="slot gacor maxwin hari ini")
    stranger = score_chat(ChatInfo(**base))
    contact = score_chat(ChatInfo(**base, is_contact=True))
    assert contact.score < stranger.score
    scam = score_chat(ChatInfo(chat_id=5004, type="channel", title="Official Airdrop", is_scam=True))
    assert scam.score >= 0.7 and any("SCAM" in r for r in scam.reasons)


def test_spam_bot_never_used_and_promo_channel():
    bot = score_chat(ChatInfo(chat_id=6001, type="bot", title="FreeUSDT Bot", unread_count=12,
                              last_message_preview="Claim your giveaway now!"))
    assert bot.score >= 0.6
    assert any("bot" in r for r in bot.reasons)
    ch = score_chat(ChatInfo(chat_id=-1006002, type="channel", title="Slot Gacor Maxwin",
                             last_message_preview="Bonus new member 100%"))
    assert ch.score >= 0.6 and any("grup/channel berisi promosi" in r for r in ch.reasons)
    normal = score_chat(ChatInfo(chat_id=-1006003, type="supergroup", title="Komunitas Python Indonesia",
                                 unread_count=50, last_message_preview="ada yang tahu cara pakai asyncio?"))
    assert normal.score == 0


def test_spam_excludes_service_monitored_and_verified():
    assert score_chat(ChatInfo(chat_id=777000, type="user", title="Telegram",
                               last_message_preview="Login code: 12345. claim")).score == 0
    assert score_chat(ChatInfo(chat_id=-1007, type="channel", title="Crypto Signals VIP promo",
                               is_monitored=True)).score == 0
    assert score_chat(ChatInfo(chat_id=9, type="bot", title="BotFather", is_verified=True)).score == 0


def test_spam_phrase_word_boundaries():
    assert find_phrases("SLOT gacor") == ["slot", "gacor"]
    assert find_phrases("reslotting the server") == []
    assert has_spam_link("gabung di bit.ly/xyz") and has_spam_link("https://t.me/+AbCdEf")
    assert not has_spam_link("https://t.me/durov")


def test_spam_score_dict_input_and_bounds():
    v = score_chat({"chat_id": 1, "type": "user", "is_scam": True, "is_fake": True,
                    "last_message_preview": "investasi slot gacor pinjol airdrop bit.ly/x", "unread_count": 99})
    assert 0 <= v.score <= 1 and v.score == 1.0


# ---------------------------------------------------------------- categorisation

def test_categorise():
    assert categorise(ChatInfo(chat_id=1, type="user", is_contact=True, last_message_out=True,
                               last_message_at=iso(1)), now=NOW)[0] == "personal"
    assert categorise(ChatInfo(chat_id=2, type="supergroup", title="Grup Kantor", last_message_at=iso(2)),
                      now=NOW)[0] == "group"
    assert categorise(ChatInfo(chat_id=3, type="channel", title="Berita", last_message_at=iso(2)),
                      now=NOW)[0] == "channel"
    assert categorise(ChatInfo(chat_id=4, type="bot", title="Helper", last_message_out=True,
                               last_message_at=iso(2)), now=NOW)[0] == "bot"
    assert categorise(ChatInfo(chat_id=5, type="group", title="Reuni", last_message_at=iso(100)),
                      now=NOW, inactive_days=60)[0] == "inactive"
    spam = ChatInfo(chat_id=6, type="user", title="?", last_message_preview="slot gacor maxwin", unread_count=3,
                    last_message_at=iso(1))
    cat, score, reasons = categorise(spam, now=NOW, spam_threshold=0.6)
    assert cat == "spam_candidate" and score >= 0.6 and reasons
    assert categorise(spam, now=NOW, spam_threshold=0.6, spam_ignored=True)[0] == "personal"
    assert categorise(spam, now=NOW, spam_threshold=0.99)[0] == "personal"
    spam.is_monitored = True
    assert categorise(spam, now=NOW)[0] == "personal"


class User:
    def __init__(self, id, first_name="", last_name=None, username=None, bot=False, contact=False, **kw):
        self.id, self.first_name, self.last_name, self.username = id, first_name, last_name, username
        self.bot, self.contact = bot, contact
        self.scam = kw.get("scam", False)
        self.fake = kw.get("fake", False)
        self.verified = kw.get("verified", False)
        self.deleted = kw.get("deleted", False)
        self.is_self = kw.get("is_self", False)


class Channel:
    def __init__(self, id, title, megagroup=False, username=None):
        self.id, self.title, self.megagroup, self.username = id, title, megagroup, username


class Chat:
    def __init__(self, id, title):
        self.id, self.title = id, title


class Msg:
    def __init__(self, text, date, out=False):
        self.message, self.date, self.out = text, date, out


class Dialog:
    def __init__(self, id, entity, name, message=None, unread=0):
        self.id, self.entity, self.name, self.message, self.unread_count = id, entity, name, message, unread


def test_dialog_mapping():
    assert entity_type(User(1)) == "user" and entity_type(User(2, bot=True)) == "bot"
    assert entity_type(Channel(3, "x", megagroup=True)) == "supergroup"
    assert entity_type(Channel(4, "x")) == "channel" and entity_type(Chat(5, "x")) == "group"
    assert entity_type(object()) is None
    d = Dialog(-1001234, Channel(1234, "Crypto Signals", megagroup=True), "Crypto Signals",
               Msg("LONG BTC", NOW, out=True), unread=7)
    c = dialog_to_chatinfo(d)
    assert c.chat_id == -1001234 and c.type == "supergroup" and c.unread_count == 7
    assert c.last_message_out and c.last_message_at.startswith("2026-12-08T12:00")
    u = dialog_to_chatinfo(Dialog(42, User(42, "Budi", contact=True, scam=True), "Budi"))
    assert u.type == "user" and u.is_contact and u.is_scam and u.last_message_at is None


# ---------------------------------------------------------------- asset matching

@pytest.mark.parametrize("text", [
    "LONG BTC now", "btc mau naik", "#BTC entry 90000", "$BTC pump", "BTCUSDT long 5x", "BTC/USDT short",
    "btc-usdt", "Signal: BTCUSDT.P", "(BTC)", "beli BTC, ETH",
])
def test_asset_btc_matches(text):
    assert text_mentions_asset(text, "BTC")


@pytest.mark.parametrize("text", ["WBTC farming", "BTCDOM naik", "ETHUSDT long", "bitcoin", "", None])
def test_asset_btc_non_matches(text):
    assert not text_mentions_asset(text, "BTC")


def test_asset_inputs_normalised():
    assert normalise_asset("#btc") == "BTC"
    assert normalise_asset("$sol") == "SOL"
    assert normalise_asset("BTCUSDT") == "BTC"
    assert normalise_asset("eth/usdt") == "ETH"
    assert normalise_asset("1000PEPEUSDT.P") == "1000PEPE"
    assert normalise_asset("ETH") == "ETH"
    for a in ("BTCUSDT", "btc/usdt", "#BTC", "$btc"):
        assert text_mentions_asset("entry BTC 91000", a)


def test_asset_ambiguous_ticker_needs_caps_or_marker():
    assert not text_mentions_asset("I have one question", "ONE")
    assert text_mentions_asset("LONG ONE target 0.02", "ONE")
    assert text_mentions_asset("$one to the moon", "ONE")
    assert text_mentions_asset("oneusdt long", "ONE")
    assert not text_mentions_asset("click the link below", "LINK")
    assert text_mentions_asset("LINK breakout", "LINK")


# ---------------------------------------------------------------- util

def test_util_helpers():
    assert to_telethon_md("Balas *YA 123456* untuk") == "Balas **YA 123456** untuk"
    assert to_telethon_md("**sudah**") == "**sudah**"
    assert to_telethon_md("2*3*4") == "2*3*4"
    parts = chunk_text("a\n" * 3000, size=1000)
    assert all(len(p) <= 1000 for p in parts) and "".join(parts) == "a\n" * 3000

    class FloodWaitError(Exception):
        seconds = 7
    assert flood_seconds(FloodWaitError()) == 7
    assert flood_seconds(ValueError()) is None
