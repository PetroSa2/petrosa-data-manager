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

    assert order.count("freeze") == 1
    for later in ("monitor", "warm", "summary", "after_api"):
        assert order.index("freeze") < order.index(later)
    assert order.index("freeze") < order.index("api_done")
    assert any(r.getMessage().startswith("GC_FREEZE frozen=") for r in caplog.records)
