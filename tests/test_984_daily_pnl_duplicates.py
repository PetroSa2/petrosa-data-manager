"""petrosa-data-manager#984: one daily_pnl row per date; existing duplicates are merged before the unique index."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace

import pytest
from mongomock_motor import AsyncMongoMockClient

from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.db.repositories.trading_state_repository import (
    TradingStateConflictError,
    TradingStateRepository,
)


@pytest.fixture
def db():
    return AsyncMongoMockClient().d984


@pytest.fixture
def repo(db, monkeypatch):
    monkeypatch.setenv("PETROSA_TRADING_MYSQL_COPY_ENABLED", "true")
    mongo = SimpleNamespace(db=db, _prepare_for_bson=lambda value: value)
    return TradingStateRepository(None, mongo)


@pytest.mark.asyncio
async def test_second_write_updates_the_row(repo, db):
    await repo.put_daily_pnl("2025-10-20", {"daily_pnl": 1.0})
    result = await repo.put_daily_pnl("2025-10-20", {"daily_pnl": 2.5})
    assert result["daily_pnl"] == 2.5
    assert await db.daily_pnl.count_documents({"date": "2025-10-20"}) == 1


@pytest.mark.asyncio
async def test_concurrent_writers_leave_one_row(repo, db):
    results = await asyncio.gather(
        *[repo.put_daily_pnl("2025-10-20", {"daily_pnl": float(i)}) for i in range(5)],
        return_exceptions=True,
    )
    assert await db.daily_pnl.count_documents({"date": "2025-10-20"}) == 1
    assert all(isinstance(r, dict | TradingStateConflictError) for r in results)


@pytest.mark.asyncio
async def test_stale_write_does_not_insert_a_second_row(repo, db):
    """A newer version already on the row makes the guarded update match nothing; no upsert insert may follow."""
    await repo.put_daily_pnl("2025-10-20", {"daily_pnl": 1.0})
    await db.daily_pnl.update_one(
        {"date": "2025-10-20"}, {"$set": {"_mysql_copy_version": 99}}
    )
    with pytest.raises(TradingStateConflictError):
        await repo.put_daily_pnl("2025-10-20", {"daily_pnl": 3.0})
    rows = await db.daily_pnl.find({"date": "2025-10-20"}).to_list(None)
    assert len(rows) == 1
    assert rows[0]["daily_pnl"] == 1.0


@pytest.mark.asyncio
async def test_merge_keeps_latest_backs_up_and_warns(db, caplog):
    await db.daily_pnl.insert_many(
        [
            {"date": "2025-10-20", "daily_pnl": 1.0, "_mysql_copy_version": 1},
            {"date": "2025-10-20", "daily_pnl": 2.0, "_mysql_copy_version": 3},
            {"date": "2025-10-21", "daily_pnl": 5.0},
        ]
    )
    with caplog.at_level(logging.WARNING):
        removed = await MongoDBAdapter._merge_duplicate_daily_pnl(db.daily_pnl)
    assert removed == 1
    kept = await db.daily_pnl.find({"date": "2025-10-20"}).to_list(None)
    assert [r["daily_pnl"] for r in kept] == [2.0]
    backup = await db.daily_pnl_duplicates_backup.find({}).to_list(None)
    assert [r["daily_pnl"] for r in backup] == [1.0]
    assert isinstance(backup[0]["_ttl_inserted_at"], datetime)  # TTL stamp (#989)
    assert "kept=2.0 removed=1.0" in caplog.text
    assert await MongoDBAdapter._merge_duplicate_daily_pnl(db.daily_pnl) == 0


@pytest.mark.asyncio
async def test_merge_equal_values_does_not_warn(db, caplog):
    await db.daily_pnl.insert_many(
        [{"date": "d", "daily_pnl": 1.0}, {"date": "d", "daily_pnl": 1.0}]
    )
    with caplog.at_level(logging.WARNING):
        await MongoDBAdapter._merge_duplicate_daily_pnl(db.daily_pnl)
    assert "mismatch" not in caplog.text
    assert await db.daily_pnl.count_documents({}) == 1


class _RacingCollection:
    """Delegates to a real collection; after the first empty find_one, a racing writer inserts its row."""

    def __init__(self, real, racer):
        self._real, self._racer, self._raced = real, racer, False

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def find_one(self, *args, **kwargs):
        found = await self._real.find_one(*args, **kwargs)
        if found is None and not self._raced:
            self._raced = True
            await self._real.insert_one(dict(self._racer))
        return found


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("racer_version", "expected", "conflict"),
    [(99, 9.0, True), (0, 1.0, False)],
)
async def test_row_inserted_between_check_and_write_is_not_overwritten(
    repo, db, racer_version, expected, conflict
):
    await db.daily_pnl.create_index("date", unique=True)
    racer = {"date": "d", "daily_pnl": 9.0, "_mysql_copy_version": racer_version}
    real = db.daily_pnl
    repo._collection = lambda name: (
        _RacingCollection(real, racer) if name == "daily_pnl" else db[name]
    )
    if conflict:
        with pytest.raises(TradingStateConflictError):
            await repo.put_daily_pnl("d", {"daily_pnl": 1.0})
    else:
        await repo.put_daily_pnl("d", {"daily_pnl": 1.0})
    rows = await real.find({"date": "d"}).to_list(None)
    assert len(rows) == 1
    assert rows[0]["daily_pnl"] == (9.0 if conflict else 1.0)
