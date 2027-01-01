"""The two copies of one close give the same stored profit and fee in any order, in both stores (#1165)."""

from __future__ import annotations

import asyncio
import itertools
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

import data_manager.consumer.execution_events_consumer as module
from data_manager.consumer.execution_events_consumer import (
    ExecutionEventsConsumer,
    ExecutionEventsRecopy,
)
from data_manager.models.execution_event import ExecutionEvent

KEY = "700:9001:position_closed"
EXIT_TIME = "2027-01-01T08:00:00.123456+00:00"


def _strategy_copy(pnl: Any, fee: Any, **overrides: Any) -> dict:
    """As ``close_strategy_position`` in tradeengine sends it: no symbol, unknown values as null."""
    return {
        "decision_id": "dec-1",
        "strategy_id": "S1",
        "order_id": "700",
        "event_type": "position_closed",
        "timestamp": EXIT_TIME,
        "reason": "stop_loss",
        "client_order_id": "cio-1",
        "idempotency_key": "position_closed:700:cio-1",
        "position_id": None,
        "strategy_position_id": "sp-1",
        "entry_order_id": "9001",
        "closed_quantity": 1.0,
        "remaining_quantity": 0.0,
        "exit_price": 110.0,
        "exit_time": EXIT_TIME,
        "actor": "protective_leg",
        "exit_order_id": "700",
        "pnl_basis": "unknown" if pnl is None else "fifo_attributed",
        "pnl": pnl,
        "fee": fee,
        **overrides,
    }


def _row_copy(pnl: Any, fee: Any, **overrides: Any) -> dict:
    """As ``record_position_close`` in tradeengine sends it: ``pnl`` is before the exit fee."""
    body = _strategy_copy(pnl, fee)
    del body["strategy_position_id"]
    return {
        **body,
        "decision_id": "",
        "client_order_id": "P1",
        "idempotency_key": "position_closed:700:P1",
        "position_id": "P1",
        "pnl_from_exchange": False,
        "closure_reason": None,
        "candidate_fills": [],
        **overrides,
    }


class _Mongo:
    """One ``execution_events`` collection that applies the filters the consumer relies on."""

    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    @staticmethod
    def _get(doc: dict, path: str) -> tuple[bool, Any]:
        value: Any = doc
        for part in path.split("."):
            if not isinstance(value, dict) or part not in value:
                return False, None
            value = value[part]
        return True, value

    def _matches(self, doc: dict, query: dict) -> bool:
        for path, wanted in query.items():
            found, value = self._get(doc, path)
            if isinstance(wanted, dict) and "$exists" in wanted:
                if found is not wanted["$exists"]:
                    return False
            elif isinstance(wanted, dict) and "$in" in wanted:
                if value not in wanted["$in"]:
                    return False
            elif value != wanted:
                return False
        return True

    async def insert_one(self, doc: dict) -> None:
        if doc["_id"] in self.docs:
            raise DuplicateKeyError("dup")
        self.docs[doc["_id"]] = json.loads(json.dumps(doc, default=str))

    async def find_one(self, query: dict) -> dict | None:
        doc = json.loads(json.dumps(self.docs.get(query["_id"]), default=str))
        await asyncio.sleep(
            0
        )  # the answer is on its way: another consumer may write now
        return doc

    async def find_one_and_update(
        self, query: dict, update: dict, return_document: bool
    ) -> dict | None:
        assert return_document is ReturnDocument.AFTER
        if not any(self._matches(doc, query) for doc in self.docs.values()):
            return None
        await self.update_many(query, update)
        return await self.find_one({"_id": query["_id"]})

    async def update_many(self, query: dict, update: dict) -> None:
        for doc in self.docs.values():
            if not self._matches(doc, query):
                continue
            for path, value in update.get("$set", {}).items():
                *parents, leaf = path.split(".")
                target = doc
                for part in parents:
                    target = target[part]
                target[leaf] = value
            for path in update.get("$unset", {}):
                doc.pop(path, None)

    def find(self, query: dict, **_kw: Any) -> Any:
        rows = [] if query["received_at"] is None else list(self.docs.values())
        rows = [d for d in rows if "mysql_copied_at" not in d]
        cursor = MagicMock()
        cursor.sort.return_value = cursor.batch_size.return_value = cursor
        cursor.limit.return_value = cursor

        async def to_list(length: int) -> list[dict]:
            return rows[:length]

        cursor.to_list = to_list
        return cursor


