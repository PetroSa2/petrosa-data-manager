"""Per-round loss-vs-plan flag of GET /analysis/rounds (petrosa-data-manager#987)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from data_manager.api.routes import analysis, strategy_net_r
from data_manager.services.round_book import build_report
from data_manager.services.scorecard import plan_fields

D = Decimal
T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def _fill(side, price, minutes, **extra):
    return {
        "event_type": "filled",
        "strategy_id": "A",
        "symbol": "BTCUSDT",
        "side": side,
        "fill_qty": 1,
        "fill_price": price,
        "fill_time": T0 + timedelta(minutes=minutes),
        **extra,
    }


def _round(exit_price, minute, position_id):
    return [
        _fill("buy", 100, minute, position_id=position_id),
        _fill("sell", exit_price, minute + 5, position_id=position_id),
    ]


def test_plan_fields_flag_boundary_profit_and_unknown_stop():
    stop = D("0.1")  # planned loss = 100 x 10% = 10
    over = plan_fields(D("-21"), D("100"), stop)
    assert over["loss_exceeds_plan"] is True
    assert over["planned_loss"] == "10" and over["loss_plan_ratio"] == "2.1"
    assert over["planned_stop_unknown"] is False
    assert plan_fields(D("-20"), D("100"), stop)["loss_exceeds_plan"] is False
    win = plan_fields(D("5"), D("100"), stop)
    assert win["loss_exceeds_plan"] is False and win["loss_plan_ratio"] == "0"
    unknown = plan_fields(D("-500"), D("100"), None)
    assert unknown["loss_exceeds_plan"] is None
    assert unknown["planned_stop_unknown"] is True
    assert unknown["planned_loss"] is None and unknown["loss_plan_ratio"] is None


def _report():
    rows = _round(79, 0, "p-over") + _round(110, 20, "p-win") + _round(50, 40, "p-none")
    return build_report(rows, round_rows_for="A", with_plan_inputs=True)


@pytest.mark.asyncio
async def test_round_rows_carry_the_flag_false_and_unknown_cases():
    report = _report()
    stops = {"p-over": D("0.1"), "p-win": D("0.1")}  # p-none has no stop
    with (
        patch.object(strategy_net_r, "_load_stops", AsyncMock(return_value=stops)),
        patch.object(strategy_net_r, "_load_decisions", AsyncMock(return_value={})),
    ):
        await analysis._flag_round_rows(report)
    assert "round_plan_inputs" not in report
    by_exit = {r["exit_price"]: r for r in report["round_rows"]}
    assert by_exit[79.0]["loss_exceeds_plan"] is True
    assert by_exit[79.0]["loss_plan_ratio"] == "2.1"
    assert by_exit[110.0]["loss_exceeds_plan"] is False
    assert by_exit[50.0]["loss_exceeds_plan"] is None
    assert by_exit[50.0]["planned_stop_unknown"] is True


@pytest.mark.asyncio
async def test_a_failed_stop_read_marks_every_row_unknown_and_keeps_the_report():
    report = _report()
    with patch.object(
        strategy_net_r, "_load_stops", AsyncMock(side_effect=RuntimeError("down"))
    ):
        await analysis._flag_round_rows(report)
    assert len(report["round_rows"]) == 3
    assert all(r["planned_stop_unknown"] for r in report["round_rows"])
    assert not any(r["loss_exceeds_plan"] for r in report["round_rows"])
