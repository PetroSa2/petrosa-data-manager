"""Cancel races for the queue consumer workers: a cancel must stop the worker (petrosa-data-manager#835).

On Python 3.11 ``asyncio.wait_for`` can swallow an outer cancel when the inner wait finishes at the
same moment, so the loop keeps running. Each test cancels the worker task 200 times at slightly
different moments around the wait finishing and requires it to stop within 0.5 s every time.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

RACES = 200


async def _cancel_stops(make_task, ticks, feed, stop) -> None:
    for i in range(RACES):
        task = asyncio.ensure_future(make_task())
        for _ in range(ticks[i % len(ticks)]):
            await asyncio.sleep(0)
        feed()
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.5)
        if not done:
            stop()
            task.cancel()
            await asyncio.wait({task}, timeout=0.5)
        assert done, f"loop kept running after cancel on race {i}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module,cls",
    [
        ("decision_consumer", "DecisionConsumer"),
        ("execution_events_consumer", "ExecutionEventsConsumer"),
        ("intent_consumer", "IntentConsumer"),
        ("pnl_consumer", "PnlConsumer"),
        ("market_data_consumer", "MarketDataConsumer"),
    ],
)
async def test_consumer_worker_stops_on_cancel(module, cls):
    import importlib

    mod = importlib.import_module(f"data_manager.consumer.{module}")
    consumer = getattr(mod, cls)(nats_client=MagicMock(), db_manager=MagicMock())
    consumer.running = True
    consumer._process_message = AsyncMock()
    worker = (
        consumer._process_messages_worker
        if hasattr(consumer, "_process_messages_worker")
        else consumer._worker
    )
    queue = consumer._message_queue

    await _cancel_stops(
        lambda: worker(0),
        ticks=[0, 1, 2, 3],
        feed=lambda: queue.put_nowait((MagicMock(), None)),
        stop=lambda: setattr(consumer, "running", False),
    )
