"""Deterministic multi-format parser for Telegram trading-signal posts.

Public API:
    parse_signal(text) -> ParsedSignal | None     concrete setup or None
    detect_kind(text) -> 'signal' | 'update' | 'other'
    is_update(text) -> bool                       result/follow-up posts ("TP1 hit ✅")
    looks_like_signal(text) -> bool               signal-ish text (used to decide on AI fallback)
    normalize_pair(raw) -> str | None             'btc/usdt' -> 'BTCUSDT', '#btc' -> 'BTCUSDT'
    score_confidence(sig) -> float                parser certainty 0..1 (NOT trade quality)

Approach: normalise the text (NFKC, strip emojis/bullets, unify dashes), find keyword anchors
(entry / SL / TP / leverage / stoppers), and read the numbers in the segment after each anchor.
Pair and direction are searched in the whole text. Anything ambiguous yields None.
"""
from __future__ import annotations

import math
import re
import unicodedata

from .models import KIND_OTHER, KIND_SIGNAL, KIND_UPDATE, ParsedSignal

# ----------------------------------------------------------------------------- normalisation

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−﹘﹣－"), "-")


def normalize_text(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "")
    t = t.translate(_DASHES)
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    for zw in ("⃣", "️", "‍", "​"):
        t = t.replace(zw, "")
    out = []
    for ch in t:
        if ch == "\n":
            out.append(ch)
        elif ch == "\t":
            out.append(" ")
        elif ord(ch) < 128 or ch.isalnum():
            out.append(ch)
        else:                      # emojis, bullets, arrows, box drawing ... -> space
            out.append(" ")
    t = re.sub(r"[ ]+", " ", "".join(out))
    return "\n".join(ln.strip() for ln in t.split("\n")).strip()


# ----------------------------------------------------------------------------- numbers

_NUM_RE = re.compile(r"(?<![A-Za-z0-9_#.,])(\d+(?:[.,]\d+)*)(?:\s?([kK])(?![A-Za-z]))?")
_AFTER_SKIP = re.compile(r"\s?(?:[xX](?![A-Za-z])|%)")
_AFTER_LETTER = re.compile(r"[A-Za-z]")
_AFTER_OK_WORD = re.compile(r"\s?(?:usdt|usd|usdc)\b", re.I)


def _token_to_floats(tok: str) -> list[float]:
    try:
        if "," in tok and "." in tok:
            if tok.rfind(",") > tok.rfind("."):          # 1.234,56 (European)
                return [float(tok.replace(".", "").replace(",", "."))]
            return [float(tok.replace(",", ""))]          # 1,234.56
        if "," in tok:
            parts = tok.split(",")
            if parts[0] != "0" and len(parts[0]) <= 3 and all(len(p) == 3 for p in parts[1:]):
                return [float("".join(parts))]            # 92,400 -> 92400
            if len(parts) == 2:
                return [float(parts[0] + "." + parts[1])]  # 0,0045 -> 0.0045
            return [float(p) for p in parts if p]          # 3450,3400,3350 -> list
        if tok.count(".") > 1:
            parts = tok.split(".")
            if parts[0] != "0" and len(parts[0]) <= 3 and all(len(p) == 3 for p in parts[1:]):
                return [float("".join(parts))]            # 1.234.567
            return []
        return [float(tok)]
    except ValueError:
        return []


def numbers_in(s: str) -> list[float]:
    """Price-like numbers in a string. Skips leverage (20x), percentages (2%), timeframes (4h)."""
    out: list[float] = []
    for m in _NUM_RE.finditer(s):
        rest = s[m.end():m.end() + 6]
        if _AFTER_SKIP.match(rest):
            continue
        if not m.group(2) and _AFTER_LETTER.match(rest) and not _AFTER_OK_WORD.match(rest):
            continue                                      # 4h, 15m, 1000PEPE, 2R ...
        vals = _token_to_floats(m.group(1))
        if m.group(2):
            vals = [v * 1000 for v in vals]
        out.extend(v for v in vals if math.isfinite(v))
    return out


