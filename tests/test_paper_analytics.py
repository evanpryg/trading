from datetime import datetime, timezone

import pytest

from starlight_agent.modules.paper.analytics import breakdown, period_range, summarize


def _t(i, net, tp_hit=0, reason=None, **kw):
    reason = reason or ("tp" if net > 0 else "sl")
    d = {"id": i, "net_pnl": net, "fees": 0.5, "r_multiple": net / 10, "tp_hit": tp_hit, "exit_reason": reason,
         "closed_at": f"2026-12-0{i}T10:00:00+00:00", "direction": "long", "leverage": 1,
         "take_profits_json": "[1,2]", "source_chat_id": -100, "source_title": "Grup A"}
    d.update(kw)
    return d


SEQ = [_t(1, 10, 1), _t(2, -5), _t(3, 20, 2), _t(4, -15), _t(5, -10, 1, "sl_after_tp"), _t(6, 5, 1),
       _t(7, 0, 0, "not_filled", r_multiple=None, fees=0)]


def test_summary_known_sequence():
    s = summarize(SEQ, start_balance=100)
    assert s["trades"] == 6 and s["not_filled"] == 1
    assert s["wins"] == 3 and s["losses"] == 3
    assert s["win_rate"] == pytest.approx(50.0)
    assert s["profit_factor"] == pytest.approx(35 / 30)
    assert s["expectancy"] == pytest.approx(5 / 6)
    assert s["avg_r"] == pytest.approx(0.5 / 6)
    assert s["total_net_pnl"] == pytest.approx(5)
    # equity 110,105,125,110,100,105 -> peak 125, trough 100
    assert s["max_drawdown"] == pytest.approx(25)
    assert s["max_drawdown_pct"] == pytest.approx(20)
    assert s["tp1_reached"] == 4 and s["full_tp"] == 3 and s["stopped"] == 3
    assert s["end_equity"] == pytest.approx(105)


def test_summary_empty_and_no_losses():
    e = summarize([])
    assert e["trades"] == 0 and e["win_rate"] is None and e["profit_factor"] is None
    w = summarize([_t(1, 3)])
    assert w["win_rate"] == 100 and w["profit_factor"] is None and w["max_drawdown"] == 0


def test_breakdown_by_type_and_group():
    trades = SEQ[:6] + [_t(8, 7, 1, direction="short", leverage=10, take_profits_json="[1]",
                           source_title="Grup B", closed_at="2026-12-08T10:00:00+00:00")]
    bd = breakdown(trades, 100)
    assert set(bd["by_group"]) == {"Grup A", "Grup B"}
    assert bd["by_direction"]["short"]["trades"] == 1
    assert bd["by_leverage"]["dengan_leverage"]["wins"] == 1
    assert bd["by_num_tps"]["2_tp"]["trades"] == 6
    assert "2026-12-08" in bd["by_day"]


def test_period_ranges_in_wib():
    now = datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)       # Wednesday 10:00 WIB
    start, label = period_range("minggu ini", now=now)
    assert label == "minggu ini" and start == datetime(2026, 12, 6, 17, 0, tzinfo=timezone.utc)  # Mon 00:00 WIB
    start, _ = period_range("hari ini", now=now)
    assert start == datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc)
    start, _ = period_range("bulan ini", now=now)
    assert start == datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc)
    start, label = period_range(days=7, now=now)
    assert label == "7 hari terakhir" and start == datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)
    assert period_range("semua", now=now)[0] is None
    assert period_range("30 hari", now=now)[1] == "30 hari terakhir"
