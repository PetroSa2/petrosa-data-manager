"""trade_count is the round book's closed rounds, as CIO reads it, not the count of close events (#820)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import data_manager.api.app as api_module
from data_manager.api.app import create_app
from data_manager.api.routes import analysis, strategy_performance
from data_manager.services import strategy_stats_source
from data_manager.services.round_book import build_report
from data_manager.services.strategy_performance import (
    build_strategy_performance,
    closed_rounds_of,
    count_closed_rounds,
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


def _counts(rows, history=None, start=START, end=END):
    return count_closed_rounds(closed_rounds_of(rows, history), start=start, end=end)


def test_closed_round_counts_counts_rounds_in_window_only():
    before = [_fill("buy", 100, -300), _fill("sell", 90, -200)]
    assert _counts(FILLS + before) == {"S1": (1, 1)}


def test_a_round_closing_at_start_counts_and_at_end_does_not():
    at_start = [_fill("buy", 100, -5), _fill("sell", 110, 0)]
    at_end = [_fill("buy", 100, 1400), _fill("sell", 110, 1440)]
    assert _counts(at_start) == {"S1": (1, 1)}
    assert _counts(at_end) == {}


def test_synthetic_exit_round_matches_the_report_cio_reads():
    # An entry with no exit fill, closed by the exchange history: build_report (CIO) counts it as a round.
    rows = [dict(_fill("buy", 100, 1), position_side="LONG")]
    history = {
        "cut_over_ms": int(START.timestamp() * 1000),
        "snapshots": [
            {
                "as_of_ms": int((START + timedelta(minutes=5)).timestamp() * 1000),
                "rows": [
                    {
                        "symbol": "ETHUSDT",
                        "position_side": "LONG",
                        "quantity": 0.0,
                        "mark_price": 110.0,
                    }
                ],
            }
        ],
    }
    report = build_report(rows, now=END, exchange_history=history)
    assert report["strategies"]["S1"]["closed_rounds"] == 1
    assert _counts(rows, history) == {"S1": (1, 1)}
    assert _counts(rows) == {}


def test_trade_count_uses_closed_rounds_not_close_events():
    rows = FILLS + CLOSES
    report = build_strategy_performance(
        rows, start=START, end=END, closed_rounds=_counts(rows)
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
    monkeypatch.setattr(strategy_performance, "_rounds_cache", None)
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


def test_route_replays_once_per_fills_version(monkeypatch):
    monkeypatch.setattr(analysis, "_EXECUTION_EVENTS_CACHE", None)
    monkeypatch.setattr(analysis, "_EXECUTION_EVENTS_IN_FLIGHT", {})
    monkeypatch.setattr(strategy_performance, "_rounds_cache", None)
    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="netting")
    )
    calls = []

    def counting(rows, history=None):
        calls.append(1)
        return closed_rounds_of(rows, history)

    monkeypatch.setattr(strategy_performance, "closed_rounds_of", counting)
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.to_list = AsyncMock(return_value=FILLS + CLOSES)
    collection = MagicMock()
    collection.find.return_value = cursor
    mongodb = MagicMock()
    mongodb.db = {"execution_events": collection}
    api_module.db_manager = MagicMock(mongodb_adapter=mongodb)
    try:
        client = TestClient(create_app())
        params = {"from": START.isoformat(), "to": END.isoformat()}
        first = client.get("/api/v1/strategy/performance", params=params)
        second = client.get("/api/v1/strategy/performance", params=params)
        assert first.status_code == second.status_code == 200
        assert len(calls) == 1
    finally:
        api_module.db_manager = None


def test_route_answers_503_when_the_round_book_fails(monkeypatch):
    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="netting")
    )
    monkeypatch.setattr(
        strategy_performance,
        "_round_counts",
        AsyncMock(side_effect=RuntimeError("replay stuck")),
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
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail["source_errors"]["round_book"] == "replay stuck"
    finally:
        api_module.db_manager = None


@pytest.mark.asyncio
async def test_round_counts_reads_the_exchange_history_for_synthetic_exits(
    monkeypatch,
):
    from types import SimpleNamespace

    from data_manager.db.repositories import ledger_repository

    history = {
        "cut_over_ms": int(START.timestamp() * 1000),
        "snapshots": [
            {
                "as_of_ms": int((START + timedelta(minutes=5)).timestamp() * 1000),
                "rows": [
                    {
                        "symbol": "ETHUSDT",
                        "position_side": "LONG",
                        "quantity": 0.0,
                        "mark_price": 110.0,
                    }
                ],
            }
        ],
    }

    class FakeRepo:
        def __init__(self, mysql, mongodb):
            pass

        def round_exchange_history_with_version(self):
            return (1, 2, 1), history

    rows = [dict(_fill("buy", 100, 1), position_side="LONG")]
    monkeypatch.setattr(ledger_repository, "LedgerRepository", FakeRepo)
    monkeypatch.setattr(
        analysis, "_load_execution_events", AsyncMock(return_value=(rows, "f1"))
    )
    monkeypatch.setattr(strategy_performance, "_rounds_cache", None)
    mysql = SimpleNamespace(query_range=lambda *a, **k: [])
    api_module.db_manager = SimpleNamespace(
        mysql_adapter=mysql, mongodb_adapter=MagicMock()
    )
    try:
        counts = await strategy_performance._round_counts(MagicMock(), START, END)
    finally:
        api_module.db_manager = None
    assert counts == {"S1": (1, 1)}