_ENUM_LINE = re.compile(r"(?m)^\s*\(?\d{1,2}\s*(?:\)\s*|\.\s+)")  # "1) 93000" / "1)0.0797" / "2. 93500"
_ENUM_INLINE = re.compile(r"(?<![\d.,])\d{1,2}\s?[)\]](?=\s|$|\d)")  # "1) 93000 2)93500"
_PARENS = re.compile(r"\([^()\n]*\)")
_NUMERIC_LINE_JUNK = re.compile(r"(?i)[\s/\-|;:,~$=@>]+|\b(?:to|and|dan|sampai|hingga|usdt|usd|usdc)\b")


def _clean_segment(seg: str) -> str:
    seg = _ENUM_LINE.sub(" ", seg)
    seg = _ENUM_INLINE.sub(" ", seg)
    return _PARENS.sub(" ", seg)


def _is_numeric_line(line: str) -> bool:
    if not numbers_in(line):
        return False
    rest = _NUM_RE.sub(" ", line)
    rest = re.sub(r"(?i)\b[kK]\b", " ", rest)
    rest = _NUMERIC_LINE_JUNK.sub("", rest)
    return rest == ""


def segment_numbers(seg: str) -> list[float]:
    """Numbers on the first line of a segment plus following purely-numeric lines."""
    lines = _clean_segment(seg).split("\n")
    out = numbers_in(lines[0])
    for ln in lines[1:]:
        if not ln.strip():
            if out:
                break
            continue
        if _is_numeric_line(ln):
            out.extend(numbers_in(ln))
        else:
            break
    return out


# ----------------------------------------------------------------------------- keywords

_ENUM = r"(?:\s?\d{1,2}(?=\s*[:=)\-]|\s+\d))?"
_ENTRY_KW = (r"(?:\bentry\s*(?:zone|price|area|range|point|harga)?|\bentries|\bentri"
             r"|\b(?:buy|sell|long|short)\s*(?:zone|area|range)|\bharga\s*masuk|\barea\s*masuk|\bmasuk(?:\s+di)?"
             r"|\b(?:buy|sell|beli|jual)(?:\s*(?:at|price|harga|di))?(?=\s*[:=]\s*[$\d.])"   # 'Buy: 0.1228' label
             r"|\bep|\bopen\s*(?:price|at|di)|@)(?![a-z])" + _ENUM)
_SL_KW = r"(?:\bstop[\s\-]?loss|\bstoploss|\bs/l|\bsl|\bstop|\binvalidation|\bcut[\s\-]?loss|\bcutloss|\bcl)(?![a-z])"
_TP_KW = (r"(?:\btake[\s\-]?profits?|\btakeprofits?|\btargets?|\btgt|\btp|\bt(?=\d))(?![a-z])" + _ENUM)
_LEV_KW = r"(?:\bleverage|\blev|\blv|\bcross|\bisolated|\bisolate|\bisol|\bmargin)(?![a-z])"
_STOP_KW = r"(?:\brisk|\br\s?:\s?r|\brr|\btimeframe|\btf|\bnote|\bcatatan|\bduration|\bdurasi)(?![a-z])"

_KW = re.compile(rf"(?P<entry>{_ENTRY_KW})|(?P<sl>{_SL_KW})|(?P<tp>{_TP_KW})|(?P<lev>{_LEV_KW})|(?P<stop>{_STOP_KW})",
                 re.I)

_MARKET_WORDS = re.compile(r"(?i)\b(?:market|cmp|now|sekarang|current|harga\s*pasar|mp|instant)\b")

_LEV_RE = re.compile(
    r"(?i)\b(?:leverage|lev|lv|cross|isolated|isolate|isol)\b\s*(?:mode)?\s*[:=\-@]?\s*"
    r"(?:cross|isolated)?\s*[:=\-]?\s*(?:x\s?)?(\d{1,3}(?:[.,]\d+)?)\s*(?:x\b)?")
_LEV_RE2 = re.compile(r"(?i)(?<![A-Za-z0-9.,])(\d{1,3})\s?x(?![A-Za-z0-9])|(?<![A-Za-z0-9])x\s?(\d{1,3})(?![\d.,])")

# ----------------------------------------------------------------------------- direction

