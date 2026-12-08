"""Spam heuristics for Telegram chats (pure, no I/O).

Produces a score in 0..1 plus human-readable Indonesian reasons. The threshold lives in the
runtime setting 'telegram.spam_threshold'. Results only ever produce *candidates*: nothing is
deleted automatically - deletion goes through the confirmation gate (telegram.delete_chats).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

TELEGRAM_SERVICE_IDS = {777000, 42777}   # official Telegram notifications / service account

# Phrases typical for scam/promo chats (Indonesian + English). Lower-case, matched on word boundaries.
SPAM_PHRASES: tuple[str, ...] = (
    # investment / money schemes
    "investasi", "profit harian", "profit per hari", "profit tiap hari", "modal kecil", "untung besar",
    "cuan tiap hari", "penghasilan tambahan", "passive income", "kerja dari rumah", "work from home",
    "guaranteed profit", "double your", "daily profit", "investment plan", "binary option", "forex robot",
    "trading bot gratis", "pasti profit", "bebas rugi",
    # gambling
    "slot", "gacor", "maxwin", "judi", "togel", "casino", "betting", "deposit pulsa", "rtp live", "scatter",
    "bonus new member", "jackpot",
    # loans
    "pinjol", "pinjaman online", "dana cepat", "pinjaman cepat", "tanpa jaminan", "cair cepat",
    # giveaways / airdrops
    "airdrop", "claim", "klaim", "giveaway", "hadiah", "free gift", "free crypto", "free usdt", "bagi-bagi",
    "selamat anda", "congratulations you", "you have won", "anda terpilih",
    # adult / misc spam
    "open bo", "vcs", "18+", "onlyfans", "hot girls", "dating", "jual akun", "jual followers",
    "promo", "diskon", "limited offer", "click here", "klik link",
)

_PHRASE_RES = [(p, re.compile(r"(?<![\w])" + re.escape(p) + r"(?![\w])", re.IGNORECASE)) for p in SPAM_PHRASES]

LINK_PATTERNS = re.compile(
    r"(t\.me/(joinchat/|\+)|telegram\.me/joinchat|bit\.ly/|tinyurl\.com/|s\.id/|cutt\.ly/|shorturl\.at/|"
    r"rebrand\.ly/|is\.gd/|wa\.me/|chat\.whatsapp\.com/|linktr\.ee/)",
    re.IGNORECASE,
)

MANY_UNREAD_PRIVATE = 10
MANY_UNREAD_GROUP = 300


@dataclass
class SpamVerdict:
    score: float
    reasons: list[str] = field(default_factory=list)

    def is_candidate(self, threshold: float) -> bool:
        return self.score >= threshold


def find_phrases(text: str | None) -> list[str]:
    if not text:
        return []
    return [p for p, rx in _PHRASE_RES if rx.search(text)]


def has_spam_link(text: str | None) -> bool:
    return bool(text and LINK_PATTERNS.search(text))


def _g(chat: Any, name: str, default: Any = None) -> Any:
    if isinstance(chat, dict):
        return chat.get(name, default)
    return getattr(chat, name, default)


def score_chat(chat: Any) -> SpamVerdict:
    """Score a chat. ``chat`` is a ChatInfo / dict with: chat_id, type ('user','bot','group',
    'supergroup','channel'), title, username, is_contact, unread_count, last_message_preview,
    last_message_out, is_scam, is_fake, is_verified, is_monitored."""
    chat_id = _g(chat, "chat_id")
    ctype = _g(chat, "type", "user")
    if chat_id in TELEGRAM_SERVICE_IDS or _g(chat, "is_monitored") or _g(chat, "is_self"):
        return SpamVerdict(0.0, [])
    if _g(chat, "is_verified") and not (_g(chat, "is_scam") or _g(chat, "is_fake")):
        return SpamVerdict(0.0, [])

    score = 0.0
    reasons: list[str] = []
    title = _g(chat, "title") or ""
    preview = _g(chat, "last_message_preview") or ""
    unread = int(_g(chat, "unread_count", 0) or 0)
    replied = bool(_g(chat, "last_message_out"))
    contact = bool(_g(chat, "is_contact"))

    if _g(chat, "is_scam") or _g(chat, "is_fake"):
        score += 0.7
        reasons.append("ditandai SCAM/FAKE oleh Telegram")

    phrases = []
    for p in find_phrases(title) + find_phrases(preview):
        if p not in phrases:
            phrases.append(p)
    if phrases:
        score += min(0.45, 0.2 * len(phrases))
        reasons.append("kata promosi/spam: " + ", ".join(phrases[:4]))

    if has_spam_link(preview) or has_spam_link(title):
        score += 0.2
        reasons.append("tautan undangan/pemendek link")

    if ctype == "user":
        if not contact:
            score += 0.25
            reasons.append("chat pribadi dari bukan kontak")
            if not replied and unread >= 1:
                score += 0.1
                reasons.append("tidak pernah Anda balas")
        if unread >= MANY_UNREAD_PRIVATE and not replied:
            score += 0.15
            reasons.append(f"{unread} pesan belum dibaca")
    elif ctype == "bot":
        if not replied:
            score += 0.3
            reasons.append("bot yang tidak pernah Anda pakai/balas")
        if unread >= MANY_UNREAD_PRIVATE:
            score += 0.15
            reasons.append(f"{unread} pesan belum dibaca dari bot")
    else:  # group / supergroup / channel
        if phrases:
            score += 0.15
            reasons.append("grup/channel berisi promosi")
        if unread >= MANY_UNREAD_GROUP and not replied:
            score += 0.1
            reasons.append(f"{unread} pesan belum dibaca, tidak pernah ikut bicara")

    if contact:
        score *= 0.5   # contacts are rarely spam - halve, never zero (scam flags still count)
    return SpamVerdict(round(max(0.0, min(1.0, score)), 3), reasons)
