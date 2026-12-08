"""Data models of the signal-intelligence module.

A ParsedSignal is what a Telegram post *claims*. It is never trading advice: it is validated,
scored for parser certainty (not trade quality) and only ever used for local paper simulation.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Direction = Literal["long", "short"]

# Message classification produced by the parser.
KIND_SIGNAL = "signal"     # a concrete trade setup
KIND_UPDATE = "update"     # result / follow-up post ("TP1 hit ✅", "move SL to entry")
KIND_OTHER = "other"       # chatter, recaps, anything else

# Statuses (must match the trading_signals CHECK constraint).
STATUSES = ("new", "valid", "invalid", "duplicate", "conflicting", "expired", "active", "closed")

# Entries in trading_signals.validation_errors that start with this prefix are informational notes,
# not errors (e.g. "note: pesan sumber dihapus"). Everything else is a validation error.
NOTE_PREFIX = "note: "


class ParsedSignal(BaseModel):
    pair: str                                   # normalised, e.g. 'BTCUSDT'
    direction: Direction
    entry_low: float | None = None
    entry_high: float | None = None
    stop_loss: float | None = None
    take_profits: list[float] = Field(default_factory=list)
    leverage: float | None = None
    raw: str = ""
    # extras (not required by consumers)
    market_entry: bool = False                  # "Entry: market / CMP" - no explicit price
    direction_inferred: bool = False            # no LONG/SHORT word, inferred from SL/TP geometry
    parser: Literal["regex", "ai", "manual"] = "regex"
    confidence: float = 0.0                     # 0..1 parser certainty (NOT trade quality)
    notes: list[str] = Field(default_factory=list)

    @property
    def entry_mid(self) -> float | None:
        if self.entry_low is None and self.entry_high is None:
            return None
        lo = self.entry_low if self.entry_low is not None else self.entry_high
        hi = self.entry_high if self.entry_high is not None else self.entry_low
        return (lo + hi) / 2.0


def split_errors(items: list[str] | None) -> tuple[list[str], list[str]]:
    """Split a validation_errors list into (errors, notes)."""
    errors, notes = [], []
    for it in items or []:
        if isinstance(it, str) and it.startswith(NOTE_PREFIX):
            notes.append(it[len(NOTE_PREFIX):])
        else:
            errors.append(str(it))
    return errors, notes
