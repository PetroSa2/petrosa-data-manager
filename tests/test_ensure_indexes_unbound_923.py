"""petrosa-data-manager#923: a Mongo error before the TTL check must reach the TTL fallback."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo.errors import NetworkTimeout

from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.persistence_registry import ttl_policy_for_collection


@pytest.fixture
def adapter():
    a = MongoDBAdapter("mongodb://localhost:27017/test_db")
    a.client = MagicMock()
    a.db = MagicMock()
    a._connected = True
    return a


def _failing_collection() -> MagicMock:
    coll = MagicMock()
    coll.index_information = AsyncMock(side_effect=NetworkTimeout("timed out"))
    coll.create_indexes = AsyncMock()
    coll.create_index = AsyncMock()
    coll.drop_index = AsyncMock()
    return coll


@pytest.mark.asyncio
async def test_an_index_read_timeout_falls_back_to_the_ttl_index(adapter):
    collection = "cio_decisions"
    policy = ttl_policy_for_collection(collection)
    assert policy is not None  # the case that raised UnboundLocalError in production
    coll = _failing_collection()
    adapter.db.__getitem__ = MagicMock(return_value=coll)

    await adapter.ensure_indexes(collection)  # must not raise

    coll.create_index.assert_awaited_once()
    keys, options = (
        coll.create_index.await_args.args[0],
        coll.create_index.await_args.kwargs,
    )
    assert keys == [(policy.field, 1)]
    assert options["expireAfterSeconds"] == policy.seconds
    coll.drop_index.assert_not_awaited()  # the fallback never drops an index


@pytest.mark.asyncio
async def test_an_index_read_timeout_without_a_ttl_policy_does_not_raise(adapter):
    collection = "backfill_jobs"
    assert ttl_policy_for_collection(collection) is None
    coll = _failing_collection()
    adapter.db.__getitem__ = MagicMock(return_value=coll)

    await adapter.ensure_indexes(collection)

    coll.create_index.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("collection", ["positions", "strategy_positions"])
async def test_overlay_index_is_ensured_on_its_own_even_when_the_batch_fails(
    adapter, collection
):
    """#955: the (status, entry_order_id) index is created by itself, so a failing batch cannot skip it."""
    coll = MagicMock()
    coll.index_information = AsyncMock(return_value={})
    coll.create_indexes = AsyncMock(side_effect=NetworkTimeout("batch failed"))
    coll.create_index = AsyncMock()
    adapter.db.__getitem__ = MagicMock(return_value=coll)

    await adapter.ensure_indexes(collection)

    coll.create_index.assert_any_await(
        [("status", 1), ("entry_order_id", 1)], name="status_entry_order_id"
    )
    batch = coll.create_indexes.await_args.args[0]
    assert "status_entry_order_id" not in [i.document.get("name") for i in batch]


@pytest.mark.asyncio
async def test_overlay_index_failure_logs_an_error_with_the_name_and_never_raises(
    adapter, caplog
):
    coll = MagicMock()
    coll.index_information = AsyncMock(return_value={})
    coll.create_indexes = AsyncMock()
    coll.create_index = AsyncMock(side_effect=RuntimeError("quota exceeded"))
    adapter.db.__getitem__ = MagicMock(return_value=coll)

    with caplog.at_level("WARNING"):
        await adapter.ensure_indexes("positions")  # must not raise

    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert "status_entry_order_id" in errors[0].getMessage()
    assert "positions" in errors[0].getMessage()
    assert "RuntimeError: quota exceeded" in errors[0].getMessage()


@pytest.mark.asyncio
async def test_overlay_index_is_not_created_on_other_collections(adapter):
    coll = MagicMock()
    coll.index_information = AsyncMock(return_value={})
    coll.create_indexes = AsyncMock()
    coll.create_index = AsyncMock()
    adapter.db.__getitem__ = MagicMock(return_value=coll)

    adapter._merge_duplicate_daily_pnl = AsyncMock(return_value=0)  # #984, own tests

    await adapter.ensure_indexes("daily_pnl")

    adapter._merge_duplicate_daily_pnl.assert_awaited_once_with(coll)

    names = [c.kwargs.get("name") for c in coll.create_index.await_args_list]
    assert "status_entry_order_id" not in names
