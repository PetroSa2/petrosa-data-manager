"""The ``positions`` lookup of the strategy stats stays small however many orders have no strategy.

Rows live in an in-memory Mongo; a wrapper records the filter of every query.
"""

from types import SimpleNamespace
from typing import Any

import pytest
from mongomock_motor import AsyncMongoMockClient

from data_manager.services import exchange_ground_truth_inputs as module
from tests.test_repaired_rows_count_in_stats import (
    ORDER,
    OTHER_ORDER,
    STRATEGY,
    _fill,
    _World,
)

pytestmark = pytest.mark.asyncio

CHUNK = 500


class _Recorder:
    """A database whose ``positions`` queries are recorded, optionally failing from the n-th one."""

    def __init__(self, db: Any, fail_from: int | None = None) -> None:
        self.db = db
        self.fail_from = fail_from
        self.queries: list[list[Any]] = []

    def __getitem__(self, name: str) -> Any:
        return self if name == "positions" else self.db[name]

    def find(self, query: dict[str, Any], *args: Any) -> Any:
        self.queries.append(query["entry_order_id"]["$in"])
        if self.fail_from is not None and len(self.queries) >= self.fail_from:
            raise TimeoutError("atlas")
        return self.db["positions"].find(query, *args)

    def orders(self) -> list[set[str]]:
        return [{str(i) for i in ids} for ids in self.queries]


async def _positions(count: int) -> tuple[_Recorder, dict[str, str]]:
    """``count`` rows, half of them with an integer order id; and the order -> strategy they give."""
    db: Any = AsyncMongoMockClient().stats
    rows: list[dict[str, Any]] = [
        {
            "status": "closed",
            "entry_order_id": n if n % 2 else str(n),
            "strategy_id": f"s{n % 7}",
        }
        for n in range(1000, 1000 + count)
    ]
    await db["positions"].insert_many(rows)
    return _Recorder(db), {str(r["entry_order_id"]): r["strategy_id"] for r in rows}


async def _read(recorder: _Recorder, orders: set[str]) -> dict[str, str]:
    return await module.read_position_strategies(SimpleNamespace(db=recorder), orders)


async def test_many_orders_are_read_in_bounded_queries():
    recorder, expected = await _positions(1201)
    assert await _read(recorder, set(expected)) == expected
    assert [len(orders) for orders in recorder.orders()] == [CHUNK, CHUNK, 201]
    # every order once, and each query has both forms of its ids
    assert set.union(*recorder.orders()) == set(expected)
    assert all(
        {int(i) for i in ids} == {i for i in ids if isinstance(i, int)}
        for ids in recorder.queries
    )


async def test_the_row_cap_holds_over_all_chunks(monkeypatch):
    monkeypatch.setattr(module, "MAX_POSITION_ROWS", 700)
    recorder, expected = await _positions(1500)
    with pytest.raises(module.GroundTruthInputError, match="exceeded 700 rows"):
        await _read(recorder, set(expected))
    assert len(recorder.queries) == 2  # stops at the cap, does not read the third chunk


async def test_exactly_the_cap_is_allowed(monkeypatch):
    monkeypatch.setattr(module, "MAX_POSITION_ROWS", 700)
    recorder, expected = await _positions(700)
    assert await _read(recorder, set(expected)) == expected


async def test_a_failing_later_chunk_fails_the_whole_read():
    recorder, expected = await _positions(1201)
    recorder.fail_from = 2
    failed = None
    try:
        await _read(recorder, set(expected))
    except TimeoutError as exc:
        failed = exc
    assert failed is not None, "a partial map must not pass as a complete one"


async def test_no_order_means_no_query():
    recorder, _ = await _positions(1)
    assert await _read(recorder, set()) == {}
    assert recorder.queries == []


async def _refresh(world: _World) -> tuple[dict[str, Any], _Recorder]:
    recorder = _Recorder(world.db)
    world.manager.mongodb_adapter.db = recorder
    return await world.refresh(), recorder


async def test_closing_orders_are_not_looked_up(monkeypatch):
    world = _World(monkeypatch, OTHER_ORDER)
    await world.add("positions", position_id="p", strategy_id=STRATEGY)
    stats, recorder = await _refresh(world)
    assert stats == {STRATEGY: (1, 0)}
    assert recorder.orders() == [{ORDER}]  # not 999, the order that closed it


async def test_every_opening_leg_is_looked_up(monkeypatch):
    """A scaled-in position is attributed only when both of its entry orders are mapped."""
    world = _World(monkeypatch, OTHER_ORDER)
    scale_in = {**_fill(2, 77, "BUY", "0")}
    close = {**_fill(3, 999, "SELL", "2"), "qty": "2"}
    world.client.fills.return_value = [
        _fill(1, int(ORDER), "BUY", "0"),
        scale_in,
        close,
    ]
    await world.add("positions", position_id="p", strategy_id=STRATEGY)
    await world.add(
        "positions", position_id="q", strategy_id=STRATEGY, entry_order_id="77"
    )
    stats, recorder = await _refresh(world)
    assert stats == {STRATEGY: (1, 0)}
    assert recorder.orders() == [{ORDER, "77"}]


async def test_an_order_that_flips_a_one_way_position_is_looked_up(monkeypatch):
    """It closes the long and opens the short, so the short needs its strategy."""
    world = _World(monkeypatch, OTHER_ORDER)
    fills = [
        _fill(1, int(ORDER), "BUY", "0"),
        {**_fill(2, 88, "SELL", "2"), "qty": "2"},
        _fill(3, 999, "BUY", "1"),
    ]
    world.client.fills.return_value = [{**f, "positionSide": "BOTH"} for f in fills]
    await world.add("positions", position_id="p", strategy_id=STRATEGY)
    await world.add(
        "positions", position_id="q", strategy_id="doji_reversal", entry_order_id="88"
    )
    stats, recorder = await _refresh(world)
    assert stats == {STRATEGY: (1, 0), "doji_reversal": (1, 0)}
    assert recorder.orders() == [{ORDER, "88"}]


async def test_a_failed_chunk_leaves_the_refresh_running(monkeypatch):
    world = _World(monkeypatch, OTHER_ORDER)
    await world.add("positions", position_id="p", strategy_id=STRATEGY)
    world.manager.mongodb_adapter.db = _Recorder(world.db, fail_from=1)
    assert await world.refresh() == {}
    assert world.metadata["orders_mapped_by_positions"] is None