_DIR_RE = re.compile(r"(?i)\b(long|short|buy|sell|beli|jual)\b")
_DIR_MAP = {"long": "long", "buy": "long", "beli": "long", "short": "short", "sell": "short", "jual": "short"}
# 'Buy: 0.1228' / 'Sell = 12' is an entry-price label, not a direction (Crypto-Bulls style posts say
# 'Short' on one line and 'Buy: <price>' on the next).
_DIR_LABEL_RE = re.compile(r"(?i)\s*(?:(?:at|price|harga|di)\s*)?[:=]\s*[$\d.]")


def _direction_matches(clean: str) -> list[re.Match]:
    ms = list(_DIR_RE.finditer(clean))
    words = [m for m in ms if not (m.group(1).lower() in ("buy", "sell", "beli", "jual")
                                   and _DIR_LABEL_RE.match(clean, m.end()))]
    return words or ms

# ----------------------------------------------------------------------------- pairs

_STOPWORDS = {
    "LONG", "SHORT", "BUY", "SELL", "BELI", "JUAL", "ENTRY", "ENTRIES", "TP", "SL", "TARGET", "TARGETS", "STOP",
    "LOSS", "STOPLOSS", "LEVERAGE", "LEV", "CROSS", "ISOLATED", "SIGNAL", "SIGNALS", "SINYAL", "SCALP", "SCALPING",
    "SWING", "SPOT", "FUTURES", "FUTURE", "NEW", "VIP", "FREE", "PUMP", "ZONE", "PRICE", "TRADE", "TRADING",
    "MARKET", "CMP", "NOW", "IN", "AT", "TO", "OF", "THE", "AND", "OR", "DI", "KE", "ON", "FOR", "ALL", "USDT",
    "USD", "USDC", "BUSD", "PERP", "BINANCE", "BYBIT", "OKX", "BITGET", "MEXC", "ALERT", "UPDATE", "PROFIT",
    "RISK", "MID", "HIGH", "LOW", "STRONG", "BULLISH", "BEARISH", "SETUP", "CALL", "ID", "NO", "HIT", "DONE",
    "TF", "RR", "EP", "TAKE", "TGT", "CL", "INFO", "CRYPTO", "COIN", "MARGIN", "MODE", "LIMIT", "ORDER", "POSISI",
    "OPEN", "CLOSE", "CLOSED", "GAIN", "ROI", "PNL", "PAIR", "ASSET", "AREA", "HARGA", "MASUK", "DCA", "TEST",
}
_KNOWN_COINS = {
    "BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "DOT", "MATIC", "POL", "LTC", "TRX", "TON",
    "SHIB", "PEPE", "ARB", "SUI", "APT", "NEAR", "ATOM", "FIL", "INJ", "TIA", "SEI", "WIF", "BONK", "FLOKI",
    "ORDI", "ETC", "BCH", "XLM", "HBAR", "ICP", "UNI", "AAVE", "MKR", "LDO", "RNDR", "RENDER", "FET", "GRT",
    "IMX", "STX", "RUNE", "ALGO", "EGLD", "SAND", "MANA", "AXS", "GALA", "APE", "CRV", "DYDX", "GMX", "JUP",
    "PYTH", "WLD", "ENA", "ONDO", "TAO", "KAS", "PNUT", "HYPE", "TRUMP", "XMR", "ZEC", "OP", "BLUR", "JTO",
}
_SAFE_LOWER_COINS = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "PEPE", "SHIB", "LTC", "TRX"}

_PAIR_QUOTED = re.compile(r"(?i)(?<![A-Za-z0-9])[#$]?([A-Za-z0-9]{1,15}?)[/\-_:]?(USDT|USDC|BUSD|USD)"
                          r"(?:\.P\b|\s?\.?PERP\b)?(?![A-Za-z])")
_PAIR_TAG = re.compile(r"(?<![A-Za-z0-9])[#$]([A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*)(?![A-Za-z0-9])")
_PAIR_BARE = re.compile(r"(?<![A-Za-z0-9#$])([A-Za-z0-9]{2,10})(?![A-Za-z0-9])")
_PAIR_NEAR_DIR = re.compile(r"\b([A-Z][A-Z0-9]{1,11})\s+(?:LONG|SHORT|BUY|SELL)\b|\b(?:LONG|SHORT|BUY|SELL)\s+([A-Z][A-Z0-9]{1,11})\b")

