"""petrosa-data-manager#953: a strategy rounds window above 30 days never waits for the slow compute."""

from __future__ import annotations

import asyncio
import logging
from time import monotonic
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import data_manager.api.app as api_module
from data_manager.api.routes import analysis

STRATEGY = "order_flow_imbalance"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    analysis._ROUND_SCOPED_CACHE.clear()
    analysis._ROUND_SCOPED_IN_FLIGHT.clear()
    monkeypatch.setattr(analysis, "_ROUND_SCOPED_COLD_WAIT_SECONDS", 0.05)
    yield
    analysis._ROUND_SCOPED_CACHE.clear()
    analysis._ROUND_SCOPED_IN_FLIGHT.clear()


def _slow_compute(monkeypatch, delay, calls):
    async def compute(db_manager, strategy_id, window_days, **kwargs):
        calls.append((strategy_id, window_days))
        await asyncio.sleep(delay)
        return {"status": "ok", "strategies": {strategy_id: {}}, "metadata": {}}

    monkeypatch.setattr(analysis, "compute_closed_rounds", compute)
    monkeypatch.setattr(api_module, "report_precomputer", None, raising=False)


@pytest.mark.asyncio
async def test_a_slow_cold_window_answers_warming_within_budget_then_serves_cache(
    monkeypatch,
):
    calls = []
    _slow_compute(monkeypatch, 0.3, calls)
    started = monotonic()
    with pytest.raises(HTTPException) as cold:
        await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert monotonic() - started < 0.25
    assert cold.value.status_code == 503
    assert cold.value.detail == "report_warming"

    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    started = monotonic()
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert monotonic() - started < 0.05
    assert body["strategies"] == {STRATEGY: {}}
    assert body["metadata"]["stale"] is False
    assert calls == [(STRATEGY, 90.0)]  # one compute for both requests


@pytest.mark.asyncio
async def test_a_stale_entry_is_served_at_once_and_refreshed_in_the_background(
    monkeypatch,
):
    calls = []
    _slow_compute(monkeypatch, 0.2, calls)
    analysis._ROUND_SCOPED_CACHE[(STRATEGY, 90.0)] = (
        monotonic() - 10_000,
        {"status": "ok", "strategies": {"old": {}}, "metadata": {}},
    )
    started = monotonic()
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert monotonic() - started < 0.1
    assert body["strategies"] == {"old": {}}
    assert body["metadata"]["stale"] is True
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    assert analysis._ROUND_SCOPED_CACHE[(STRATEGY, 90.0)][1]["strategies"] == {
        STRATEGY: {}
    }


@pytest.mark.asyncio
async def test_the_30_day_scoped_read_and_the_global_read_are_not_cached(monkeypatch):
    calls = []
    _slow_compute(monkeypatch, 0, calls)
    await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=30.0)
    await analysis.get_closed_rounds(strategy_id=None, window_days=90.0)
    assert calls == [(STRATEGY, 30.0), (None, 90.0)]
    assert analysis._ROUND_SCOPED_CACHE == {}


class _Flat:
    """A collection that ignores the filter and returns its rows (the live read uses flat filters)."""

    def __init__(self, rows, delay=0.0):
        self.rows, self.delay = rows, delay

    def find(self, query, projection=None):
        return _Cursor(self.rows, self.delay)


class _Cursor:
    def __init__(self, rows, delay):
        self.rows, self.delay = rows, delay

    def sort(self, *a):
        return self

    def limit(self, *a):
        return self

    async def to_list(self, length=None):
        await asyncio.sleep(self.delay)
        return list(self.rows)


@pytest.mark.asyncio
async def test_a_hung_live_read_logs_the_exception_type_and_the_request_returns(
    monkeypatch, caplog
):
    """The live closed-order read hangs: the log names TimeoutError (its message is empty) and the report is partial."""
    import data_manager.db.repositories.ledger_repository as ledger_module

    class Repo:
        def __init__(self, *a):
            pass

        def round_exchange_history(self):
            return {"cut_over_ms": None, "snapshots": []}

        def round_overlay_snapshot(self):
            return {"as_of_ms": 1, "rows": []}

        def closed_entry_order_ids(self):
            return set()

        async def live_closed_entry_order_ids(self):
            await asyncio.sleep(5)

    monkeypatch.setattr(ledger_module, "LedgerRepository", Repo)
    monkeypatch.setattr(analysis, "_LIVE_CLOSED_IDS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mongodb = SimpleNamespace(db={"execution_events": _Flat([])})
    api_module.db_manager = SimpleNamespace(mongodb_adapter=mongodb, mysql_adapter=None)
    api_module.db_manager.mysql_adapter = object()
    monkeypatch.setattr(
        analysis,
        "_read_round_fills_mysql",
        lambda *a, **k: [],
    )
    try:
        with caplog.at_level(logging.WARNING):
            started = monotonic()
            report = await analysis.compute_closed_rounds(
                api_module.db_manager, STRATEGY, 90.0
            )
    finally:
        api_module.db_manager = None
    assert monotonic() - started < 2
    assert report["status"] == "partial"
    assert any(
        "orphan overlay inputs unavailable: TimeoutError:" in r.getMessage()
        for r in caplog.records
    )
