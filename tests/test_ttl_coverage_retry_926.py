"""petrosa-data-manager#926: a failed startup index/TTL pass is retried, not skipped for good."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

import data_manager.main as main_module
from data_manager.main import DataManagerApp


class _Gauge:
    def __init__(self) -> None:
        self.values: list[tuple[int, dict]] = []

    def set(self, value, attributes):
        self.values.append((value, attributes))

    def last(self, component: str) -> int | None:
        for value, attributes in reversed(self.values):
            if attributes == {"component": component}:
                return value
        return None


@pytest.fixture
def app(monkeypatch):
    gauge = _Gauge()
    monkeypatch.setattr(main_module, "STARTUP_COMPONENT_UP", gauge)
    application = DataManagerApp()
    application.db_manager = MagicMock()
    application._ttl_coverage_retry_base_seconds = 0.01
    application._ttl_coverage_retry_max_seconds = 0.02
    application.gauge = gauge
    return application


@pytest.mark.asyncio
async def test_a_timeout_is_retried_until_the_pass_succeeds(app, caplog):
    app._ensure_mongodb_indexes = AsyncMock(
        side_effect=[TimeoutError("read timed out"), TimeoutError("again"), None]
    )

    with caplog.at_level(logging.WARNING):
        await app._ensure_mongodb_indexes_or_report()
        assert app.gauge.last("mongodb_ttl_coverage") == 0
        await asyncio.wait_for(app._ttl_coverage_retry_task, 2)

    assert app._ensure_mongodb_indexes.await_count == 3
    assert app.gauge.last("mongodb_ttl_coverage") == 1
    (startup,) = [r for r in caplog.records if "coverage failed" in r.getMessage()]
    assert startup.exc_info is not None  # the failing step is visible now
    retries = [r for r in caplog.records if "coverage retry" in r.getMessage()]
    assert len(retries) == 1 and retries[0].exc_info is not None


@pytest.mark.asyncio
async def test_shutdown_stops_the_retry_loop(app):
    app._ensure_mongodb_indexes = AsyncMock(side_effect=TimeoutError("down"))
    app._ttl_coverage_retry_base_seconds = 5  # waiting on the shutdown event

    await app._ensure_mongodb_indexes_or_report()
    task = app._ttl_coverage_retry_task
    app._shutdown_event.set()
    await asyncio.wait_for(task, 2)

    assert task.done() and not task.cancelled()
    assert app._ensure_mongodb_indexes.await_count == 1  # no retry after shutdown
    assert app.gauge.last("mongodb_ttl_coverage") == 0


@pytest.mark.asyncio
async def test_only_one_retry_task_runs_at_a_time(app):
    app._ensure_mongodb_indexes = AsyncMock(side_effect=TimeoutError("down"))
    app._ttl_coverage_retry_base_seconds = 5

    await app._ensure_mongodb_indexes_or_report()
    first = app._ttl_coverage_retry_task
    await app._ensure_mongodb_indexes_or_report()

    assert app._ttl_coverage_retry_task is first
    first.cancel()
    with pytest.raises(asyncio.CancelledError) as err:
        await first
    assert err.type is asyncio.CancelledError


@pytest.mark.asyncio
async def test_stop_cancels_a_pending_retry(app):
    app._ensure_mongodb_indexes = AsyncMock(side_effect=TimeoutError("down"))
    app._ttl_coverage_retry_base_seconds = 5
    await app._ensure_mongodb_indexes_or_report()
    task = app._ttl_coverage_retry_task
    app.db_manager = None  # keep stop() away from a real manager

    await app.stop()

    assert task.done()
    assert app._ttl_coverage_retry_task is None


@pytest.mark.asyncio
async def test_no_database_is_not_counted_as_success(app):
    """Review of #928: with db_manager gone, the retry waits instead of reporting success."""
    app._ensure_mongodb_indexes = AsyncMock(side_effect=TimeoutError("down"))
    await app._ensure_mongodb_indexes_or_report()
    task = app._ttl_coverage_retry_task
    app.db_manager = None
    await asyncio.sleep(0.1)  # several retry periods

    assert not task.done()
    assert app._ensure_mongodb_indexes.await_count == 1
    assert app.gauge.last("mongodb_ttl_coverage") == 0

    app.db_manager = MagicMock()
    app._ensure_mongodb_indexes = AsyncMock()
    await asyncio.wait_for(task, 2)
    assert app.gauge.last("mongodb_ttl_coverage") == 1
