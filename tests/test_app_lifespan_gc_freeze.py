"""The API lifespan freezes the import-time heap once at start (petrosa-data-manager#1006)."""

from __future__ import annotations

import asyncio
import gc
import logging

import pytest
from fastapi import FastAPI

import data_manager.api.app as api_module
import data_manager.api.routes.trading_state as trading_state
from data_manager.services import performance_snapshots as ps


@pytest.mark.asyncio
async def test_lifespan_freezes_once_before_workers_and_logs(monkeypatch, caplog):
    order: list[str] = []
    real_freeze = gc.freeze

    def spy_freeze():
        order.append("freeze")
        real_freeze()

    async def idle_worker():
        order.append("worker")
        await asyncio.Event().wait()

    async def idle_supervise(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(api_module.gc, "freeze", spy_freeze)
    monkeypatch.setattr(trading_state, "mysql_copy_worker", idle_worker)
    monkeypatch.setattr(ps, "supervise", idle_supervise)

    try:
        with caplog.at_level(logging.INFO):
            async with api_module.lifespan(FastAPI()):
                await asyncio.sleep(0.05)
    finally:
        gc.unfreeze()

    assert order.count("freeze") == 1
    assert order.index("freeze") < order.index("worker")
    assert any(r.getMessage().startswith("GC_FREEZE frozen=") for r in caplog.records)
