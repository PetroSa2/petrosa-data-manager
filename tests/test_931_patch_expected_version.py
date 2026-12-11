"""te#931: PATCH /positions/{id}?expected_version= is a compare-and-set; without it nothing changes."""

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

from data_manager.api.routes import trading_state as module
from data_manager.db.repositories.trading_state_repository import TradingStateRepository


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("PETROSA_TRADING_MYSQL_COPY_ENABLED", "true")
    database: Any = AsyncMongoMockClient().d931
    mongo: Any = SimpleNamespace(db=database, _prepare_for_bson=lambda value: value)
    real = TradingStateRepository(None, mongo)
    monkeypatch.setattr(module, "_repo", lambda: real)
    monkeypatch.setattr(module, "_schedule_mysql_copy", lambda *args: None)
    return database


async def _seed(db, status="open"):
    await db.positions.insert_one({"position_id": "p1", "status": status})


async def _row(db):
    return await db.positions.find_one({"position_id": "p1"})


def _doc(**fields):
    return module.TradingDocument(**fields)


@pytest.mark.asyncio
async def test_cas_applies_once_and_returns_new_version(db):
    await _seed(db)
    first = await module.patch_position("p1", _doc(risk_order_id="o1"), 0)
    assert first["version"] == 1
    assert (await _row(db))["risk_order_id"] == "o1"
    with pytest.raises(HTTPException) as error:  # the same replay again
        await module.patch_position("p1", _doc(risk_order_id="o2"), 0)
    assert error.value.status_code == 409
    assert (await _row(db))["risk_order_id"] == "o1"


@pytest.mark.asyncio
async def test_cas_chain_follows_the_version(db):
    await _seed(db)
    one = await module.patch_position("p1", _doc(pnl=1.0), 0)
    two = await module.patch_position("p1", _doc(pnl=2.0), one["version"])
    assert two["version"] == 2
    assert (await _row(db))["pnl"] == 2.0


@pytest.mark.asyncio
async def test_stale_version_is_409_and_leaves_sequence(db):
    await _seed(db)
    await module.patch_position("p1", _doc(pnl=1.0))  # plain patch: version 1
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", _doc(pnl=9.0), 0)
    assert error.value.status_code == 409
    assert (await _row(db))["pnl"] == 1.0
    sequence = await db.trading_state_mysql_sequences.find_one({"_id": "positions:p1"})
    assert sequence["version"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["closed", "missing"])
async def test_cas_on_closed_or_missing_is_404(db, status):
    if status == "closed":
        await _seed(db, "closed")
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", _doc(pnl=1.0), 0)
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_negative_expected_version_is_422(db):
    await _seed(db)
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", _doc(pnl=1.0), -1)
    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_without_expected_version_behaviour_is_unchanged(db):
    await _seed(db)
    result = await module.patch_position("p1", _doc(pnl=1.0))
    assert "version" not in result
    result = await module.patch_position("p1", _doc(pnl=2.0))
    assert (await _row(db))["pnl"] == 2.0


@pytest.mark.asyncio
async def test_get_with_version_matches_patch_response(db):
    await _seed(db)
    assert (await module.get_position("p1", include_version=True))["version"] == 0
    patched = await module.patch_position("p1", _doc(pnl=1.0), 0)
    got = await module.get_position("p1", include_version=True)
    assert got["version"] == patched["version"] == 1
    assert "version" not in await module.get_position("p1")


@pytest.mark.asyncio
async def test_patch_returns_the_version_it_set_not_a_later_writers(db, monkeypatch):
    await _seed(db)
    repo = module._repo()
    original = repo._collection

    class _Positions:
        def __init__(self, collection):
            self._c = collection

        def __getattr__(self, name):
            return getattr(self._c, name)

        async def update_one(self, *args, **kwargs):
            result = await self._c.update_one(*args, **kwargs)
            # a later writer lands right after our write
            await self._c.update_one(
                {"position_id": "p1"}, {"$set": {"_mysql_copy_version": 99}}
            )
            return result

    monkeypatch.setattr(
        repo,
        "_collection",
        lambda name: _Positions(original(name))
        if name == "positions"
        else original(name),
    )
    result = await module.patch_position("p1", _doc(pnl=1.0), 0)
    assert result["version"] == 1


@pytest.mark.asyncio
async def test_lagging_sequence_never_writes_a_lower_version(db):
    await _seed(db)
    await db.positions.update_one(
        {"position_id": "p1"}, {"$set": {"_mysql_copy_version": 5}}
    )
    await db.trading_state_mysql_sequences.insert_one(
        {"_id": "positions:p1", "version": 3}
    )  # the sequence lags the stored version
    with pytest.raises(HTTPException) as error:
        await module.patch_position("p1", _doc(pnl=1.0), 5)
    assert error.value.status_code == 409
    assert "pnl" not in await _row(db)
    assert (await _row(db))["_mysql_copy_version"] == 5


@pytest.mark.asyncio
async def test_get_with_version_is_one_read(db, monkeypatch):
    await _seed(db)
    reads = []
    repo = module._repo()
    original = repo._collection

    class _Positions:
        def __init__(self, collection):
            self._c = collection

        def __getattr__(self, name):
            return getattr(self._c, name)

        async def find_one(self, *args, **kwargs):
            reads.append(args)
            return await self._c.find_one(*args, **kwargs)

    monkeypatch.setattr(
        repo,
        "_collection",
        lambda name: _Positions(original(name))
        if name == "positions"
        else original(name),
    )
    got = await module.get_position("p1", include_version=True)
    assert got["version"] == 0
    assert len(reads) == 1