class _Mysql:
    """A table keyed by ``event_key``: insert-only keeps the row, a plain write replaces it."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.failures = 0
        self.rejected: set[str] = set()
        self.replaced: list[tuple] = []

    def write(
        self, rows: list[Any], _collection: str, insert_only: bool = False, **_kw: Any
    ) -> Any:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("mysql is down")
        if any(row.event_key in self.rejected for row in rows):
            raise module.MySqlRejectedRows("bad row")
        for row in rows:
            if insert_only:
                self.rows.setdefault(row.event_key, row.model_dump())
            else:
                self.rows[row.event_key] = row.model_dump()
                self.replaced.append((row.pnl, row.fee))
        return SimpleNamespace(failed=0)


class _World:
    def __init__(self, consumers: int = 1) -> None:
        self.mongo, self.mysql = _Mongo(), _Mysql()
        adapter = MagicMock()
        adapter._prepare_for_bson.side_effect = lambda doc: doc
        adapter.db = {module.EXECUTION_EVENTS_COLLECTION: self.mongo}
        self.manager = SimpleNamespace(
            mongodb_adapter=adapter, mysql_adapter=self.mysql
        )
        self.consumers = [
            ExecutionEventsConsumer(db_manager=self.manager) for _ in range(consumers)
        ]

    async def send(self, body: dict, consumer: int = 0) -> None:
        await self.consumers[consumer]._process_message(
            MagicMock(data=json.dumps(body).encode(), subject="execution.events.S1")
        )

    async def settle(self) -> None:
        for consumer in self.consumers:
            await asyncio.gather(*consumer._mysql_persist_tasks)

    async def recopy(self) -> None:
        now = module.datetime.now(module.UTC) + timedelta(days=1)
        await ExecutionEventsRecopy(self.manager).run_once(now=now)

    def assert_stored(self, pnl: float | None, fee: float | None) -> None:
        assert list(self.mongo.docs) == [KEY]
        assert list(self.mysql.rows) == [KEY]
        for row in (self.mongo.docs[KEY], self.mysql.rows[KEY]):
            assert (row.get("pnl"), row.get("fee")) == (pnl, fee)


#: strategy copy (pnl, fee), row copy (pnl, fee), stored (pnl, fee)
CASES = [
    pytest.param((9.9, 0.1), (10.0, None), (9.9, 0.1), id="row-has-no-fee"),
    pytest.param((10.0, None), (10.0, 0.1), (9.9, 0.1), id="strategy-has-no-fee"),
    pytest.param((9.9, 0.1), (10.0, 0.1), (9.9, 0.1), id="both-have-the-fee"),
    pytest.param((10.0, None), (10.0, None), (10.0, None), id="no-fee-known"),
    pytest.param((9.95, None), (10.0, None), (9.95, None), id="entry-fee-share"),
    pytest.param((None, None), (10.0, 0.1), (9.9, 0.1), id="strategy-pnl-unknown"),
    pytest.param((None, 0.1), (10.0, None), (9.9, 0.1), id="strategy-has-fee-only"),
    pytest.param((9.9, 0.1), (None, None), (9.9, 0.1), id="row-pnl-unknown"),
    pytest.param((10.0, None), (None, 0.1), (9.9, 0.1), id="row-has-fee-only"),
    pytest.param((None, None), (None, None), (None, None), id="nothing-known"),
    pytest.param((None, None), (None, 0.1), (None, 0.1), id="only-a-fee-known"),
    pytest.param((10.0, 0.0), (10.0, None), (10.0, 0.0), id="zero-fee-is-known"),
    pytest.param((0.0, None), (0.0, 0.1), (-0.1, 0.1), id="zero-profit"),
    pytest.param((-3.1, 0.1), (-3.0, 0.1), (-3.1, 0.1), id="loss"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("strategy", "row", "stored"), CASES)
@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("settle_between", [True, False])
async def test_same_values_in_both_orders(strategy, row, stored, order, settle_between):
    world = _World()
    for body in [_strategy_copy(*strategy), _row_copy(*row)][::order]:
        await world.send(body)
        if settle_between:  # the first copy reached MySQL before the second arrived
            await world.settle()
    await world.settle()
    world.assert_stored(*stored)
    assert "mysql_copied_at" in world.mongo.docs[KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sequence", sorted(set(itertools.permutations("SSRR"))), ids="".join
)
@pytest.mark.parametrize("together", [True, False])
async def test_sent_twice_to_two_consumers(sequence, together):
    world = _World(consumers=2)
    bodies = {"S": _strategy_copy(10.0, None), "R": _row_copy(10.0, 0.1)}
    sends = [
        world.send(bodies[name], consumer) for name in sequence for consumer in range(2)
    ]
    if together:
        await asyncio.gather(*sends)
    else:
        for send in sends:
            await send
    await world.settle()
    world.assert_stored(9.9, 0.1)


@pytest.mark.asyncio
async def test_two_parts_at_the_same_time_leave_both_stores_equal():
    """Two parts of one position by one order share an id (tradeengine#1027); the slower part is not written."""
    world = _World(consumers=2)
    await world.send(_strategy_copy(10.0, None))
    await asyncio.gather(
        world.send(_row_copy(10.0, 0.1), 0), world.send(_row_copy(16.0, 0.3), 1)
    )
    await world.settle()
    world.assert_stored(9.9, 0.1)
    assert world.mysql.replaced == [(9.9, 0.1)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity", [0.0, None])
async def test_rows_with_missing_fields_and_zero_quantities(quantity):
    """What a close whose fill could not be read looks like on the wire."""
    gaps = {
        "closed_quantity": quantity,
        "remaining_quantity": quantity,
        "exit_price": None,
        "exit_order_id": None,
        "decision_id": "",
        "reason": "",
    }
    world = _World()
    await world.send(_row_copy(None, None, **gaps))
    await world.send(_strategy_copy(10.0, 0.0, **gaps))
    await world.settle()
    world.assert_stored(10.0, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "stored"),
    [(_row_copy(10.0, 0.1), (9.9, 0.1)), (_strategy_copy(9.9, 0.1), (9.9, 0.1))],
    ids=["row", "strategy"],
)
async def test_one_copy_alone_sent_twice_takes_the_fee_off_once(body, stored):
    world = _World()
    for _ in range(3):
        await world.send(body)
    await world.settle()
    world.assert_stored(*stored)


@pytest.mark.asyncio
async def test_the_first_copy_reaches_mysql_last():
    """Its write is insert-only, so it cannot take the late fee away again."""
    world = _World()
    consumer = world.consumers[0]
    scheduled: list[tuple] = []
    consumer._schedule_mysql_persist = lambda *args: scheduled.append(args)  # type: ignore[method-assign]
    await world.send(_strategy_copy(10.0, None))
    await world.send(_row_copy(10.0, 0.1))
    for args in scheduled[::-1]:
        await consumer._dual_write_mysql(*args)
    world.assert_stored(9.9, 0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 2])