PAIR_FORMAT = re.compile(r"^(?=[A-Z0-9]*[A-Z])[A-Z0-9]{2,20}(?:USDT|USDC)$")


def _valid_base(base: str) -> bool:
    b = base.upper()
    return 2 <= len(b) <= 15 and any(c.isalpha() for c in b) and b not in _STOPWORDS


def _make_pair(base: str, quote: str = "USDT") -> str:
    quote = quote.upper()
    if quote not in ("USDT", "USDC"):
        quote = "USDT"
    return base.upper() + quote


def _find_pairs(clean: str) -> list[tuple[int, int, str]]:
    """All pair candidates as (priority, position, pair); lower priority value wins."""
    found: list[tuple[int, int, str]] = []
    for m in _PAIR_QUOTED.finditer(clean):
        if _valid_base(m.group(1)):
            found.append((0, m.start(), _make_pair(m.group(1), m.group(2))))
    for m in _PAIR_TAG.finditer(clean):
        base = m.group(1).upper()
        qm = re.match(r"^(.+?)(USDT|USDC|BUSD|USD)(?:P|PERP)?$", base)
        if qm and _valid_base(qm.group(1)):
            found.append((0, m.start(), _make_pair(qm.group(1), qm.group(2))))
        elif _valid_base(base):
            # '#BTC' (known coin) beats a bare 'BTC'; unknown tags ('#VIP1') only win when nothing else is found
            found.append((1 if base in _KNOWN_COINS else 3, m.start(), _make_pair(base)))
    for m in _PAIR_BARE.finditer(clean):
        word = m.group(1)
        up = word.upper()
        if up in _KNOWN_COINS and (word.isupper() or up in _SAFE_LOWER_COINS):
            found.append((2, m.start(), _make_pair(up)))
    if not found:
        for m in _PAIR_NEAR_DIR.finditer(clean):
            base = m.group(1) or m.group(2)
            if _valid_base(base):
                found.append((4, m.start(), _make_pair(base)))
    return found


def normalize_pair(raw: str | None) -> str | None:
    """Normalise a user/AI-provided pair or asset: 'btc' / 'BTC/USDT' / '#BTC' / 'BTCUSDT.P' -> 'BTCUSDT'."""
    if not raw:
        return None
    s = normalize_text(str(raw)).strip().upper().lstrip("#$")
    s = re.sub(r"(?:\.P|\s?\.?PERP)$", "", s)
    s = re.sub(r"[\s/\-_:]", "", s)
    if not s or not re.fullmatch(r"[A-Z0-9]{2,25}", s):
        return None
    m = re.fullmatch(r"(.+?)(USDT|USDC|BUSD|USD)", s)
    if m and any(c.isalpha() for c in m.group(1)) and m.group(1) not in _STOPWORDS:
        pair = _make_pair(m.group(1), m.group(2))
    elif any(c.isalpha() for c in s) and s not in _STOPWORDS:
        pair = _make_pair(s)
    else:
        return None
    return pair if PAIR_FORMAT.match(pair) else None


# ----------------------------------------------------------------------------- updates

_UPDATE_PATTERNS = [re.compile(p, re.I) for p in (
    r"\b(?:tp|target|take\s*profit)\s*\d{0,2}\s*(?:is\s+|has\s+been\s+|sudah\s+|udah\s+)?(?:hit|done|reached|tercapai|kena|"
    r"tersentuh|touched|achieved|smashed|secured|booked|filled)\b",
    r"\b(?:tp|target)\s*\d{0,2}\s*[:\-]?\s*✅",
    r"\ball\s+(?:tps?|targets?)\s+(?:hit|done|reached|achieved|smashed)",
    r"\b(?:sl|stop\s*loss|stoploss)\s*(?:hit|kena|tersentuh|touched|triggered)\b",
    r"\bstopped\s*out\b",
    r"\b(?:move|moved|geser|pindah(?:kan)?)\s+(?:the\s+)?(?:sl|stop\s*loss|stoploss)\b",
    r"\b(?:sl|stop\s*loss)\s+(?:to|ke)\s+(?:be|breakeven|break\s*even|entry)\b",
    r"\bclosed?\s+(?:in|at|with|for)\s+(?:profit|loss|\+|-|be\b|breakeven)",
    r"\b(?:profit|gain|pnl|roi|cuan)\s*[:=]?\s*\+?\d+(?:[.,]\d+)?\s*%",
    r"\+\s?\d+(?:[.,]\d+)?\s*%\s*(?:profit|gain|roi|✅|\U0001F525|\U0001F680|\U0001F4B0)",
    r"\b(?:signal|sinyal|trade|posisi|position)\s+(?:closed|ditutup|cancel(?:led)?|dibatalkan|invalid)\b",
    r"\b(?:cancel(?:led)?|dibatalkan|batalkan)\b",
    r"\b(?:entry|order)\s+(?:filled|activated|triggered|kena)\b",
)]


