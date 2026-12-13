"""Pending-write age gauge (petrosa_k8s#1675)."""

from __future__ import annotations

import asyncio
import types
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

import constants
from data_manager.main import DataManagerApp
from data_manager.maintenance import pending_write_age_gauge as gauge

NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _reset():
    with gauge._state_lock:
        gauge._oldest_age_seconds = 0.0
        gauge._open_count = 0
        gauge._scrape_errors = 0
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

    assert await repo.oldest_open_created_at() == created
    assert await repo.open_count() == 2
    query = {"status": {"$in": ["pending", "claimed"]}}
    collection.find_one.assert_awaited_once_with(
        query, projection={"created_at": 1}, sort=[("created_at", ASCENDING)]
    )
    collection.count_documents.assert_awaited_once_with(query)

    collection.find_one.return_value = None
    assert await repo.oldest_open_created_at() is None
