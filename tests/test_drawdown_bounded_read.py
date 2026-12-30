"""The drawdown read returns one row however long the history is, with the same result."""

from __future__ import annotations

import os
import random
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from data_manager.portfolio.drawdown_service import DrawdownService
from tests.pnl_events_store import PnlEventsStore

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def replay_in_python(events: list[dict[str, Any]]) -> dict[str, float]:
    """The event-by-event replay that DrawdownService.compute ran before."""
    realized_sum = unrealized_last = peak = current = 0.0
    for ev in sorted(events, key=lambda event: event["timestamp"]):
        kind = (ev.get("pnl_kind") or "").lower()
        realized = float(ev.get("realized_pnl_usd") or 0.0)
        unrealized = float(ev.get("unrealized_pnl_usd") or 0.0)
        if kind == "closed":
            realized_sum += realized
        elif kind == "mark_to_market":
            unrealized_last = unrealized
        else:
            realized_sum += realized
            if unrealized:
                unrealized_last = unrealized
        current = realized_sum + unrealized_last
        peak = max(peak, current)
    drawdown = max(0.0, (peak - current) / peak * 100.0) if peak > 0 else 0.0
    return {"events": len(events), "peak": peak, "current": current, "pct": drawdown}


def random_events(seed: int, count: int) -> list[dict[str, Any]]:
    """Every kind, with zero, null and missing amounts and repeated timestamps."""
    rng = random.Random(seed)
    events = []
    second = 0
    for _ in range(count):
        second += rng.choice([0, 1, 60])
        event: dict[str, Any] = {
            "strategy_id": "s1",
            "timestamp": T0 + timedelta(seconds=second),
            "pnl_kind": rng.choice(
                ["closed", "CLOSED", "mark_to_market", "aggregate", "other", None]
            ),
        }
        for field in ("realized_pnl_usd", "unrealized_pnl_usd"):
            amount = rng.choice(["missing", None, 0.0, "value", "value", "value"])
            if amount == "value":
                event[field] = round(rng.uniform(-40, 50), 4)
            elif amount != "missing":
                event[field] = amount
        events.append(event)
    return events


def service_for(collection: Any) -> DrawdownService:
    adapter = MagicMock()
    adapter._connected = True
    adapter.db = {"pnl_events": collection}
    return DrawdownService(adapter)


async def assert_same_result(collection: Any, events: list[dict[str, Any]]) -> None:
    result = await service_for(collection).compute("s1")
    expected = replay_in_python(events)
    assert result.events_evaluated == expected["events"]
    # The server adds floats in another way, so the last digit may differ.
    assert result.peak_equity_usd == pytest.approx(expected["peak"], abs=1e-6)
    assert result.current_equity_usd == pytest.approx(expected["current"], abs=1e-6)
    assert result.current_drawdown_pct == pytest.approx(expected["pct"], abs=1e-6)


CASES = [(seed, 120) for seed in range(12)] + [(99, 3_000)]


@pytest.mark.asyncio
@pytest.mark.parametrize("seed,count", CASES)
async def test_same_peak_and_drawdown_as_the_replay_in_python(seed, count):
    events = random_events(seed, count)
    await assert_same_result(PnlEventsStore(events), events)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("DRAWDOWN_TEST_MONGO_URL"),
    reason="set DRAWDOWN_TEST_MONGO_URL to a scratch MongoDB server",
)
@pytest.mark.parametrize("seed,count", CASES)
async def test_same_peak_and_drawdown_on_a_real_server(seed, count):
    from motor.motor_asyncio import AsyncIOMotorClient

    client: Any = AsyncIOMotorClient(os.environ["DRAWDOWN_TEST_MONGO_URL"])
    collection = client.drawdown_bounded_read_test.pnl_events
    events = random_events(seed, count)
    try:
        await collection.drop()
        await collection.insert_many([dict(event) for event in events])
        await collection.create_index([("strategy_id", 1), ("timestamp", 1)])
        await assert_same_result(collection, events)
    finally:
        await client.drop_database("drawdown_bounded_read_test")
        client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 5_000])
async def test_the_client_reads_one_row_however_many_events_match(count):
    events = [
        {
            "strategy_id": "s1",
            "timestamp": T0 + timedelta(minutes=i),
            "pnl_kind": "closed",
            "realized_pnl_usd": 1.0,
        }
        for i in range(count)
    ]
    store = PnlEventsStore(events)
    read: list[int] = []

    class Counting:
        def __init__(self, rows):
            self._rows = rows

        def sort(self, *_args):
            return self

        async def to_list(self, length=None):
            rows = self._rows if length is None else self._rows[:length]
            read.append(len(rows))
            return rows

    collection = MagicMock()
    collection.find = lambda *_args: Counting(events)
    collection.aggregate = lambda pipeline: Counting(store.aggregate(pipeline)._rows)

    result = await service_for(collection).compute("s1")

    assert result.events_evaluated == count
    assert result.peak_equity_usd == count
    assert read == [1]


@pytest.mark.asyncio
async def test_only_the_strategy_and_the_window_are_replayed():
    events = random_events(3, 60)
    start, end = T0 + timedelta(minutes=5), T0 + timedelta(minutes=15)
    inside = [event for event in events if start <= event["timestamp"] < end]
    assert 0 < len(inside) < len(events)
    other = [{**event, "strategy_id": "s2"} for event in events]

    result = await service_for(PnlEventsStore(events + other)).compute(
        "s1", start=start, end=end
    )

    assert result.events_evaluated == len(inside)
    assert result.current_equity_usd == pytest.approx(
        replay_in_python(inside)["current"]
    )
