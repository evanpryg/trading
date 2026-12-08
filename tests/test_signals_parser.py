import pytest

from starlight_agent.modules.signals.parser import (
    detect_kind, is_update, looks_like_signal, normalize_pair, numbers_in, parse_signal,
)

# (text, pair, direction, entry_low, entry_high, sl, tps, leverage)
POSITIVE = [
    ("BTCUSDT LONG\nEntry: 92500\nSL: 92000\nTP1: 93000\nTP2: 93500",
     "BTCUSDT", "long", 92500, 92500, 92000, [93000, 93500], None),
    ("BUY BTC/USDT\nEntry Zone: 92400-92600\nStop Loss: 91900\nTake Profit: 93000 / 93500",
     "BTCUSDT", "long", 92400, 92600, 91900, [93000, 93500], None),
    ("🔴 SHORT #ETH\n📍 Entry: 3,520 - 3,540\n🎯 Targets: 3450, 3400, 3350\n⛔ SL = 3600\nLeverage: Cross 20x",
     "ETHUSDT", "short", 3520, 3540, 3600, [3450, 3400, 3350], 20),
    ("$SOL Long 🚀\nEntry 180.5 - 182\nTP 185 / 190 / 195\nStoploss 176\nLev: 5x",
     "SOLUSDT", "long", 180.5, 182, 176, [185, 190, 195], 5),
    ("1000PEPEUSDT.P SHORT\nEntry: 0.0123\nSL: 0.0130\nTP1 0.0118\nTP2 0.0112",
     "1000PEPEUSDT", "short", 0.0123, 0.0123, 0.013, [0.0118, 0.0112], None),
    ("BTC LONG 92.5k\nSL 91.8k\nTP 93.5k 94k",
     "BTCUSDT", "long", 92500, 92500, 91800, [93500, 94000], None),
    ("Beli BTC/USDT di 92400 - 92600\nTarget: 93000 - 93500\nCL 91900",
     "BTCUSDT", "long", 92400, 92600, 91900, [93000, 93500], None),
    ("Signal #23\nBTC-USDT LONG\nEntry 1: 92500\nEntry 2: 92000\nSL 91500\nTargets:\n1) 93000\n2) 93500\n3) 94000\nRisk 2%",
     "BTCUSDT", "long", 92000, 92500, 91500, [93000, 93500, 94000], None),
    ("📈 BTCUSDT | LONG | Entry 92500 | SL 92000 | TP 93000 | 10x",
     "BTCUSDT", "long", 92500, 92500, 92000, [93000], 10),
    ("𝗕𝗧𝗖𝗨𝗦𝗗𝗧 𝗟𝗢𝗡𝗚\nEntry - 92500\nSL - 92000\nTP - 93000",
     "BTCUSDT", "long", 92500, 92500, 92000, [93000], None),
    ("JUAL ETHUSDT\nHarga masuk: 3500\nStop loss: 3560\nTP: 3450 / 3400\nLeverage 10x",
     "ETHUSDT", "short", 3500, 3500, 3560, [3450, 3400], 10),
    ("#XRP/USDT SELL\nEntry: 0,5200 - 0,5250\nSL: 0,5400\nTP1: 0,5100\nTP2: 0,5000",
     "XRPUSDT", "short", 0.52, 0.525, 0.54, [0.51, 0.5], None),
    ("ETHUSDT Long\n• Entry @ 3500\n• TP1 ➡️ 3550\n• TP2 ➡️ 3600\n• TP3 ➡️ 3700\n• SL ➡️ 3450\nIsolated 15x",
     "ETHUSDT", "long", 3500, 3500, 3450, [3550, 3600, 3700], 15),
    ("long btcusdt entry 92500 sl 92000 tp 93000",
     "BTCUSDT", "long", 92500, 92500, 92000, [93000], None),
    ("BTCUSDT SHORT\nEntry: 92,400 - 92,600\nTarget 1: 92,000\nTarget 2: 91,500\nStop: 93,100",
     "BTCUSDT", "short", 92400, 92600, 93100, [92000, 91500], None),
    ("$DOGE LONG\nBuy zone: 0.15-0.152\nTargets: 0.16, 0.17, 0.18\nInvalidation: 0.145\nLeverage: x5",
     "DOGEUSDT", "long", 0.15, 0.152, 0.145, [0.16, 0.17, 0.18], 5),
    ("RENDER LONG\nEntry: 7.20\nSL: 6.90\nTP: 7.50 / 7.80",
     "RENDERUSDT", "long", 7.2, 7.2, 6.9, [7.5, 7.8], None),
    ("WIF/USDT 🟢 LONG\nEntry: 2.10 - 2.15\nTP: 2.30, 2.45\nSL: 1.98\nLeverage 10x-20x",
     "WIFUSDT", "long", 2.1, 2.15, 1.98, [2.3, 2.45], 10),
    ("SOLUSDT SHORT\nEntry 182\nTP1 178\nTP2 175\nStop-Loss 186",
     "SOLUSDT", "short", 182, 182, 186, [178, 175], None),
    ("BTCUSDT LONG\nEntry: 92400 – 92600\nTP: 93000 | 93500\nSL: 91900\nLeverage: 20X",
     "BTCUSDT", "long", 92400, 92600, 91900, [93000, 93500], 20),
    ("📊 #AVAXUSDT\n🟢 Long\n💰 Entry: 35.2 - 35.6\n🎯 TP 1: 36.5\n🎯 TP 2: 37.8\n🛑 SL: 33.9\n⚙️ Leverage: 10x\nby @admin_x",
     "AVAXUSDT", "long", 35.2, 35.6, 33.9, [36.5, 37.8], 10),
    ("Pair: BTC/USDT\nPosition: Short\nEntry Price: 92800\nTarget: 92000\nStop Loss: 93300",
     "BTCUSDT", "short", 92800, 92800, 93300, [92000], None),
    ("BTCUSDT\nArah: BELI\nArea masuk: 92400-92600\nTP: 93000\nSL: 91900\nTF: 1h",
     "BTCUSDT", "long", 92400, 92600, 91900, [93000], None),
    ("SUIUSDT LONG entry 3.45 sl 3.30 tp1 3.60 tp2 3.75 tp3 3.90 lev 15x",
     "SUIUSDT", "long", 3.45, 3.45, 3.3, [3.6, 3.75, 3.9], 15),
]

