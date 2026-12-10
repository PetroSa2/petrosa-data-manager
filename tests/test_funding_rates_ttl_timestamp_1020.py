"""funding_rates writes store a BSON datetime so the TTL index can expire them (#1020)."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.db.repositories.funding_repository import FundingRate


def _adapter():
    adapter = MongoDBAdapter("mongodb://localhost:27017", database_name="t")
    adapter._connected = True
    coll = MagicMock()
    coll.insert_many = AsyncMock(return_value=MagicMock(inserted_ids=[1]))
    adapter.db = cast(Any, {"funding_rates": coll})
    return adapter, coll


@pytest.mark.asyncio
async def test_datetime_timestamp_is_written_as_datetime():
    adapter, coll = _adapter()
    rate = FundingRate(
        symbol="BTCUSDT",
        timestamp=datetime(2026, 10, 1, 8, tzinfo=UTC),
        funding_rate=Decimal("0.0001"),
        mark_price=None,
        next_funding_time=None,
    )

    await adapter.write([rate], "funding_rates")

    doc = coll.insert_many.await_args.args[0][0]
    assert isinstance(doc["timestamp"], datetime)
    assert doc["timestamp"] == datetime(2026, 10, 1, 8, tzinfo=UTC)


@pytest.mark.asyncio
async def test_string_timestamp_is_converted_before_write():
    adapter, coll = _adapter()
    rate = MagicMock()
    rate.model_dump.return_value = {
        "symbol": "BTCUSDT",
        "timestamp": "2026-10-01T08:00:00+00:00Z",
        "funding_rate": 0.0001,
    }

    await adapter.write([rate], "funding_rates")

    doc = coll.insert_many.await_args.args[0][0]
    assert doc["timestamp"] == datetime(2026, 10, 1, 8, tzinfo=UTC)
