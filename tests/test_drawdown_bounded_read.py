"""The drawdown read returns one row however long the history is, with the same result."""

from __future__ import annotations

import logging
import math
import os
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from bson.decimal128 import Decimal128

from data_manager.portfolio.drawdown_service import DrawdownService
from tests.pnl_events_store import PnlEventsStore

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def as_float(value: Any) -> float:
    """``float(value or 0)``, as the old replay read an amount, plus Decimal128."""
    return float(str(value) if isinstance(value, Decimal128) else value or 0.0)


def replay_in_python(events: list[dict[str, Any]]) -> dict[str, float]:
    """The event-by-event replay that DrawdownService.compute ran before."""
    realized_sum = unrealized_last = peak = current = 0.0
    for ev in sorted(events, key=lambda event: event["timestamp"]):
        kind = (ev.get("pnl_kind") or "").lower()
        realized = as_float(ev.get("realized_pnl_usd"))
        unrealized = as_float(ev.get("unrealized_pnl_usd"))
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


needs_server = pytest.mark.skipif(
    not os.getenv("DRAWDOWN_TEST_MONGO_URL"),
    reason="set DRAWDOWN_TEST_MONGO_URL to a scratch MongoDB server",
)
# The stand-in, and a real server where there is one.
STORES = ["stand-in", pytest.param("server", marks=needs_server)]


@asynccontextmanager
async def stored(store: str, events: list[dict[str, Any]]) -> AsyncIterator[Any]:
    if store == "stand-in":
        yield PnlEventsStore(events)
        return
    from motor.motor_asyncio import AsyncIOMotorClient

    client: Any = AsyncIOMotorClient(os.environ["DRAWDOWN_TEST_MONGO_URL"])
    collection = client.drawdown_bounded_read_test.pnl_events
    try:
        await collection.drop()
        await collection.insert_many([dict(event) for event in events])
        await collection.create_index([("strategy_id", 1), ("timestamp", 1)])
        yield collection
    finally:
        await client.drop_database("drawdown_bounded_read_test")
        client.close()


@pytest.mark.asyncio
@needs_server
@pytest.mark.parametrize("seed,count", CASES)
async def test_same_peak_and_drawdown_on_a_real_server(seed, count):
    events = random_events(seed, count)
    async with stored("server", events) as collection:
        await assert_same_result(collection, events)


STORED_AS: dict[str, Any] = {
    "double": float,
    "int": round,
    "text": str,
    "text-with-spaces": lambda amount: f" {amount} ",
    "text-with-exponent": lambda amount: f"{amount:e}",
    "decimal128": lambda amount: Decimal128(str(amount)),
}


def event(second: int, kind: str, realized: Any, unrealized: Any) -> dict[str, Any]:
    return {
        "strategy_id": "s1",
        "timestamp": T0 + timedelta(seconds=second),
        "pnl_kind": kind,
        "realized_pnl_usd": realized,
        "unrealized_pnl_usd": unrealized,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("stored_as", STORED_AS)
async def test_the_stored_type_does_not_change_the_drawdown(
    stored_as: str, store: str
) -> None:
    to = STORED_AS[stored_as]
    events = [
        event(0, "closed", to(100.0), None),
        event(1, "mark_to_market", None, to(20.0)),
        event(2, "closed", to(-30.0), None),
        event(3, "aggregate", to(0.0), to(0.0)),  # a zero mark does not replace 20
        event(4, "mark_to_market", None, to(-10.0)),
    ]
    async with stored(store, events) as collection:
        result = await service_for(collection).compute("s1")
    assert result.events_evaluated == 5
    assert result.peak_equity_usd == pytest.approx(120.0)
    assert result.current_equity_usd == pytest.approx(60.0)
    assert result.current_drawdown_pct == pytest.approx(50.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("seed,count", CASES)
async def test_mixed_types_give_the_result_of_the_replay_in_python(
    seed: int, count: int, store: str, caplog: pytest.LogCaptureFixture
) -> None:
    rng = random.Random(seed)
    events = random_events(seed, count)
    for row in events:
        for field in ("realized_pnl_usd", "unrealized_pnl_usd"):
            if row.get(field) is not None:
                row[field] = STORED_AS[rng.choice(list(STORED_AS))](row[field])
            elif field in row:
                row[field] = rng.choice([None, ""])
    async with stored(store, events) as collection:
        await assert_same_result(collection, events)
    assert "drawdown_pnl_unreadable" not in caplog.text


# Numbers to MongoDB and to float(), but one of them turns the whole drawdown into 0.
NOT_FINITE: list[Any] = [
    math.nan,
    math.inf,
    -math.inf,
    "NaN",
    "Infinity",
    " -inf ",
    Decimal128("NaN"),
    Decimal128("-Infinity"),
    Decimal128("1E+400"),  # finite, but too large for a double
]


@pytest.mark.asyncio
@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("bad", ["n/a", "1,5", True, {"usd": 5}, [5], *NOT_FINITE])
async def test_an_unreadable_amount_is_left_out_and_logged(
    bad: Any, store: str, caplog: pytest.LogCaptureFixture
) -> None:
    events = [
        event(0, "closed", 100.0, None),
        event(1, "mark_to_market", None, 20.0),
        event(2, "closed", bad, None),
        event(3, "mark_to_market", None, bad),  # the last mark, 20, stays
        event(4, "closed", -60.0, None),
    ]
    async with stored(store, events) as collection:
        with caplog.at_level(logging.WARNING):
            result = await service_for(collection).compute("s1")
    assert result.events_evaluated == 5
    assert result.peak_equity_usd == pytest.approx(120.0)
    assert result.current_equity_usd == pytest.approx(60.0)
    assert "drawdown_pnl_unreadable strategy_id=s1 amounts=2" in caplog.text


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


@pytest.mark.asyncio
@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("seed,count", CASES)
async def test_the_drawdown_of_the_finite_amounts_stays(
    seed: int, count: int, store: str, caplog: pytest.LogCaptureFixture
) -> None:
    rng = random.Random(seed)
    finite = random_events(seed, count)
    events: list[dict[str, Any]] = []
    for row in finite:
        events.append(row)
        if rng.random() < 0.3:
            events.append(
                {
                    **row,
                    "timestamp": row["timestamp"] + timedelta(microseconds=1),
                    "pnl_kind": rng.choice(["closed", "mark_to_market"]),
                    "realized_pnl_usd": rng.choice(NOT_FINITE),
                    "unrealized_pnl_usd": rng.choice(NOT_FINITE),
                }
            )
    async with stored(store, events) as collection:
        with caplog.at_level(logging.WARNING):
            result = await service_for(collection).compute("s1")
    expected = replay_in_python(finite)
    assert result.events_evaluated == len(events)
    assert result.peak_equity_usd == pytest.approx(expected["peak"], abs=1e-6)
    assert result.current_equity_usd == pytest.approx(expected["current"], abs=1e-6)
    assert result.current_drawdown_pct == pytest.approx(expected["pct"], abs=1e-6)
    assert ("drawdown_pnl_unreadable" in caplog.text) == (len(events) > len(finite))
