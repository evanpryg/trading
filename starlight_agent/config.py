"""Configuration.

The .env file is loaded from the project root ONLY (explicit path, never searched upward),
so the toko's ``starlight/.env`` (Supabase service key, ROBOT_KEY, ...) can never leak in.
Real environment variables win over the file (same rule as the existing robot).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
LOG_DIR = ROOT / "logs"

_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$")


def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = _LINE.match(raw)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        values[key] = val
    return values


def _env(name: str, file_vals: dict[str, str], default: str = "") -> str:
    v = os.environ.get(name)
    if v is not None and v != "":
        return v
    return file_vals.get(name, default) or default


def _bool(v: str) -> bool:
    return v.strip().lower() in {"1", "true", "ya", "yes", "on"}


def _ids(v: str) -> tuple[int, ...]:
    out = []
    for part in v.replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.append(int(part))
    return tuple(out)


@dataclass(frozen=True)
class Settings:
    root: Path = ROOT
    data_dir: Path = DATA_DIR
    log_dir: Path = LOG_DIR
    db_path: Path = DATA_DIR / "starlight.db"

    telegram_api_id: int | None = None
    telegram_api_hash: str = ""
    telegram_bot_token: str = ""
    telegram_owner_ids: tuple[int, ...] = ()
    telegram_phone: str = ""

    anthropic_api_key: str = ""
    ai_model: str = "claude-opus-5-5"
    ai_signal_parsing: bool = True
    ai_max_calls_per_day: int = 300

    market_base_url: str = "https://api.bybit.com"
    market_proxy: str = ""
    market_source: str = "auto"          # auto (bybit -> gate -> binance) | bybit | gate | binance
    market_symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    market_poll_seconds: int = 60

    paper_start_balance: float = 1000.0
    paper_risk_pct: float = 1.0
    paper_fee_bps: float = 5.5
    paper_slippage_bps: float = 3.0
    paper_auto_open: bool = True

    dashboard_host: str = "127.0.0.1"  # never configurable to 0.0.0.0
    dashboard_port: int = 8765
    dashboard_token: str = ""

    robot_dir: Path = Path(r"F:\02_PROJECT\Bisnis\starlight")
    robot_stale_minutes: int = 10

    keep_awake: bool = True
    workers: tuple[str, ...] = field(default_factory=tuple)

    @property
    def telegram_session_dir(self) -> Path:
        return self.data_dir / "telegram"

    @property
    def ai_enabled(self) -> bool:
        # The SDK can also use an `ant auth login` profile; we treat an explicit key OR
        # STARLIGHT_AI_FORCE=1 as "enabled". Without either, the deterministic parser is used.
        return bool(self.anthropic_api_key) or _bool(os.environ.get("STARLIGHT_AI_FORCE", ""))


def build_settings(env_file: Path | None = None, overrides: dict[str, str] | None = None) -> Settings:
    vals = load_env_file(env_file or ROOT / ".env")
    if overrides:
        vals.update(overrides)
    g = lambda n, d="": _env(n, vals, d)  # noqa: E731
    api_id = g("TELEGRAM_API_ID")
    data_dir = Path(g("STARLIGHT_DATA_DIR", str(DATA_DIR)))
    return Settings(
        data_dir=data_dir,
        db_path=Path(g("STARLIGHT_DB_PATH", str(data_dir / "starlight.db"))),
        log_dir=Path(g("STARLIGHT_LOG_DIR", str(LOG_DIR))),
        telegram_api_id=int(api_id) if api_id.isdigit() else None,
        telegram_api_hash=g("TELEGRAM_API_HASH"),
        telegram_bot_token=g("TELEGRAM_BOT_TOKEN"),
        telegram_owner_ids=_ids(g("TELEGRAM_OWNER_IDS")),
        telegram_phone=g("TELEGRAM_PHONE"),
        anthropic_api_key=g("ANTHROPIC_API_KEY"),
        ai_model=g("STARLIGHT_AI_MODEL", "claude-opus-5-5"),
        ai_signal_parsing=_bool(g("STARLIGHT_AI_SIGNAL_PARSING", "true")),
        ai_max_calls_per_day=int(g("STARLIGHT_AI_MAX_CALLS_PER_DAY", "300") or 300),
        market_base_url=g("STARLIGHT_MARKET_BASE_URL", "https://api.bybit.com").rstrip("/"),
        market_proxy=g("STARLIGHT_MARKET_PROXY"),
        market_source=(g("STARLIGHT_MARKET_SOURCE", "auto") or "auto").strip().lower(),
        market_symbols=tuple(s.strip().upper() for s in g("STARLIGHT_MARKET_SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT").split(",") if s.strip()),
        market_poll_seconds=max(15, int(g("STARLIGHT_MARKET_POLL_SECONDS", "60") or 60)),
        paper_start_balance=float(g("STARLIGHT_PAPER_START_BALANCE", "1000") or 1000),
        paper_risk_pct=float(g("STARLIGHT_PAPER_RISK_PCT", "1") or 1),
        paper_fee_bps=float(g("STARLIGHT_PAPER_FEE_BPS", "5.5") or 5.5),
        paper_slippage_bps=float(g("STARLIGHT_PAPER_SLIPPAGE_BPS", "3") or 3),
        paper_auto_open=_bool(g("STARLIGHT_PAPER_AUTO_OPEN", "true")),
        dashboard_port=int(g("STARLIGHT_DASHBOARD_PORT", "8765") or 8765),
        dashboard_token=g("STARLIGHT_DASHBOARD_TOKEN"),
        robot_dir=Path(g("STARLIGHT_ROBOT_DIR", r"F:\02_PROJECT\Bisnis\starlight")),
        robot_stale_minutes=int(g("STARLIGHT_ROBOT_STALE_MINUTES", "10") or 10),
        keep_awake=_bool(g("STARLIGHT_KEEP_AWAKE", "true")),
        workers=tuple(w.strip() for w in g("STARLIGHT_WORKERS").split(",") if w.strip()),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return build_settings()
