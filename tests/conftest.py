"""Every test runs against a fresh temporary database and log dir - never data/starlight.db."""
from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("STARLIGHT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("STARLIGHT_DB_PATH", str(tmp_path / "data" / "test.db"))
    monkeypatch.setenv("STARLIGHT_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("TELEGRAM_OWNER_IDS", "111")
    # make sure tests never use a real key or the real .env-driven AI
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.delenv("STARLIGHT_AI_FORCE", raising=False)
    from starlight_agent import config, db
    from starlight_agent.orchestrator import registry

    config.get_settings.cache_clear()
    monkeypatch.setattr(config, "load_env_file", lambda path: {})  # ignore the real .env
    config.get_settings.cache_clear()
    db.reset_conn()
    registry._REGISTRY = None
    db.migrate()
    yield tmp_path
    db.reset_conn()
    config.get_settings.cache_clear()
    registry._REGISTRY = None
