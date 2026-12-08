"""Regressions found during the Phase 7 integration run."""
from datetime import date, datetime, timezone

from starlight_agent.modules.paper.analytics import period_range
from starlight_agent.modules.signals.analytics import resolve_period
from starlight_agent.modules.system.commands import _worker_icon
from starlight_agent.orchestrator.intent import extract_entities, fill_params
from starlight_agent.orchestrator.registry import get_registry


def test_named_period_is_not_overridden_by_day_count():
    cmd = get_registry().get("paper.stats")
    text = "berapa banyak sinyal yang berhasil mencapai target dalam simulasi minggu ini?"
    ex = extract_entities(text, today=date(2026, 12, 8))           # a Tuesday -> days would be 2
    params = fill_params(cmd, ex, text)
    assert "days" not in params
    assert period_range(params["period"])[1] == "minggu ini"


def test_numeric_period_still_sets_days_when_no_period_field():
    cmd = get_registry().get("paper.backtest")
    text = "backtest sinyal 14 hari terakhir"
    params = fill_params(cmd, extract_entities(text, today=date(2026, 12, 8)), text)
    assert params.get("days") == 14


def test_underscored_periods_resolve():
    now = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
    assert period_range("this_month", now=now)[1] == "bulan ini"
    assert period_range("last_week", now=now)[1] == "sejak awal minggu lalu"
    assert resolve_period("this_month", now=now)[2] == "bulan ini"
    assert resolve_period("last_month", now=now)[2] == "bulan lalu"
    assert resolve_period("last_week", now=now)[2] == "minggu lalu"


def test_worker_icon_warns_for_degraded_states():
    assert _worker_icon("running", 3, "ok") == "✅"
    assert _worker_icon("running", 3, "starting") == "✅"
    for state in ("not_configured", "unreachable", "degraded", "not_authorized"):
        assert _worker_icon("running", 3, state) == "⚠️"
    assert _worker_icon("crashed", 3, "ok") == "❌"
