"""trade_count is the round book's closed rounds, as CIO reads it, not the count of close events (#820)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

import data_manager.api.app as api_module
from data_manager.api.app import create_app
from data_manager.api.routes import analysis
from data_manager.services import strategy_stats_source
from data_manager.services.strategy_performance import (
    build_strategy_performance,
    closed_round_counts,
)

START = datetime(2026, 10, 1, tzinfo=UTC)
END = datetime(2026, 10, 2, tzinfo=UTC)


def _fill(
    side: str, price: float, minutes: int, strategy: str = "S1"
) -> dict[str, Any]:
    return {
        "event_type": "filled",
        "strategy_id": strategy,
        "symbol": "ETHUSDT",
        "side": side,
        "fill_qty": 1,
        "fill_price": price,
        "fill_time": START + timedelta(minutes=minutes),
    }


def _close(pnl: float, minutes: int) -> dict[str, Any]:
    return {
        "event_type": "position_closed",
        "strategy_id": "S1",
        "pnl": pnl,
        "timestamp": START + timedelta(minutes=minutes),
    }


# One round (buy, sell) but three close events for it: the old count said 3.
FILLS = [_fill("buy", 100, 1), _fill("sell", 110, 5)]
CLOSES = [_close(4, 5), _close(3, 5), _close(3, 5)]


def test_closed_round_counts_counts_rounds_in_window_only():
    before = [_fill("buy", 100, -300), _fill("sell", 90, -200)]
    counts = closed_round_counts(FILLS + before, start=START, end=END)
    assert counts == {"S1": (1, 1)}


def test_trade_count_uses_closed_rounds_not_close_events():
    rows = FILLS + CLOSES
    report = build_strategy_performance(
        rows,
        start=START,
        end=END,
        closed_rounds=closed_round_counts(rows, start=START, end=END),
    )
    assert report[0]["trade_count"] == 1
    assert report[0]["win_rate"] == 1.0
    assert report[0]["realized_pnl_usd"] == 10.0


def test_strategy_without_closed_round_reports_zero():
    report = build_strategy_performance(CLOSES, start=START, end=END, closed_rounds={})
    assert report[0]["trade_count"] == 0
    assert report[0]["realized_pnl_usd"] == 10.0


def test_route_trade_count_matches_round_book(monkeypatch):
    # The shared fills cache is keyed by id(source): start from an empty one.
    monkeypatch.setattr(analysis, "_EXECUTION_EVENTS_CACHE", None)
    monkeypatch.setattr(analysis, "_EXECUTION_EVENTS_IN_FLIGHT", {})
    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="netting")
    )
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.to_list = AsyncMock(return_value=FILLS + CLOSES)
    collection = MagicMock()
    collection.find.return_value = cursor
    mongodb = MagicMock()
    mongodb.db = {"execution_events": collection}
    api_module.db_manager = MagicMock(mongodb_adapter=mongodb)
    try:
        response = TestClient(create_app()).get(
            "/api/v1/strategy/performance",
            params={"from": START.isoformat(), "to": END.isoformat()},
        )
        assert response.status_code == 200
        row = response.json()["strategies"][0]
        assert row["trade_count"] == 1
        assert row["realized_pnl_usd"] == 10.0
    finally:
        api_module.db_manager = None
