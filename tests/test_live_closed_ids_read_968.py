"""The live closed-ids read logs its size; startup warms pandas (#968)."""

import inspect
import logging
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from mongomock_motor import AsyncMongoMockClient

import data_manager.main as main_module
from data_manager.db.repositories import ledger_repository as ledger


@pytest.mark.asyncio
async def test_read_logs_its_size_and_rows_per_status(caplog):
    db: Any = AsyncMongoMockClient()["live"]
    await db["positions"].insert_many(
        [{"status": "closed_externally", "entry_order_id": i} for i in ("a", "b")]
    )
    repo = ledger.LedgerRepository(None, SimpleNamespace(db=db))
    with caplog.at_level(logging.WARNING, logger=ledger.logger.name):
        ids = await repo.live_closed_entry_order_ids()
    assert ids == {"a", "b"}
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("live closed entry order ids read: 2 ids in" in m for m in messages)
    assert any("'positions.closed_externally': 2" in m for m in messages)
    assert any("'strategy_positions.reconciled_to_exchange': 0" in m for m in messages)


def test_start_warms_imports_in_a_thread_not_on_the_loop():
    source = inspect.getsource(main_module.DataManagerApp.start)
    assert "await asyncio.to_thread(_warm_analytics_imports)" in source


def test_warm_imports_load_pandas_and_numpy(monkeypatch):
    monkeypatch.delitem(sys.modules, "pandas", raising=False)
    main_module._warm_analytics_imports()
    assert "pandas" in sys.modules and "numpy" in sys.modules
