"""dm#1067: warm Mongo pools on the API server only; readiness waits, then fails open."""

import asyncio
import time
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient

import constants
import data_manager.api.app as api_module
from data_manager.api.routes import health
from data_manager.db.database_manager import DatabaseManager
from data_manager.db.mongodb_adapter import MongoDBAdapter


@pytest.fixture(autouse=True)
def reset_cache():
    health._readiness_cache = None
    yield
    health._readiness_cache = None
    api_module.db_manager = None


def _connect(warm: bool) -> dict:
    kwargs: dict[str, Any] = {"warm_pools": True} if warm else {}
    adapter = MongoDBAdapter("mongodb://localhost:27017/x", **kwargs)
    with patch(
        "data_manager.db.mongodb_adapter.motor_asyncio.AsyncIOMotorClient"
    ) as client:
        adapter.connect()
    # calls in connect order: primary, analytics, lease, readiness
    return {"calls": client.call_args_list}


def test_min_pool_size_only_for_warm_adapter():
    calls = _connect(True)["calls"]
    assert calls[0].kwargs["minPoolSize"] == constants.MONGODB_PRIMARY_MIN_POOL_SIZE
    assert calls[2].kwargs["minPoolSize"] == constants.MONGODB_LEASE_MIN_POOL_SIZE
    assert "minPoolSize" not in calls[1].kwargs
    assert "minPoolSize" not in calls[3].kwargs


def test_no_min_pool_size_for_jobs():
    calls = _connect(False)["calls"]
    assert all("minPoolSize" not in c.kwargs for c in calls)


@pytest.mark.asyncio
async def test_adapter_warm_pools_pings_both_pools():
    adapter = MongoDBAdapter("mongodb://localhost:27017/x")
    primary, lease = Mock(), Mock()
    primary.command = AsyncMock(return_value={"ok": 1})
    lease.command = AsyncMock(return_value={"ok": 1})
    cast(Any, adapter).db = primary
    cast(Any, adapter).lease_db = lease
    await adapter.warm_pools(4, 5)
    assert primary.command.await_count == 4
    assert lease.command.await_count == 4


@pytest.mark.asyncio
async def test_warm_loop_retries_then_sets_flag(monkeypatch):
    monkeypatch.setattr("data_manager.db.database_manager.asyncio.sleep", AsyncMock())
    manager = DatabaseManager(warm_pools=True)
    manager.mongodb_adapter = Mock()
    manager.mongodb_adapter.warm_pools = AsyncMock(side_effect=[TimeoutError(), None])
    await manager._warm_pools_loop()
    assert manager.pools_warm is True
    assert manager.mongodb_adapter.warm_pools.await_count == 2


@pytest.mark.asyncio
async def test_shutdown_cancels_warmup_task():
    manager = DatabaseManager(warm_pools=True)
    manager._warmup_task = asyncio.create_task(asyncio.sleep(3600))
    await manager.shutdown()
    assert manager._warmup_task is None


def test_warmup_state_transitions(monkeypatch):
    manager = DatabaseManager()
    assert manager.warmup_state() == "off"
    manager = DatabaseManager(warm_pools=True)
    manager._warmup_started_at = time.monotonic()
    assert manager.warmup_state() == "warming"
    manager._warmup_started_at = time.monotonic() - 61
    assert manager.warmup_state() == "timed_out"
    manager.pools_warm = True
    assert manager.warmup_state() == "warm"


def _client(state: str) -> TestClient:
    mongo = Mock()
    mongo.readiness_db = Mock()
    mongo.readiness_db.command = AsyncMock(return_value={"ok": 1})
    manager = Mock()
    manager.mongodb_adapter = mongo
    manager.mysql_adapter = Mock()
    manager.mysql_adapter.is_connected = Mock(return_value=True)
    manager.warmup_state = Mock(return_value=state)
    api_module.db_manager = manager
    return TestClient(api_module.create_app())


def test_readiness_503_while_warming():
    response = _client("warming").get("/health/readiness")
    assert response.status_code == 503
    assert response.json()["components"]["mongo_pools"] == "warming"


def test_readiness_fails_open_after_timeout():
    response = _client("timed_out").get("/health/readiness")
    assert response.status_code == 200
    assert response.json()["components"]["mongo_pools"] == "cold"


def test_readiness_ok_when_warm():
    assert _client("warm").get("/health/readiness").status_code == 200
