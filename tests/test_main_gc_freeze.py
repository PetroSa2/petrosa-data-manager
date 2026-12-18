"""Start-up freezes the import-time heap before the API task and DB init (petrosa-data-manager#1006)."""

from __future__ import annotations

import gc
import logging

import pytest

import data_manager.main as main_module


class _StopStart(Exception):
    pass


@pytest.mark.asyncio
async def test_start_freezes_once_before_api_task_and_db_init(monkeypatch, caplog):
    order: list[str] = []
    real_freeze = gc.freeze

    def spy_freeze():
        order.append("freeze")
        real_freeze()

    async def fake_api(self):
        order.append("api")

    def stop_after_api(self):
        order.append("after_api")
        raise _StopStart

    monkeypatch.setattr(main_module.gc, "freeze", spy_freeze)
    monkeypatch.setattr(main_module.constants, "DEPLOYMENT_TIER", "qa")
    monkeypatch.setattr(main_module.constants, "ENABLE_API", True)
    monkeypatch.setattr(main_module, "initialize_readiness_metrics", lambda: None)
    monkeypatch.setattr(main_module, "start_http_server", lambda port: None)
    monkeypatch.setattr(
        main_module, "_warm_analytics_imports", lambda: order.append("warm")
    )
    real_monitor = main_module.DataManagerApp._start_loop_lag_monitor

    def spy_monitor(self):
        order.append("monitor")
        real_monitor(self)

    async def fake_summary(shutdown_event):
        order.append("summary")

    monkeypatch.setattr(main_module, "summary_loop", fake_summary)
    monkeypatch.setattr(
        main_module.DataManagerApp, "_start_loop_lag_monitor", spy_monitor
    )
    monkeypatch.setattr(main_module.DataManagerApp, "_run_api_server", fake_api)
    monkeypatch.setattr(
        main_module.DataManagerApp, "_start_mongo_data_size_loop", stop_after_api
    )

    app = main_module.DataManagerApp()
    try:
        with caplog.at_level(logging.INFO), pytest.raises(_StopStart):
            await app.start()
        if app.api_server_task is not None:
            await app.api_server_task
            order.append("api_done")
    finally:
        gc.unfreeze()
        if app.loop_lag_monitor_task is not None:
            app.loop_lag_monitor_task.cancel()

    # Once for the import-time heap, once more for the warmed analytics imports.
    assert order.count("freeze") == 2
    first = order.index("freeze")
    last = len(order) - 1 - order[::-1].index("freeze")
    for later in ("monitor", "warm", "summary", "after_api"):
        assert first < order.index(later)
    assert order.index("warm") < last < order.index("summary")
    assert last < order.index("api_done")
    assert any(r.getMessage().startswith("GC_FREEZE frozen=") for r in caplog.records)


_WARMED: list[list[int]] = []


@pytest.mark.asyncio
async def test_objects_loaded_by_the_warm_imports_are_frozen(monkeypatch):
    """The warmed modules must not stay in the heap every full collection scans (#1006)."""

    def fake_warm():
        _WARMED[:] = [[i] for i in range(500)]

    def stop_after_summary(self):
        raise _StopStart

    async def fake_summary(shutdown_event):
        return None

    monkeypatch.setattr(main_module.constants, "DEPLOYMENT_TIER", "qa")
    monkeypatch.setattr(main_module.constants, "ENABLE_API", False)
    monkeypatch.setattr(main_module, "initialize_readiness_metrics", lambda: None)
    monkeypatch.setattr(main_module, "start_http_server", lambda port: None)
    monkeypatch.setattr(main_module, "_warm_analytics_imports", fake_warm)
    monkeypatch.setattr(main_module, "summary_loop", fake_summary)
    monkeypatch.setattr(
        main_module.DataManagerApp, "_start_mongo_data_size_loop", stop_after_summary
    )

    app = main_module.DataManagerApp()
    try:
        with pytest.raises(_StopStart):
            await app.start()
        tracked = {id(obj) for obj in gc.get_objects()}
        assert _WARMED
        assert not any(id(obj) in tracked for obj in _WARMED)
    finally:
        gc.unfreeze()
        _WARMED.clear()
        if app.loop_lag_monitor_task is not None:
            app.loop_lag_monitor_task.cancel()
