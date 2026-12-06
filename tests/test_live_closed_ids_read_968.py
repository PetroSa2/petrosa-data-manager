"""The live closed-ids read logs its size and uses one large fetch batch; startup warms pandas (#968)."""

import inspect
import logging
import sys
from types import SimpleNamespace

import pytest

import data_manager.main as main_module
from data_manager.db.repositories import ledger_repository as ledger


class _Cursor:
    def __init__(self, rows, calls):
        self.rows, self.calls = rows, calls

    def limit(self, n):
        return self

    def batch_size(self, n):
        self.calls.append(n)
        return self

    async def to_list(self, length):
        return self.rows[:length]


class _Collection:
    def __init__(self, rows, calls):
        self.rows, self.calls = rows, calls

    def find(self, query, projection):
        self.calls.append(projection)
        return _Cursor(
            self.rows if query["status"] == "closed_externally" else [], self.calls
        )


@pytest.mark.asyncio
async def test_read_uses_large_batch_id_projection_and_logs_size(caplog):
    calls = []
    rows = [{"entry_order_id": "a"}, {"entry_order_id": "b"}]
    db = {
        "positions": _Collection(rows, calls),
        "strategy_positions": _Collection([], calls),
    }
    repo = ledger.LedgerRepository(None, None)
    repo.mongodb = SimpleNamespace(db=db)
    with caplog.at_level(logging.WARNING, logger=ledger.logger.name):
        ids = await repo.live_closed_entry_order_ids()
    assert ids == {"a", "b"}
    assert ledger.LIVE_CLOSED_ENTRY_ORDER_IDS_BATCH_SIZE >= 5000
    assert ledger.LIVE_CLOSED_ENTRY_ORDER_IDS_BATCH_SIZE in calls
    assert {"entry_order_id": 1, "_id": 0} in calls
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("live closed entry order ids read: 2 ids in" in m for m in messages)


def test_start_warms_imports_in_a_thread_not_on_the_loop():
    source = inspect.getsource(main_module.DataManagerApp.start)
    assert "await asyncio.to_thread(_warm_analytics_imports)" in source


def test_warm_imports_load_pandas_and_numpy(monkeypatch):
    monkeypatch.delitem(sys.modules, "pandas", raising=False)
    main_module._warm_analytics_imports()
    assert "pandas" in sys.modules and "numpy" in sys.modules
