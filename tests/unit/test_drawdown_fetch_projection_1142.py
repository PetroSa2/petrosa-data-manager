"""dm#1142: the drawdown read must project only the replay fields and have a compound index."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from data_manager.portfolio.drawdown_service import (
    PNL_EVENT_PROJECTION,
    DrawdownService,
)


class _Cursor:
    def sort(self, *_a, **_k):
        return self

    async def to_list(self, length=None):
        return [{"pnl_kind": "closed", "realized_pnl_usd": 1.0}]


@pytest.mark.asyncio
async def test_fetch_events_projects_only_replay_fields():
    coll = MagicMock()
    coll.find = MagicMock(return_value=_Cursor())
    adapter = MagicMock()
    adapter._connected = True
    adapter.db = {"pnl_events": coll}

    docs = await DrawdownService(adapter)._fetch_events("s1", start=None, end=None)

    assert len(docs) == 1
    assert coll.find.call_args.args == ({"strategy_id": "s1"}, PNL_EVENT_PROJECTION)
    assert set(PNL_EVENT_PROJECTION) == {
        "_id",
        "pnl_kind",
        "realized_pnl_usd",
        "unrealized_pnl_usd",
        "timestamp",
    }


def test_pnl_events_has_strategy_timestamp_index():
    import inspect

    from data_manager.db import mongodb_adapter

    src = inspect.getsource(mongodb_adapter)
    assert '[("strategy_id", ASCENDING), ("timestamp", ASCENDING)]' in src
