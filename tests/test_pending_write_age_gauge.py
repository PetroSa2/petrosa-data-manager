"""Pending-write age gauge (petrosa_k8s#1675)."""

from __future__ import annotations

import asyncio
import time
import types
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import constants
from data_manager.db.repositories.pending_write_repository import (
    MAX_ATTEMPTS,
    open_filter,
)
from data_manager.main import DataManagerApp
from data_manager.maintenance import pending_write_age_gauge as gauge

NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _reset():
    with gauge._state_lock:
        gauge._oldest_age_seconds = 0.0
        gauge._open_count = 0
        gauge._scrape_errors = 0
        gauge._last_success_monotonic = time.monotonic()
    yield


def _repo(oldest, count=1):
    return types.SimpleNamespace(
        oldest_open_created_at=AsyncMock(return_value=oldest),
        open_count=AsyncMock(return_value=count),
    )


def _value(callback):
    return next(iter(callback(None))).value


@pytest.mark.asyncio
async def test_age_from_fixed_clock():
    repo = _repo(NOW - timedelta(seconds=700), count=3)
    age = await gauge.refresh_pending_write_age(repo, now=lambda: NOW)
    assert age == 700.0
    assert _value(gauge._observe_oldest_age) == 700.0
    assert _value(gauge._observe_open_count) == 3


@pytest.mark.asyncio
async def test_naive_datetime_is_treated_as_utc():
    repo = _repo((NOW - timedelta(seconds=5)).replace(tzinfo=None))
    assert await gauge.refresh_pending_write_age(repo, now=lambda: NOW) == 5.0


@pytest.mark.asyncio
async def test_empty_gives_zero():
    await gauge.refresh_pending_write_age(
        _repo(NOW - timedelta(seconds=9)), now=lambda: NOW
    )
    await gauge.refresh_pending_write_age(_repo(None, count=0), now=lambda: NOW)
    assert _value(gauge._observe_oldest_age) == 0.0
    assert _value(gauge._observe_open_count) == 0


@pytest.mark.asyncio
async def test_error_keeps_last_value_and_counts():
    await gauge.refresh_pending_write_age(
        _repo(NOW - timedelta(seconds=42)), now=lambda: NOW
    )
    bad = types.SimpleNamespace(
        oldest_open_created_at=AsyncMock(side_effect=RuntimeError("mongo down")),
        open_count=AsyncMock(return_value=0),
    )
    assert await gauge.refresh_pending_write_age(bad, now=lambda: NOW) is None
    assert _value(gauge._observe_oldest_age) == 42.0
    assert _value(gauge._observe_scrape_errors) == 1


@pytest.mark.asyncio
async def test_main_loop_starts_only_on_api_server(monkeypatch):
    app = DataManagerApp()
    monkeypatch.setattr(constants, "ENABLE_API", False)
    app._start_pending_write_age_loop()
    assert app.pending_write_age_task is None

    monkeypatch.setattr(constants, "ENABLE_API", True)
    app._start_pending_write_age_loop()
    task = app.pending_write_age_task
    app._start_pending_write_age_loop()
    assert task is not None and app.pending_write_age_task is task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_main_loop_refreshes_with_adapter(monkeypatch):
    app = DataManagerApp()
    manager: Any = types.SimpleNamespace(mongodb_adapter=object(), mysql_adapter=None)
    app.db_manager = manager
    refresh = AsyncMock()
    monkeypatch.setattr(gauge, "refresh_pending_write_age", refresh)

    async def _stop(_seconds):
        app._shutdown_event.set()

    monkeypatch.setattr("data_manager.main.asyncio.sleep", _stop)
    await app._run_pending_write_age_loop()
    refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_repository_queries_open_rows_oldest_first():
    from pymongo import ASCENDING

    from data_manager.db.repositories.pending_write_repository import (
        PendingWriteRepository,
    )

    created = NOW - timedelta(seconds=3)
    collection = types.SimpleNamespace(
        find_one=AsyncMock(return_value={"created_at": created}),
        count_documents=AsyncMock(return_value=2),
    )
    adapter: Any = types.SimpleNamespace(db={"pending_writes": collection})
    repo = PendingWriteRepository(None, adapter)

    assert await repo.oldest_open_created_at(NOW) == created
    assert await repo.open_count(NOW) == 2
    query = open_filter(NOW)
    collection.find_one.assert_awaited_once_with(
        query, projection={"created_at": 1}, sort=[("created_at", ASCENDING)]
    )
    collection.count_documents.assert_awaited_once_with(query)

    collection.find_one.return_value = None
    assert await repo.oldest_open_created_at(NOW) is None