def is_update(text: str) -> bool:
    """Result/follow-up post (TP hit, SL hit, move SL, closed with profit ...) without its own entry."""
    raw = text or ""
    if not any(p.search(raw) for p in _UPDATE_PATTERNS):
        return False
    clean = normalize_text(raw)
    for m in _KW.finditer(clean):
        if m.lastgroup == "entry" and m.group(0).strip() != "@":
            seg = clean[m.end():]
            nxt = _KW.search(clean, m.end())
            if nxt:
                seg = clean[m.end():nxt.start()]
            if segment_numbers(seg):
                return False     # carries its own entry price -> a (re)posted signal, not an update
    return True


# ----------------------------------------------------------------------------- main parser

def _extract_fields(clean: str) -> dict:
    kws = list(_KW.finditer(clean))
    entry_nums: list[float] | None = None
    market = False
    sl: float | None = None
    tps: list[float] = []
    first_kw_pos = kws[0].start() if kws else len(clean)
    for i, m in enumerate(kws):
        end = kws[i + 1].start() if i + 1 < len(kws) else len(clean)
        seg = clean[m.end():end]
        kind = m.lastgroup
        if kind == "entry":
            if m.group(0).strip() == "@" and entry_nums:
                continue
            nums = segment_numbers(seg)
            if nums:
                entry_nums = (entry_nums or []) + nums     # 'Entry 1: .. Entry 2: ..' -> one zone
            elif entry_nums is None and _MARKET_WORDS.search(seg.split("\n")[0]):
                market = True
        elif kind == "sl":
            if sl is None:
                nums = segment_numbers(seg)
                if nums:
                    sl = nums[0]
        elif kind == "tp":
            tps.extend(segment_numbers(seg))
    return {"kws": kws, "entry_nums": entry_nums, "market": market, "sl": sl, "tps": tps,
            "first_kw_pos": first_kw_pos}


def _header_entry(clean: str, kws: list, dir_match: re.Match | None) -> list[float]:
    """'BTCUSDT LONG 92500' - numbers on the direction line before any keyword on that line."""
    if dir_match is None:
        return []
    line_start = clean.rfind("\n", 0, dir_match.start()) + 1
    line_end = clean.find("\n", dir_match.start())
    line_end = len(clean) if line_end < 0 else line_end
    for m in kws:
        if line_start <= m.start() < line_end:
            line_end = m.start()
            break
    part = clean[line_start:line_end]
    part = _PAIR_QUOTED.sub(" ", part)
    part = _PAIR_TAG.sub(" ", part)
    return numbers_in(_clean_segment(part))


def _parse_leverage(clean: str) -> float | None:
    m = _LEV_RE.search(clean)
    val = None
    if m:
        val = m.group(1)
    else:
        m2 = _LEV_RE2.search(clean)
        if m2:
            val = m2.group(1) or m2.group(2)
    if val is None:
        return None
    try:
        return float(val.replace(",", "."))
    except ValueError:
        return None


def _dedupe(values: list[float]) -> list[float]:
    seen, out = set(), []
    for v in values:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def score_confidence(sig: ParsedSignal, *, multiple_pairs: bool = False, ambiguous_direction: bool = False) -> float:
    """Parser certainty (NOT trade quality). Regex with entry+SL+TP ~0.9; missing SL lowers it."""
    score = 0.5
    if sig.entry_low is not None and sig.entry_high is not None and not sig.market_entry:
        score += 0.15
    elif sig.entry_low is not None or sig.market_entry:
        score += 0.08
    if sig.stop_loss is not None:
        score += 0.15
    if sig.take_profits:
        score += 0.1
    if sig.direction_inferred:
        score -= 0.15
    if multiple_pairs:
        score -= 0.2
    if ambiguous_direction:
        score -= 0.1
    score = min(score, 0.9)
    if sig.parser == "ai":
        score = min(score, 0.75)
    return round(max(0.0, min(1.0, score)), 3)


