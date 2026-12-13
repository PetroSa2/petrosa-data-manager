"""Named snapshot read failure, sooner retry and GC pause log (#1006)."""

import asyncio
import gc
import logging
from unittest.mock import MagicMock, patch

import pytest

import data_manager.api.routes.analysis as analysis
from data_manager.utils import event_loop_monitor as elm


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class _Store:
    def __init__(self, adapter):
        pass

    async def latest(self):
        raise TimeoutError()


@pytest.mark.asyncio
async def test_timeout_logs_class_name_and_retries_after_ten_seconds(
    monkeypatch, caplog
):
    clock = _Clock()
    last_good = {"x": 1}
    monkeypatch.setattr(analysis, "monotonic", clock)
    monkeypatch.setattr(analysis, "_ground_truth_snapshot_cache", (0.0, last_good))
    monkeypatch.setattr(analysis, "_ground_truth_snapshot_lock", asyncio.Lock())
    monkeypatch.setattr(analysis, "StrategyStatsSnapshotStore", _Store)
    db = MagicMock()
    with patch.object(analysis.api_module, "db_manager", db):
        with caplog.at_level(logging.WARNING):
            assert await analysis._ground_truth_snapshot() is last_good
        assert "type=TimeoutError elapsed_ms=" in caplog.text
        calls: list[int] = []

        def counting_store(adapter):
            calls.append(1)
            return _Store(adapter)

        monkeypatch.setattr(analysis, "StrategyStatsSnapshotStore", counting_store)
        clock.t += 5
        await analysis._ground_truth_snapshot()
        assert calls == []  # still cached
        clock.t += 6
        assert await analysis._ground_truth_snapshot() is last_good
        assert calls == [1]  # retried after about 10 s


def test_gc_callback_only_queues_and_drain_logs_slow_pauses(caplog):
    elm._gc_pauses.clear()
    cb = elm.make_gc_callback()
    ticks = iter([0.0, 0.5, 10.0, 10.05])
    with (
        patch.object(elm.time, "perf_counter", lambda: next(ticks)),
        patch.object(elm.GC_PAUSE_MS, "record") as record,
        caplog.at_level(logging.WARNING),
    ):
        cb("start", {"generation": 2})
        cb("stop", {"generation": 2})
        cb("start", {"generation": 0})
        cb("stop", {"generation": 0})
        assert record.call_count == 0  # nothing touches OTel inside the callback
        assert "GC_PAUSE" not in caplog.text
        assert elm.drain_gc_pauses(200) == 2
    assert record.call_count == 2
    assert "GC_PAUSE gen=2 ms=500.0" in caplog.text
    assert "gen=0" not in caplog.text


def test_gc_callback_never_raises():
    cb = elm.make_gc_callback()
    with patch.object(elm.time, "perf_counter", side_effect=RuntimeError("x")):
        cb("start", {"generation": 0})
        cb("stop", {"generation": 0})
    assert True


def test_gc_callback_registered_by_monitor_and_removed():
    async def run():
        stop = asyncio.Event()
        task = asyncio.create_task(
            elm.monitor_event_loop_lag(stop_event=stop, interval_s=0.01)
        )
        await asyncio.sleep(0.05)
        during = len(gc.callbacks)
        stop.set()
        await task
        return during

    before = len(gc.callbacks)
    during = asyncio.run(run())
    assert during == before + 1
    assert len(gc.callbacks) == before


@pytest.mark.asyncio
async def test_concurrent_readers_share_one_failing_read(monkeypatch):
    clock = _Clock()
    reads = []

    class SlowFailing:
        def __init__(self, adapter):
            pass

        async def latest(self):
            reads.append(1)
            await asyncio.sleep(0.05)
            raise TimeoutError()

    monkeypatch.setattr(analysis, "monotonic", clock)
    monkeypatch.setattr(analysis, "_ground_truth_snapshot_cache", (0.0, {"x": 1}))
    monkeypatch.setattr(analysis, "_ground_truth_snapshot_lock", asyncio.Lock())
    monkeypatch.setattr(analysis, "StrategyStatsSnapshotStore", SlowFailing)
    with patch.object(analysis.api_module, "db_manager", MagicMock()):
        results = await asyncio.gather(
            *(analysis._ground_truth_snapshot() for _ in range(10))
        )
    assert len(reads) == 1
    assert all(r == {"x": 1} for r in results)


@pytest.mark.asyncio
async def test_monitor_tick_drains_queued_pause(caplog):
    elm._gc_pauses.clear()
    elm._gc_pauses.append((2, 500.0))
    stop = asyncio.Event()
    with (
        patch.object(elm.GC_PAUSE_MS, "record") as record,
        caplog.at_level(logging.WARNING),
    ):
        task = asyncio.create_task(
            elm.monitor_event_loop_lag(stop_event=stop, interval_s=0.01)
        )
        await asyncio.sleep(0.1)
        stop.set()
        await task
    assert (2, 500.0) not in elm._gc_pauses
    record.assert_any_call(500.0)
    assert "GC_PAUSE gen=2 ms=500.0" in caplog.text


def test_pause_queue_is_bounded():
    elm._gc_pauses.clear()
    for i in range(1100):
        elm._gc_pauses.append((0, float(i)))
    assert len(elm._gc_pauses) == 1024
    elm._gc_pauses.clear()


def test_threshold_boundary_is_inclusive(caplog):
    elm._gc_pauses.clear()
    elm._gc_pauses.extend([(1, 200.0), (1, 199.9)])
    with patch.object(elm.GC_PAUSE_MS, "record"), caplog.at_level(logging.WARNING):
        elm.drain_gc_pauses(200)
    assert "ms=200.0" in caplog.text
    assert "ms=199.9" not in caplog.text
