"""Tests for the historical strategy performance endpoint."""

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import data_manager.api.app as api_module
from data_manager.api.app import create_app
from data_manager.api.routes import strategy_performance
from data_manager.services import strategy_stats_source
from data_manager.services.strategy_performance import build_strategy_performance


def test_strategy_performance_aggregates_close_events():
    start = datetime(2026, 10, 1, tzinfo=UTC)
    end = datetime(2026, 10, 2, tzinfo=UTC)
    rows: list[dict[str, Any]] = [
        {
            "event_type": "filled",
            "strategy_id": "S1",
            "symbol": "BTCUSDT",
            "side": "buy",
            "fill_qty": 1,
            "fill_price": 100,
            "fill_time": datetime(2026, 10, 1, 1, tzinfo=UTC),
        },
        {
            "event_type": "filled",
            "strategy_id": "S1",
            "symbol": "BTCUSDT",
            "side": "sell",
            "fill_qty": 1,
            "fill_price": 110,
            "fill_time": datetime(2026, 10, 1, 2, tzinfo=UTC),
        },
        {
            "event_type": "position_closed",
            "strategy_id": "S1",
            "pnl": 12.5,
            "net_r": 1.25,
        },
        {
            "event_type": "unattributed_exchange_close",
            "strategy_id": "S1",
            "pnl": -2.5,
            "net_r": -0.25,
        },
    ]
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.to_list = AsyncMock(return_value=rows)
    collection = MagicMock()
    collection.find.return_value = cursor
    mongodb = MagicMock()
    mongodb.db = {"execution_events": collection}
    api_module.db_manager = MagicMock(mongodb_adapter=mongodb)
    try:
        client = TestClient(create_app())
        response = client.get(
            "/api/v1/strategy/performance",
            params={"from": start.isoformat(), "to": end.isoformat()},
        )
        assert response.status_code == 200
        row = response.json()["strategies"][0]
        assert row["strategy_id"] == "S1"
        assert row["realized_pnl_usd"] == 10.0
        assert row["win_rate"] == 1.0
        assert row["trade_count"] == 1
        assert row["net_r_total"] == 1.0
        assert response.json()["source"] == "execution_events"
    finally:
        api_module.db_manager = None


def test_strategy_performance_replays_fill_only_history():
    rows = [
        {
            "event_type": "filled",
            "strategy_id": "S1",
            "symbol": "BTCUSDT",
            "side": "buy",
            "fill_qty": 1,
            "price": 100,
            "timestamp": datetime(2026, 10, 1, tzinfo=UTC),
        },
        {
            "event_type": "partial_fill",
            "strategy_id": "S1",
            "symbol": "BTCUSDT",
            "side": "sell",
            "fill_qty": 1,
            "price": 110,
            "timestamp": datetime(2026, 10, 1, 1, tzinfo=UTC),
        },
    ]
    report = build_strategy_performance(
        rows,
        start=datetime(2026, 10, 1, tzinfo=UTC),
        end=datetime(2026, 10, 2, tzinfo=UTC),
    )
    assert report[0]["realized_pnl_usd"] == 10
    assert report[0]["trade_count"] == 1
    assert report[0]["win_rate"] == 1


def test_strategy_performance_rejects_invalid_window():
    api_module.db_manager = MagicMock()
    try:
        client = TestClient(create_app())
        response = client.get(
            "/api/v1/strategy/performance",
            params={"from": "2026-10-02T00:00:00Z", "to": "2026-10-01T00:00:00Z"},
        )
        assert response.status_code == 422
    finally:
        api_module.db_manager = None


def test_strategy_performance_ground_truth_uses_snapshot(monkeypatch):
    snapshot = {
        "computed_at": datetime(2026, 10, 1, tzinfo=UTC),
        "strategies": {
            "S1": {
                "performance": {
                    "realized_pnl": 4.0,
                    "unrealized_pnl": 1.0,
                    "commission": 0.2,
                    "net_pnl": 4.8,
                    "win_rate": 1.0,
                },
                "rounds": {"closed_rounds": 1, "open_rounds": 0},
            }
        },
        "reconciliation": {"gap": 0.0},
    }
    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="ground_truth")
    )
    store = MagicMock()
    store.latest = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(
        strategy_performance, "StrategyStatsSnapshotStore", lambda _: store
    )
    api_module.db_manager = MagicMock(mongodb_adapter=MagicMock())
    try:
        result = asyncio.run(
            strategy_performance.get_strategy_performance(
                datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC)
            )
        )
    finally:
        api_module.db_manager = None
    assert result["source"] == "data-manager-exchange-ground-truth"
    assert result["strategies"][0]["fees_usd"] == 0.2
    assert result["requested_window"]["from"].startswith("2026-10-01")
    assert result["strategies"][0]["funding_usd"] is None