NEGATIVE = [
    "BTC naik terus nih",
    "TP1 hit ✅",
    "Market recap: BTC 92500 (+2%), ETH 3500 (-1%). Short-term bullish.",
    "Long BTC sekarang?",
    "Move SL to entry 🔥",
    "TP1: 93000 ✅ +5% profit",
    "",
    "Selamat pagi semua, jangan lupa jaga risk management ya",
    "BTC long term target 100k",
    "All targets hit 🚀🚀",
    "SL hit ❌ sabar ya",
    "BTCUSDT closed in profit +12%",
    "Join VIP: t.me/somegroup, diskon 50%",
    "ETH 3500 sekarang, buy?",
]


@pytest.mark.parametrize("text,pair,direction,lo,hi,sl,tps,lev", POSITIVE)
def test_parse_positive(text, pair, direction, lo, hi, sl, tps, lev):
    s = parse_signal(text)
    assert s is not None, text
    assert s.pair == pair
    assert s.direction == direction
    assert s.entry_low == pytest.approx(lo)
    assert s.entry_high == pytest.approx(hi)
    assert s.stop_loss == pytest.approx(sl)
    assert s.take_profits == pytest.approx(tps)
    assert (s.leverage == pytest.approx(lev)) if lev is not None else s.leverage is None
    assert s.parser == "regex"
    assert s.raw == text
    assert 0.5 <= s.confidence <= 0.9


@pytest.mark.parametrize("text", NEGATIVE)
def test_parse_negative(text):
    assert parse_signal(text) is None


def test_updates_detected_separately():
    for t in ["TP1 hit ✅", "Move SL to entry 🔥", "All targets hit 🚀🚀", "SL hit ❌ sabar ya",
              "BTCUSDT closed in profit +12%", "TP2 tercapai, profit 8%"]:
        assert is_update(t), t
        assert detect_kind(t) == "update"
    assert detect_kind("BTC naik terus nih") == "other"
    assert detect_kind(POSITIVE[0][0]) == "signal"


def test_reposted_signal_with_check_mark_is_still_signal():
    t = "BTCUSDT LONG\nEntry: 92500\nSL: 92000\nTP1: 93000 ✅\nTP2: 93500"
    assert not is_update(t)
    assert parse_signal(t) is not None


