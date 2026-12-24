"""petrosa-data-manager#1122: PUT /positions/{id} updates an existing row and never creates one."""

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from mongomock_motor import AsyncMongoMockClient

from data_manager.api.routes import trading_state as module
from data_manager.db.repositories.trading_state_repository import TradingStateRepository

IDENTITY = {"strategy_id": "s1", "decision_id": "d1"}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("PETROSA_TRADING_MYSQL_COPY_ENABLED", "true")
    database: Any = AsyncMongoMockClient().put_missing
    mongo: Any = SimpleNamespace(db=database, _prepare_for_bson=lambda value: value)
    repo = TradingStateRepository(None, mongo)
    copies: list[bool] = []
    monkeypatch.setattr(module, "_repo", lambda: repo)
    monkeypatch.setattr(module, "_schedule_mysql_copy", lambda: copies.append(True))
    app = FastAPI()
    app.include_router(module.router)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    return SimpleNamespace(db=database, repo=repo, http=client, copies=copies)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [IDENTITY, {"position_id": "typo", "status": "open"}, {}]
)
async def test_put_on_missing_id_is_404_and_writes_nothing(env, body):
    response = await env.http.put("/api/v1/trading/positions/typo", json=body)

    assert response.status_code == 404
    assert await env.db.positions.count_documents({}) == 0
    assert await env.db.trading_state_mysql_sequences.count_documents({}) == 0
    assert env.copies == []


@pytest.mark.asyncio
async def test_put_does_not_recreate_a_row_removed_after_the_read(env, monkeypatch):
    async def stale_read(position_id):
        return {"position_id": position_id, "status": "open"}

    monkeypatch.setattr(env.repo, "get_position", stale_read)
    response = await env.http.put("/api/v1/trading/positions/p1", json=IDENTITY)

    assert response.status_code == 409
    assert await env.db.positions.count_documents({}) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["open", "partially_closed", "closed"])
async def test_put_on_existing_row_sets_only_the_given_fields(env, status):
    await env.repo.create_position(
        {"position_id": "p1", "status": status, "strategy_id": "unknown", "pnl": -1.5}
    )
    response = await env.http.put("/api/v1/trading/positions/p1", json=IDENTITY)

    assert response.status_code == 200
    assert response.json() == {**IDENTITY, "position_id": "p1"}
    assert await env.repo.get_position("p1") == {
        "position_id": "p1",
        "status": status,
        "pnl": -1.5,
        **IDENTITY,
    }
    assert env.copies == [True]