@pytest.mark.asyncio
async def test_open_definition_matches_open_counts_for_an_exhausted_expired_row():
    now = datetime.now(UTC).replace(microsecond=0)  # open_counts reads the real clock
    from mongomock_motor import AsyncMongoMockClient

    from data_manager.db.repositories.pending_write_repository import (
        PendingWriteRepository,
    )

    db: Any = AsyncMongoMockClient()["dm"]
    adapter: Any = types.SimpleNamespace(db=db)
    repo = PendingWriteRepository(None, adapter)
    rows = db["pending_writes"]
    old = now - timedelta(hours=2)
    await rows.insert_many(
        [
            # parked by the next claim, so not stuck: must not count
            {
                "idempotency_key": "a",
                "position_id": "p1",
                "status": "claimed",
                "attempts": MAX_ATTEMPTS,
                "lease_expires_at": now - timedelta(seconds=1),
                "created_at": old,
            },
            {
                "idempotency_key": "b",
                "position_id": "p2",
                "status": "claimed",
                "attempts": MAX_ATTEMPTS,
                "lease_expires_at": now + timedelta(seconds=30),
                "created_at": old + timedelta(minutes=10),
            },
            {
                "idempotency_key": "c",
                "position_id": "p3",
                "status": "pending",
                "attempts": 0,
                "created_at": old + timedelta(minutes=20),
            },
            {
                "idempotency_key": "d",
                "position_id": "p4",
                "status": "acked",
                "attempts": 1,
                "created_at": old - timedelta(hours=1),
            },
        ]
    )
    assert await repo.open_count(now) == 2
    oldest = await repo.oldest_open_created_at(now)
    assert oldest is not None
    assert oldest.replace(tzinfo=UTC) == old + timedelta(minutes=10)
    positions, _ = await repo.open_counts(10)
    assert sum(positions.values()) == await repo.open_count(now)


@pytest.mark.parametrize(
    "callback",
    [
        gauge._observe_oldest_age,
        gauge._observe_open_count,
        gauge._observe_scrape_errors,
        gauge._observe_last_success_age,
    ],
)
def test_callbacks_never_raise_and_return_no_observations_on_failure(callback):
    class _Broken:
        def __enter__(self):
            raise RuntimeError("boom")

        def __exit__(self, *exc):
            return False

    with patch.object(gauge, "_state_lock", _Broken()):
        assert list(callback(None)) == []