def test_strategy_performance_serves_last_snapshot_when_read_times_out(monkeypatch):
    snapshot = {
        "computed_at": datetime.now(UTC),
        "strategies": {},
        "reconciliation": {"gap": 0.0},
    }
    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="ground_truth")
    )
    store = MagicMock()
    store.latest = AsyncMock(side_effect=[snapshot, TimeoutError()])
    monkeypatch.setattr(
        strategy_performance, "StrategyStatsSnapshotStore", lambda _: store
    )
    monkeypatch.setattr(strategy_performance, "_last_snapshot", None)
    monkeypatch.setattr(strategy_performance, "_last_snapshot_read_at", None)
    api_module.db_manager = MagicMock(mongodb_adapter=MagicMock())
    window = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC))
    try:
        first = asyncio.run(strategy_performance.get_strategy_performance(*window))
        # Expire the short cache so the second request reads (and times out).
        monkeypatch.setattr(strategy_performance, "_last_snapshot_read_at", 0.0)
        second = asyncio.run(strategy_performance.get_strategy_performance(*window))
    finally:
        api_module.db_manager = None
    assert second["source"] == first["source"] == "data-manager-exchange-ground-truth"
    assert first["snapshot_read"] == "ok"
    assert first["snapshot_read_failed"] is False
    assert second["snapshot_read"] == "last_good_after_read_failure"
    assert second["snapshot_read_failed"] is True


def test_strategy_performance_second_request_uses_cache_not_mongo(monkeypatch):
    snapshot = {
        "computed_at": datetime.now(UTC),
        "strategies": {},
        "reconciliation": {"gap": 0.0},
    }
    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="ground_truth")
    )
    store = MagicMock()
    store.latest = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(
        strategy_performance, "StrategyStatsSnapshotStore", lambda _: store
    )
    monkeypatch.setattr(strategy_performance, "_last_snapshot", None)
    monkeypatch.setattr(strategy_performance, "_last_snapshot_read_at", None)
    api_module.db_manager = MagicMock(mongodb_adapter=MagicMock())
    window = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC))
    try:
        asyncio.run(strategy_performance.get_strategy_performance(*window))
        second = asyncio.run(strategy_performance.get_strategy_performance(*window))
    finally:
        api_module.db_manager = None
    assert store.latest.await_count == 1
    assert second["snapshot_read"] == "cached"
    assert second["snapshot_read_failed"] is False


def test_strategy_performance_read_budget_covers_a_slow_snapshot(monkeypatch):
    snapshot = {
        "computed_at": datetime.now(UTC),
        "strategies": {},
        "reconciliation": {"gap": 0.0},
    }

    async def slow_latest():
        await asyncio.sleep(0.3)
        return snapshot

    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="ground_truth")
    )
    store = MagicMock()
    store.latest = slow_latest
    monkeypatch.setattr(
        strategy_performance, "StrategyStatsSnapshotStore", lambda _: store
    )
    monkeypatch.setattr(strategy_performance, "_SNAPSHOT_READ_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(strategy_performance, "_last_snapshot", None)
    monkeypatch.setattr(strategy_performance, "_last_snapshot_read_at", None)
    api_module.db_manager = MagicMock(mongodb_adapter=MagicMock())
    window = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC))
    try:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(strategy_performance.get_strategy_performance(*window))
    finally:
        api_module.db_manager = None
    assert exc.value.status_code == 503
    assert strategy_performance._SNAPSHOT_READ_TIMEOUT_SECONDS == 0.05


def test_strategy_performance_default_read_budget_is_three_seconds():
    assert strategy_performance._SNAPSHOT_READ_TIMEOUT_SECONDS == 3.0


def test_strategy_performance_stale_last_snapshot_returns_503(monkeypatch):
    stale = {
        "computed_at": datetime(2020, 1, 1, tzinfo=UTC),
        "strategies": {},
        "reconciliation": {"gap": 0.0},
    }
    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="ground_truth")
    )
    store = MagicMock()
    store.latest = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(
        strategy_performance, "StrategyStatsSnapshotStore", lambda _: store
    )
    monkeypatch.setattr(strategy_performance, "_last_snapshot", stale)
    api_module.db_manager = MagicMock(mongodb_adapter=MagicMock())
    window = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC))
    try:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(strategy_performance.get_strategy_performance(*window))
    finally:
        api_module.db_manager = None
    assert exc.value.status_code == 503


def test_strategy_performance_read_failure_without_cache_returns_503(monkeypatch):
    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="ground_truth")
    )
    store = MagicMock()
    store.latest = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(
        strategy_performance, "StrategyStatsSnapshotStore", lambda _: store
    )
    monkeypatch.setattr(strategy_performance, "_last_snapshot", None)
    api_module.db_manager = MagicMock(mongodb_adapter=MagicMock())
    window = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC))
    try:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(strategy_performance.get_strategy_performance(*window))
    finally:
        api_module.db_manager = None
    assert exc.value.status_code == 503


def test_strategy_performance_successful_read_updates_cache(monkeypatch):
    snapshot = {
        "computed_at": datetime.now(UTC),
        "strategies": {},
        "reconciliation": {"gap": 0.0},
    }
    monkeypatch.setattr(
        strategy_stats_source, "get_source", AsyncMock(return_value="ground_truth")
    )
    store = MagicMock()
    store.latest = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(
        strategy_performance, "StrategyStatsSnapshotStore", lambda _: store
    )
    monkeypatch.setattr(strategy_performance, "_last_snapshot", None)
    api_module.db_manager = MagicMock(mongodb_adapter=MagicMock())
    try:
        asyncio.run(
            strategy_performance.get_strategy_performance(
                datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC)
            )
        )
    finally:
        api_module.db_manager = None
    assert strategy_performance._last_snapshot is snapshot