def parse_signal(text: str) -> ParsedSignal | None:
    """Parse a Telegram post into a ParsedSignal, or None when it is not a concrete signal."""
    if not text or not text.strip() or len(text) > 6000:
        return None
    if is_update(text):
        return None
    clean = normalize_text(text)
    if not clean:
        return None

    pairs = _find_pairs(clean)
    if not pairs:
        return None
    pairs.sort(key=lambda x: (x[0], x[1]))
    pair = pairs[0][2]
    multiple_pairs = len({p[2] for p in pairs if p[0] <= 2}) > 1

    f = _extract_fields(clean)
    dir_matches = _direction_matches(clean)
    directions = [_DIR_MAP[m.group(1).lower()] for m in dir_matches]

    entry_nums = f["entry_nums"]
    if entry_nums is None and not f["market"]:
        hdr = _header_entry(clean, f["kws"], dir_matches[0] if dir_matches else None)
        if hdr:
            entry_nums = hdr
    sl = f["sl"]
    tps = _dedupe(f["tps"])[:12]
    market = f["market"]

    entry_low = entry_high = None
    if entry_nums:
        entry_nums = entry_nums[:6]
        entry_low, entry_high = min(entry_nums), max(entry_nums)
        market = False

    if entry_low is None and not market:
        if sl is not None and tps:
            market = True          # SL + TP without entry price: entry at market
        else:
            return None
    if sl is None and not tps:
        return None

    # direction: explicit word, else geometry
    direction = None
    inferred = False
    ambiguous = len(set(directions)) > 1
    if directions:
        direction = directions[0]
    ref = None if entry_low is None else (entry_low + entry_high) / 2
    geo = None
    if ref is not None and sl is not None and tps:
        if sl < ref < tps[0]:
            geo = "long"
        elif sl > ref > tps[0]:
            geo = "short"
    elif ref is not None and sl is not None:
        geo = "long" if sl < ref else "short"
    elif ref is not None and tps:
        geo = "long" if tps[0] > ref else "short"
    if direction is None:
        if geo is None:
            return None
        direction, inferred = geo, True
    elif ambiguous and geo is not None:
        direction = geo

    notes = []
    if multiple_pairs:
        notes.append("lebih dari satu pair di pesan, dipakai yang pertama")
    if ambiguous:
        notes.append("kata arah ganda (long & short) di pesan")
    if inferred:
        notes.append("arah disimpulkan dari posisi SL/TP")
    if market:
        notes.append("entry di harga market (tanpa angka)")

    sig = ParsedSignal(
        pair=pair, direction=direction, entry_low=entry_low, entry_high=entry_high, stop_loss=sl,
        take_profits=tps, leverage=_parse_leverage(clean), raw=text, market_entry=market,
        direction_inferred=inferred, parser="regex", notes=notes,
    )
    sig.confidence = score_confidence(sig, multiple_pairs=multiple_pairs, ambiguous_direction=ambiguous)
    return sig


def looks_like_signal(text: str) -> bool:
    """Signal-ish text the regex parser may have failed on (gate for the AI fallback)."""
    if not text or len(text) < 8 or len(text) > 6000 or is_update(text):
        return False
    clean = normalize_text(text)
    has_dir = bool(_DIR_RE.search(clean))
    has_pair = bool(_find_pairs(clean))
    kinds = {m.lastgroup for m in _KW.finditer(clean)} & {"entry", "sl", "tp"}
    has_num = bool(numbers_in(clean))
    return has_num and (has_dir or has_pair) and (len(kinds) >= 2 or (has_dir and has_pair and len(kinds) >= 1))


def detect_kind(text: str) -> str:
    if parse_signal(text) is not None:
        return KIND_SIGNAL
    if is_update(text):
        return KIND_UPDATE
    return KIND_OTHER