@pytest.mark.asyncio
async def test_reader_exports_the_four_metrics_with_the_right_values(monkeypatch):
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    await gauge.refresh_pending_write_age(
        _repo(NOW - timedelta(seconds=700), count=3), now=lambda: NOW
    )
    bad = types.SimpleNamespace(
        oldest_open_created_at=AsyncMock(side_effect=RuntimeError("x")),
        open_count=AsyncMock(return_value=0),
    )
    await gauge.refresh_pending_write_age(bad, now=lambda: NOW)
    fake_clock = types.SimpleNamespace(
        monotonic=lambda: gauge._last_success_monotonic + 90
    )
    monkeypatch.setattr(gauge, "time", fake_clock)

    monkeypatch.setenv(
        "OTEL_SDK_DISABLED", "false"
    )  # tests/conftest.py disables the SDK
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    gauge.create_instruments(provider.get_meter("test"))
    data = reader.get_metrics_data()
    assert data is not None
    exported = {
        metric.name: cast(Any, metric.data).data_points[0].value
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    assert exported == {
        "data_manager_pending_writes_oldest_age_seconds": 700.0,
        "data_manager_pending_writes_open": 3,
        "data_manager_pending_writes_age_scrape_errors_total": 1,
        "data_manager_pending_writes_last_success_age_seconds": 90.0,
    }


class _Clock:
    """Fake time module: ``monotonic`` returns ``t``."""

    def __init__(self, t: float) -> None:
        self.t = t

    def monotonic(self) -> float:
        return self.t


def _failing_repo():
    return types.SimpleNamespace(
        oldest_open_created_at=AsyncMock(side_effect=RuntimeError("x")),
        open_count=AsyncMock(return_value=0),
    )


@pytest.mark.asyncio
async def test_last_success_age_only_moves_on_success(monkeypatch):
    clock = _Clock(1000.0)
    monkeypatch.setattr(gauge, "time", clock)
    await gauge.refresh_pending_write_age(_repo(None, count=0), now=lambda: NOW)
    assert _value(gauge._observe_last_success_age) == 0.0

    clock.t = 1100.0
    await gauge.refresh_pending_write_age(_failing_repo(), now=lambda: NOW)
    assert _value(gauge._observe_last_success_age) == 100.0  # a failure must not stamp

    await gauge.refresh_pending_write_age(_repo(None, count=0), now=lambda: NOW)
    assert _value(gauge._observe_last_success_age) == 0.0


def test_last_success_age_is_clamped_at_zero(monkeypatch):
    monkeypatch.setattr(gauge, "_last_success_monotonic", 500.0)
    monkeypatch.setattr(gauge, "time", _Clock(400.0))
    assert _value(gauge._observe_last_success_age) == 0.0


@pytest.mark.asyncio
async def test_future_created_at_is_clamped_to_zero_age():
    repo = _repo(NOW + timedelta(seconds=30))
    assert await gauge.refresh_pending_write_age(repo, now=lambda: NOW) == 0.0


@pytest.mark.asyncio
async def test_non_datetime_created_at_is_a_scrape_error_not_a_raise():
    repo = _repo("not-a-date")
    assert await gauge.refresh_pending_write_age(repo, now=lambda: NOW) is None
    assert _value(gauge._observe_scrape_errors) == 1
    assert _value(gauge._observe_oldest_age) == 0.0


@pytest.mark.asyncio
async def test_main_loop_survives_a_refresh_failure_and_waits_without_adapter(
    monkeypatch,
):
    app: Any = DataManagerApp()
    sleeps = []

    async def _sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            app.db_manager = types.SimpleNamespace(
                mongodb_adapter=object(), mysql_adapter=None
            )
        else:
            app._shutdown_event.set()

    refresh = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(gauge, "refresh_pending_write_age", refresh)
    monkeypatch.setattr("data_manager.main.asyncio.sleep", _sleep)
    await app._run_pending_write_age_loop()
    assert (
        len(sleeps) == 2
    )  # no adapter on the first pass, a failed refresh on the second
    refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_main_loop_stops_when_cancelled_in_sleep(monkeypatch):
    app: Any = DataManagerApp()

    async def _cancel(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr("data_manager.main.asyncio.sleep", _cancel)
    await app._run_pending_write_age_loop()


@pytest.mark.asyncio
async def test_start_starts_the_task_and_stop_cancels_it():
    app: Any = DataManagerApp()
    app._shutdown_event.set()
    app._start_loop_lag_monitor = MagicMock()
    app._check_schema_migrations = AsyncMock()
    app._ensure_mongodb_indexes = AsyncMock()
    app._start_mysql_server_status_collector = MagicMock()
    app._wire_route_publishers = MagicMock()
    app._run_api_server = AsyncMock()
    app._run_auditor = AsyncMock()
    app._run_analytics = AsyncMock()
    app._run_drawdown_scheduler = AsyncMock()
    app._run_candle_warmup_scheduler = AsyncMock()
    app._run_ledger_tieout_scheduler = AsyncMock()
    app._run_mongo_data_size_loop = AsyncMock()

    async def age_loop():
        await asyncio.Event().wait()

    app._run_pending_write_age_loop = age_loop
    manager = MagicMock()
    manager.initialize = AsyncMock()
    manager.shutdown = AsyncMock()
    manager.mongodb_adapter = None
    manager.mysql_adapter = None
    market_consumer = MagicMock()
    market_consumer.start = AsyncMock(return_value=False)
    market_consumer.stop = AsyncMock()

    async def idle(*args, **kwargs):
        await app._shutdown_event.wait()

    flags = [
        "ENABLE_REPORT_PRECOMPUTE",
        "ENABLE_BACKFILLER",
        "ENABLE_INTENT_CONSUMER",
        "ENABLE_DECISION_CONSUMER",
        "ENABLE_ALERT_DISPATCHER",
        "ENABLE_EXECUTION_EVENTS_CONSUMER",
        "ENABLE_EXECUTION_EVALUATOR",
        "ENABLE_AUDIT_EVALUATOR",
        "ENABLE_PNL_CONSUMER",
        "ENABLE_MONGO_DATA_SIZE_GAUGE",
    ]
    with (
        patch("data_manager.main.DatabaseManager", return_value=manager),
        patch("data_manager.main.MarketDataConsumer", return_value=market_consumer),
        patch("data_manager.main.start_http_server"),
        patch("data_manager.main.constants.ENABLE_API", True),
        patch("data_manager.maintenance.klines_mysql_freshness.freshness_loop", idle),
        patch("data_manager.maintenance.klines_completeness.completeness_loop", idle),
        patch(
            "data_manager.maintenance.klines_daily_gaps.daily_completeness_loop", idle
        ),
        patch("data_manager.auditor.gap_detector.GapDetector"),
    ):
        for flag in flags:
            patch(f"data_manager.main.constants.{flag}", False).start()
        try:
            await app.start()
            task = app.pending_write_age_task
            assert task is not None and not task.done()
            await app.stop()
        finally:
            patch.stopall()
    assert task.cancelled()
    assert app.pending_write_age_task is None
