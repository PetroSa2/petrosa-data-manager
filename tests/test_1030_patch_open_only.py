"""petrosa-data-manager#1030: PATCH updates only open positions; closed or missing is 404."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient
from pymongo.errors import DuplicateKeyError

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
async def test_close_fill_moves_partially_closed_to_closed(db):
    """tradeengine's close-fill PATCH on a partially_closed row must not 404."""
    await _seed(db, "p1", "partially_closed")
    await module.patch_position(
        "p1", module.TradingDocument(status="closed", exit_price=2.0)
    )
    row = await db.positions.find_one({"position_id": "p1"})
    assert row["status"] == "closed"
    assert row["exit_price"] == 2.0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["closed", "superseded"])
async def test_patch_not_open_position_is_404_and_changes_nothing(db, status):
    await _seed(db, "p1", status)
    with pytest.raises(HTTPException) as error:
        await module.patch_position(
            "p1", module.TradingDocument(risk_order_id="o1", status="open")
        )
    assert error.value.status_code == 404
    row = await db.positions.find_one({"position_id": "p1"})
    assert row["status"] == status
    assert "risk_order_id" not in row
    assert await db.trading_state_mysql_sequences.count_documents({}) == 0


@pytest.mark.asyncio
async def test_patch_missing_position_is_404_without_sequence(db):
    with pytest.raises(HTTPException) as error:
        await module.patch_position("nope", module.TradingDocument(risk_order_id="o1"))
    assert error.value.status_code == 404
    assert await db.trading_state_mysql_sequences.count_documents({}) == 0
    assert await db.positions.count_documents({}) == 0


@pytest.mark.asyncio
async def test_patch_can_close_an_open_position(db):
    await _seed(db, "p1", "open")
    await module.patch_position("p1", module.TradingDocument(status="closed"))
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", module.TradingDocument(pnl=1.0))
    assert error.value.status_code == 404
    assert await _version(db, "p1") == 1


@pytest.mark.asyncio
async def test_patch_stale_write_on_open_position_is_409(db):
    await _seed(db, "p1", "open")
    await db.positions.update_one(
        {"position_id": "p1"}, {"$set": {"_mysql_copy_version": 99}}
    )
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", module.TradingDocument(risk_order_id="o1"))
    assert error.value.status_code == 409


class _Positions:
    """The positions collection with update_one swapped; everything else passes through."""

    def __init__(self, collection, update_one):
        self._collection = collection
        self.update_one = update_one

    def __getattr__(self, name):
        return getattr(self._collection, name)


def _replace_positions_update(monkeypatch, update_one):
    repo = module._repo()
    original = repo._collection

    def collection(name):
        found = original(name)
        return _Positions(found, update_one) if name == "positions" else found

    monkeypatch.setattr(repo, "_collection", collection)


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", [0, 3])
async def test_close_racing_in_returns_404_and_leaves_sequence(db, monkeypatch, prior):
    """A close lands after the sequence bump but before the guarded update."""
    await _seed(db, "p1", "open")
    if prior:
        await db.trading_state_mysql_sequences.insert_one(
            {"_id": "positions:p1", "version": prior}
        )
    real_update_one = db.positions.update_one

    async def close_first(query, update, **kwargs):
        await real_update_one({"position_id": "p1"}, {"$set": {"status": "closed"}})
        return await real_update_one(query, update, **kwargs)

    _replace_positions_update(monkeypatch, close_first)
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", module.TradingDocument(pnl=1.0))
    assert error.value.status_code == 404
    assert await _version(db, "p1") == prior
    assert "pnl" not in await db.positions.find_one({"position_id": "p1"})


@pytest.mark.asyncio
async def test_newer_bump_is_not_undone(db, monkeypatch):
    """Another writer bumped after us: our undo must not take back its version."""
    await _seed(db, "p1", "closed")
    real_update_one = db.positions.update_one

    async def bump_then_update(query, update, **kwargs):
        await db.trading_state_mysql_sequences.update_one(
            {"_id": "positions:p1"}, {"$inc": {"version": 1}}
        )
        return await real_update_one(query, update, **kwargs)

    _replace_positions_update(monkeypatch, bump_then_update)
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", module.TradingDocument(pnl=1.0))
    assert error.value.status_code == 404
    assert await _version(db, "p1") == 2


@pytest.mark.asyncio
async def test_duplicate_key_on_update_is_409_and_undoes_sequence(db, monkeypatch):
    await _seed(db, "p1", "open")

    async def duplicate(*args, **kwargs):
        raise DuplicateKeyError("dup")

    _replace_positions_update(monkeypatch, duplicate)
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", module.TradingDocument(pnl=1.0))
    assert error.value.status_code == 409
    assert await db.trading_state_mysql_sequences.count_documents({}) == 0


@pytest.mark.asyncio
async def test_patch_without_mysql_copy_has_no_sequence(db, monkeypatch):
    monkeypatch.setenv("PETROSA_TRADING_MYSQL_COPY_ENABLED", "false")
    await _seed(db, "p1", "closed")
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", module.TradingDocument(pnl=1.0))
    assert error.value.status_code == 404
    assert await db.trading_state_mysql_sequences.count_documents({}) == 0