async def test_a_failed_late_write_is_repaired_by_the_recopy(failures):
    world = _World()
    await world.send(_strategy_copy(10.0, None))
    await world.settle()
    assert "mysql_copied_at" in world.mongo.docs[KEY]
    world.mysql.failures = 1
    await world.send(_row_copy(10.0, 0.1))
    await world.settle()
    assert world.mysql.rows[KEY]["pnl"] == 10.0
    assert "mysql_copied_at" not in world.mongo.docs[KEY]
    world.mysql.failures = failures - 1
    for _ in range(failures):
        try:
            await world.recopy()
        except ConnectionError:
            pass
    world.assert_stored(9.9, 0.1)
    assert "mysql_copied_at" in world.mongo.docs[KEY]


@pytest.mark.asyncio
async def test_a_first_write_that_ends_after_the_merge_does_not_stamp():
    """The first write is under way, the copies are merged, the late write fails: the close stays unstamped."""
    world = _World()
    scheduled: list[tuple] = []
    consumer = world.consumers[0]
    consumer._schedule_mysql_persist = lambda *args: scheduled.append(args)  # type: ignore[method-assign]
    await world.send(_strategy_copy(10.0, None))
    await world.send(_row_copy(10.0, 0.1))
    first, late = scheduled
    await consumer._dual_write_mysql(*first)
    assert world.mysql.rows[KEY]["pnl"] == 10.0
    assert "mysql_copied_at" not in world.mongo.docs[KEY]
    world.mysql.failures = 1
    await consumer._dual_write_mysql(*late)
    await world.recopy()
    world.assert_stored(9.9, 0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("in_mysql", [True, False])
async def test_a_close_stored_before_the_change_is_not_changed(in_mysql):
    world = _World()
    event = ExecutionEvent.from_nats_message(_strategy_copy(10.0, None))
    assert event is not None
    await world.mongo.insert_one({**event.model_dump(exclude_none=True), "_id": KEY})
    if in_mysql:
        world.mysql.rows[KEY] = event.model_dump()
    before = json.dumps(world.mongo.docs[KEY], sort_keys=True)
    await world.send(_row_copy(10.0, 0.1))
    await world.settle()
    world.assert_stored(10.0, None)
    world.mongo.docs[KEY].pop("mysql_copied_at")
    assert json.dumps(world.mongo.docs[KEY], sort_keys=True) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [1, -1])
