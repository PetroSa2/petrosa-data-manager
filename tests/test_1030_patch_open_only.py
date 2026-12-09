"""petrosa-data-manager#1030: PATCH updates only open positions; closed or missing is 404."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

from data_manager.api.routes import trading_state as module
from data_manager.db.repositories.trading_state_repository import TradingStateRepository


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("PETROSA_TRADING_MYSQL_COPY_ENABLED", "true")
    database = AsyncMongoMockClient().d1030
    mongo = SimpleNamespace(db=database, _prepare_for_bson=lambda value: value)
    real = TradingStateRepository(None, mongo)
    monkeypatch.setattr(module, "_repo", lambda: real)
    monkeypatch.setattr(module, "_schedule_mysql_copy", lambda *args: None)
    return database


async def _seed(db, position_id, status):
    await db.positions.insert_one({"position_id": position_id, "status": status})


async def _version(db, position_id):
    row = await db.trading_state_mysql_sequences.find_one(
        {"_id": f"positions:{position_id}"}
    )
    return row["version"] if row else 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["open", "partially_closed"])
async def test_patch_open_position_updates_and_bumps_sequence(db, status):
    await _seed(db, "p1", status)
    result = await module.patch_position(
        "p1", module.TradingDocument(risk_order_id="o1")
    )
    assert result["risk_order_id"] == "o1"
    assert (await db.positions.find_one({"position_id": "p1"}))["risk_order_id"] == "o1"
    assert await _version(db, "p1") == 1


@pytest.mark.asyncio
async def test_patch_closed_position_is_404_and_changes_nothing(db):
    await _seed(db, "p1", "closed")
    with pytest.raises(HTTPException) as error:
        await module.patch_position(
            "p1", module.TradingDocument(risk_order_id="o1", status="open")
        )
    assert error.value.status_code == 404
    row = await db.positions.find_one({"position_id": "p1"})
    assert row["status"] == "closed"
    assert "risk_order_id" not in row
    assert await _version(db, "p1") == 0


@pytest.mark.asyncio
async def test_patch_missing_position_is_404_without_sequence(db):
    with pytest.raises(HTTPException) as error:
        await module.patch_position("nope", module.TradingDocument(risk_order_id="o1"))
    assert error.value.status_code == 404
    assert await _version(db, "nope") == 0
    assert await db.positions.count_documents({}) == 0


@pytest.mark.asyncio
async def test_patch_can_close_an_open_position(db):
    await _seed(db, "p1", "open")
    await module.patch_position("p1", module.TradingDocument(status="closed"))
    with pytest.raises(HTTPException):
        await module.patch_position("p1", module.TradingDocument(pnl=1.0))


@pytest.mark.asyncio
async def test_patch_stale_write_on_open_position_is_409(db):
    await _seed(db, "p1", "open")
    await db.positions.update_one(
        {"position_id": "p1"}, {"$set": {"_mysql_copy_version": 99}}
    )
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", module.TradingDocument(risk_order_id="o1"))
    assert error.value.status_code == 409
