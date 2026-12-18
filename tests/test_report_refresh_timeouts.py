"""dm#863: bounded slippage reads, named refresh failures, no unretrieved fills-read exception."""

import asyncio
import gc
import logging
from types import SimpleNamespace

import pytest

import data_manager.api.routes.analysis as analysis
from data_manager.api.routes.analysis import compute_slippage_by_regime
from data_manager.services.report_precompute import ReportPrecomputer


@pytest.mark.asyncio
async def test_slippage_fill_read_uses_small_batches():
    batch_sizes: list[tuple[str, int]] = []

    class Cursor:
        def __init__(self, name):
            self.name = name

        def sort(self, *args):
            return self

        def batch_size(self, size):
            batch_sizes.append((self.name, size))
            return self

        async def to_list(self, length=None):
            return []

    class Collection:
        def __init__(self, name):
            self.name = name

        def find(self, query, projection=None):
            return Cursor(self.name)

    class Database(dict):
        def __getitem__(self, name):
            return Collection(name)

    manager = SimpleNamespace(mongodb_adapter=SimpleNamespace(db=Database()))

    await compute_slippage_by_regime(manager)

    assert batch_sizes == [("execution_events", analysis._SLIPPAGE_BATCH_SIZE)]
    assert 0 < analysis._SLIPPAGE_BATCH_SIZE <= 1000


@pytest.mark.asyncio
async def test_refresh_failure_names_the_report_in_the_message(caplog):
    async def boom():
        raise TimeoutError("read timed out")

    with caplog.at_level(logging.ERROR):
        await ReportPrecomputer(SimpleNamespace())._refresh("slippage_by_regime", boom)

    assert "report refresh failed: report=slippage_by_regime" in caplog.text


@pytest.mark.asyncio
async def test_timed_out_fills_read_leaves_no_unretrieved_exception(
    monkeypatch, caplog
):
    release = asyncio.Event()

    async def once(*args, **kwargs):
        await release.wait()
        raise analysis._AnalyticsDependencyTimeout("execution_events read timed out")

    monkeypatch.setattr(analysis, "_load_execution_events_once", once)
    monkeypatch.setattr(
        analysis, "_analytics_database", lambda m: {"execution_events": 1}
    )
    monkeypatch.setattr(
        "data_manager.services.historic_analytics.get_mysql_adapter", lambda m: None
    )
    monkeypatch.setattr(analysis, "_EXECUTION_EVENTS_IN_FLIGHT", {})
    unretrieved: list[dict] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, context: unretrieved.append(context))

    waiter = asyncio.create_task(analysis._load_execution_events(object(), None))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    with caplog.at_level(logging.WARNING):
        release.set()
        await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)

    assert unretrieved == []
    assert "execution_events read failed: _AnalyticsDependencyTimeout" in caplog.text


@pytest.mark.asyncio
async def test_slippage_read_retries_once_after_a_socket_timeout(monkeypatch):
    from pymongo.errors import NetworkTimeout

    monkeypatch.setattr(analysis, "_SLIPPAGE_RETRY_DELAY_SECONDS", 0, raising=False)
    calls = {"n": 0}

    class Cursor:
        def sort(self, *args):
            return self

        def batch_size(self, size):
            return self

        async def to_list(self, length=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise NetworkTimeout("read timed out")
            return []

    class Collection:
        def find(self, query, projection=None):
            return Cursor()

    class Database(dict):
        def __getitem__(self, name):
            return Collection()

    manager = SimpleNamespace(mongodb_adapter=SimpleNamespace(db=Database()))

    report = await compute_slippage_by_regime(manager)

    assert calls["n"] == 2
    assert report["metadata"]["fills_read"] == 0
