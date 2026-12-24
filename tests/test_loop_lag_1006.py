"""A timed-out MySQL fills read must not start a second thread read (#1006)."""

import asyncio
import threading

import pytest

import data_manager.api.routes.analysis as analysis
import data_manager.main as main_module
from data_manager.utils.event_loop_monitor import LoopWatchdog


@pytest.mark.asyncio
async def test_timed_out_read_is_shared_not_restarted():
    started = []
    release = threading.Event()

    def slow_read():
        started.append(1)
        release.wait(5)
        return ["row"], "1"

    def make():
        return asyncio.to_thread(slow_read)

    key = (1, None)
    first = analysis._mysql_read_once(key, make)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(first), 0.05)
    second = analysis._mysql_read_once(key, make)
    assert second is first
    release.set()
    assert await second == (["row"], "1")
    await asyncio.sleep(0)
    assert len(started) == 1
    assert key not in analysis._EXECUTION_EVENTS_MYSQL_READS


@pytest.mark.asyncio
async def test_failed_read_is_forgotten_so_the_next_call_retries():
    def boom():
        raise RuntimeError("down")

    key = (2, "s")
    read = analysis._mysql_read_once(key, lambda: asyncio.to_thread(boom))
    with pytest.raises(RuntimeError):
        await read
    await asyncio.sleep(0)
    assert key not in analysis._EXECUTION_EVENTS_MYSQL_READS


def test_warm_imports_include_scipy():
    import sys

    main_module._warm_analytics_imports()
    assert {"scipy.fft", "scipy.signal", "scipy.stats"} <= set(sys.modules)


def test_watchdog_dump_lists_other_threads(caplog):
    done = threading.Event()
    worker = threading.Thread(target=done.wait, args=(5,), name="busy-other")
    worker.start()
    try:
        dog = LoopWatchdog(
            loop_thread_id=threading.get_ident(),
            stall_after_s=0.0,
            report_interval_s=60.0,
            poll_s=1.0,
        )
        with caplog.at_level("WARNING"):
            assert dog.check(dog._last_beat + 10)
    finally:
        done.set()
        worker.join()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "other threads:" in text and "thread " in text


@pytest.mark.asyncio
async def test_cancelled_caller_does_not_cancel_the_shared_read(monkeypatch):
    """Call site of the shield in _load_execution_events_once: cancelling one caller keeps the read for the other."""
    from types import SimpleNamespace

    import data_manager.api.app as api_module
    import data_manager.services.historic_analytics as historic

    started = []
    release = threading.Event()

    def slow_read(_mysql, **_kwargs):
        started.append(1)
        release.wait(5)
        return ["row"], "7"

    mysql = SimpleNamespace(query_range=lambda *a, **k: [])
    monkeypatch.setattr(analysis, "_EXECUTION_EVENTS_CACHE", None)
    monkeypatch.setattr(analysis, "_EXECUTION_EVENTS_CACHE_AT", 0.0)
    monkeypatch.setattr(analysis, "_EXECUTION_EVENTS_MYSQL_READS", {})
    monkeypatch.setattr(historic, "read_execution_events_incremental", slow_read)
    monkeypatch.setattr(
        api_module,
        "db_manager",
        SimpleNamespace(mysql_adapter=mysql, mongodb_adapter=None),
    )
    monkeypatch.setattr(analysis, "_execution_events_timeout", lambda: 5.0)
    monkeypatch.setattr(analysis.constants, "ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS", 5.0)

    first = asyncio.create_task(analysis._load_execution_events_once(None, "s"))
    while not started:
        await asyncio.sleep(0.01)
    shared = next(iter(analysis._EXECUTION_EVENTS_MYSQL_READS.values()))
    second = asyncio.create_task(analysis._load_execution_events_once(None, "s"))
    await asyncio.sleep(0.05)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not shared.cancelled()
    release.set()
    rows, latest = await asyncio.wait_for(second, 5)
    assert (rows, latest) == (["row"], "7")
    assert len(started) == 1
