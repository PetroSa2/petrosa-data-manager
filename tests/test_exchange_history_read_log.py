"""Shared exchange history read: one log line and metrics per completed read (#1074)."""

import asyncio
import logging
from unittest.mock import patch

import pytest

from data_manager.api.routes import analysis

pytestmark = pytest.mark.asyncio


def _count(outcome: str) -> float:
    return float(analysis.EXCHANGE_HISTORY_READS.labels(outcome=outcome)._value.get())


async def _done(value=None, exc=None, cancel=False) -> asyncio.Task:
    async def body():
        if cancel:
            await asyncio.sleep(10)
        if exc:
            raise exc
        return value

    task = asyncio.create_task(body())
    if cancel:
        await asyncio.sleep(0)
        task.cancel()
    await asyncio.wait([task])
    return task


async def test_ok_logs_elapsed_snapshots_and_counts(caplog):
    task = await _done(((1, 2, 3), {"snapshots": [{}, {}, {}]}))
    before = _count("ok")
    with caplog.at_level(logging.INFO, logger=analysis.logger.name):
        analysis._record_shared_read(task, 7, 0.0)
    msg = caplog.records[-1].getMessage()
    assert "outcome=ok" in msg and "snapshots=3" in msg and "elapsed_ms=" in msg
    assert "source=7" in msg
    assert _count("ok") == before + 1


async def test_error_logs_exception_type(caplog):
    task = await _done(exc=ValueError("x"))
    before = _count("error")
    with caplog.at_level(logging.INFO, logger=analysis.logger.name):
        analysis._record_shared_read(task, 1, 0.0)
    msg = caplog.records[-1].getMessage()
    assert "outcome=error" in msg and "error_type=ValueError" in msg
    assert _count("error") == before + 1


async def test_cancelled_logs_cancelled(caplog):
    task = await _done(cancel=True)
    before = _count("cancelled")
    with caplog.at_level(logging.INFO, logger=analysis.logger.name):
        analysis._record_shared_read(task, 1, 0.0)
    assert "outcome=cancelled" in caplog.records[-1].getMessage()
    assert _count("cancelled") == before + 1


async def test_callback_never_raises_when_logger_fails():
    task = await _done(((1, 2, 3), {"snapshots": []}))
    with patch.object(analysis.logger, "info", side_effect=RuntimeError("boom")):
        analysis._record_shared_read(task, 1, 0.0)
    assert task.done()