def test_confidence_rules():
    full = parse_signal("BTCUSDT LONG\nEntry: 92500\nSL: 92000\nTP1: 93000")
    no_sl = parse_signal("BTCUSDT LONG\nEntry: 92500\nTP1: 93000")
    inferred = parse_signal("ETH/USDT\nEntry: 3500\nSL: 3450\nTP: 3600 3700")
    assert full.confidence == pytest.approx(0.9)
    assert no_sl is not None and no_sl.stop_loss is None and no_sl.confidence < full.confidence
    assert inferred.direction == "long" and inferred.direction_inferred and inferred.confidence < 0.9


def test_market_entry():
    s = parse_signal("SHORT ETHUSDT\nEntry: market\nSL: 3600\nTP: 3400")
    assert s.market_entry and s.entry_low is None and s.stop_loss == 3600


def test_looks_like_signal_gate():
    assert looks_like_signal("BTCUSDT LONG entry around ninety-two k, SL 92000")
    assert not looks_like_signal("BTC naik terus nih")
    assert not looks_like_signal("TP1 hit ✅")


@pytest.mark.parametrize("raw,expected", [
    ("btc", "BTCUSDT"), ("BTC/USDT", "BTCUSDT"), ("#eth", "ETHUSDT"), ("$sol", "SOLUSDT"),
    ("BTC-USDT", "BTCUSDT"), ("BTCUSDT.P", "BTCUSDT"), ("1000PEPEUSDT", "1000PEPEUSDT"), ("ETHUSDC", "ETHUSDC"),
    ("btc/usd", "BTCUSDT"), ("", None), ("12345", None), ("LONG", None),
])
def test_normalize_pair(raw, expected):
    assert normalize_pair(raw) == expected


def test_numbers_in_skips_leverage_percent_timeframes():
    assert numbers_in("92,400 20x 5% 4h 92.5k 0,0045") == pytest.approx([92400, 92500, 0.0045])


# ---------------------------------------------------------------- 'Buy: <price>' entry label (Crypto Bulls style)

CRYPTO_BULLS_SHORT = """⚡ #INJ/USDT

📤 Short

💹 Buy: 6.366

🧿 Target: 6.32144 - 6.27051 - 6.20685 - 6.12409 - 6.03497

🧨 StopLoss: 6.68430

🔘 Leverage: 20x"""


def test_buy_colon_is_entry_label_not_direction():
    s = parse_signal(CRYPTO_BULLS_SHORT)
    assert s.pair == "INJUSDT" and s.direction == "short"
    assert s.entry_low == s.entry_high == 6.366 and not s.market_entry
    assert s.stop_loss == 6.6843 and s.take_profits[0] == 6.32144 and s.leverage == 20
    assert not any("arah ganda" in n for n in s.notes)


def test_sell_colon_entry_and_plain_buy_direction_still_work():
    s = parse_signal("#ETH Short\nSell: 3000\nSL: 3100\nTP: 2800")
    assert s.direction == "short" and s.entry_low == 3000
    s = parse_signal("BUY BTC now\nSL 80000 TP 99000")
    assert s.direction == "long" and s.market_entry
    s = parse_signal("BTCUSDT LONG\nBuy zone 90000-91000\nSL 88000\nTP 95000")
    assert (s.entry_low, s.entry_high) == (90000, 91000)


GOD_OF_FUTURES = """⚡️$KNC/USDT⚡️

SHORT
Leverage: 35X 

Entry: 0.08260 - 0.08020

Target: 

1)0.07979
2)0.07737
3)0.07495

Stoploss: 0.085814"""


def test_numbered_targets_without_space_after_paren():
    s = parse_signal(GOD_OF_FUTURES)
    assert s.pair == "KNCUSDT" and s.direction == "short" and s.leverage == 35
    assert (s.entry_low, s.entry_high) == (0.0802, 0.0826)
    assert s.take_profits == [0.07979, 0.07737, 0.07495] and s.stop_loss == 0.085814
    # a decimal at line start is still a number, not an enumerator
    s = parse_signal("BTCUSDT LONG\nEntry:\n1.5\nSL 1.2\nTP 2")
    assert s.entry_low == 1.5
