"""File + console logging with rotation. One log file per process (worker name)."""
from __future__ import annotations

import logging
import logging.handlers
import re
import sys

from ..config import get_settings

# Redact things that look like secrets before they reach any log file.
_SECRET_PATTERNS = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),        # telegram bot token
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{10,}\b"),           # anthropic key
    re.compile(r"(?i)(api[_-]?hash|token|secret|password|api[_-]?key)(\"?\s*[:=]\s*\"?)([^\s\"',]{6,})"),
]


def redact(text: str) -> str:
    for pat in _SECRET_PATTERNS[:2]:
        text = pat.sub("[REDACTED]", text)
    text = _SECRET_PATTERNS[2].sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(name: str, level: int = logging.INFO, console: bool = True) -> logging.Logger:
    settings = get_settings()
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)
    fmt = RedactingFormatter("%(asctime)s %(levelname)-7s [%(name)s] %(message)s")
    fh = logging.handlers.RotatingFileHandler(
        settings.log_dir / f"{name}.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8", delay=True
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if console and sys.stdout is not None:
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(fmt)
        root.addHandler(ch)
    # quiet chatty libraries
    for noisy in ("httpx", "httpcore", "telethon", "uvicorn.access", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return logging.getLogger(name)
