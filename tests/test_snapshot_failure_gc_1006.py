"""Named snapshot read failure, sooner retry and GC pause log (#1006)."""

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


def test_gc_callback_logs_only_slow_pauses(caplog):
    cb = elm.make_gc_callback(threshold_ms=200)
    ticks = iter([0.0, 0.5, 10.0, 10.05])
    with patch.object(elm.time, "perf_counter", lambda: next(ticks)):
        with caplog.at_level(logging.WARNING):
            cb("start", {"generation": 2})
            cb("stop", {"generation": 2})
            assert "GC_PAUSE gen=2 ms=500.0" in caplog.text
            caplog.clear()
            cb("start", {"generation": 0})
            cb("stop", {"generation": 0})
    assert "GC_PAUSE" not in caplog.text