async def test_two_positions_closed_by_one_order_are_not_mixed(order):
    bodies = [
        _strategy_copy(10.0, None),
        _row_copy(10.0, 0.1),
        _strategy_copy(5.0, None, entry_order_id="9002"),
        _row_copy(5.0, 0.2, entry_order_id="9002", position_id="P2"),
    ]
    world = _World()
    for body in bodies[::order]:
        await world.send(body)
    await world.settle()
    for rows in (world.mongo.docs, world.mysql.rows):
        assert {key: (r["pnl"], r["fee"]) for key, r in rows.items()} == {
            KEY: (9.9, 0.1),
            "700:9002:position_closed": (4.8, 0.2),
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [1, -1])
async def test_two_closes_that_name_no_position_are_not_mixed(order):
    """Nothing tells whether they are one close: the first is stored as it is."""
    nameless = {"entry_order_id": None, "position_id": None}
    bodies = [_strategy_copy(5.0, None, **nameless), _row_copy(20.0, 0.7, **nameless)]
    world = _World()
    for body in bodies[::order]:
        await world.send(body)
    await world.settle()
    (stored,) = world.mongo.docs.values()
    assert "close_copies" not in stored
    assert (stored["pnl"], stored.get("fee")) == [(5.0, None), (19.3, 0.7)][::order][0]


async def _merged_close_not_in_mysql_yet(world: _World) -> None:
    await world.send(_strategy_copy(10.0, None))
    await world.settle()
    world.mysql.failures = 1
    await world.send(_row_copy(10.0, 0.1))
    await world.settle()
    assert world.mysql.rows[KEY]["pnl"] == 10.0


@pytest.mark.asyncio
async def test_a_bad_row_in_the_batch_does_not_keep_the_late_fee_out_of_mysql():
    """MySQL rejects the batch, so the re-copy job writes row by row."""
    world = _World()
    await _merged_close_not_in_mysql_yet(world)
    world.mysql.rejected = {"800:9009:position_closed"}
    await world.send(_strategy_copy(1.0, 0.1, order_id="800", entry_order_id="9009"))
    await world.settle()
    await world.recopy()
    world.mongo.docs.pop("800:9009:position_closed")
    world.assert_stored(9.9, 0.1)
    assert "mysql_copied_at" in world.mongo.docs[KEY]


@pytest.mark.asyncio
async def test_other_events_in_the_batch_of_a_merged_close_stay_insert_only():
    world = _World()
    await _merged_close_not_in_mysql_yet(world)
    other = "800:9009:position_closed"
    await world.send(_strategy_copy(1.0, 0.1, order_id="800", entry_order_id="9009"))
    await world.settle()
    world.mongo.docs[other].pop("mysql_copied_at")
    world.mysql.rows[other]["pnl"] = 7.0  # a row that is there is never changed
    await world.recopy()
    assert world.mysql.rows[other]["pnl"] == 7.0
    assert world.mysql.rows[KEY]["pnl"] == 9.9
    assert world.mysql.replaced == [(9.9, 0.1)]
