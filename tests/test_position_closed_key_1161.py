"""One exit order can close several positions: each ``position_closed`` event is stored once (#1161)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from pymongo.errors import DuplicateKeyError

import data_manager.consumer.execution_events_consumer as module
from data_manager.consumer.execution_events_consumer import (
    ExecutionEventsConsumer,
    ExecutionEventsRecopy,
)
from data_manager.models.execution_event import ExecutionEvent
from data_manager.services.fill_dedupe import drop_repeated_closes, execution_event_id
from data_manager.services.strategy_performance import build_strategy_performance

T0 = datetime(2026, 12, 31, 12, tzinfo=UTC)
OLD_ID = "700:position_closed"


def _close(position_id: str | None, pnl: float = 10.0, **overrides: Any) -> dict:
    """A close event as tradeengine publishes it: no symbol and no trade id."""
    body = {
        "decision_id": "dec-1",
        "strategy_id": "S1",
        "order_id": "700",
        "event_type": "position_closed",
        "timestamp": T0.isoformat(),
        "reason": "take_profit",
        "client_order_id": f"cio-{position_id}",
        "idempotency_key": f"position_closed:700:cio-{position_id}",
        "position_id": position_id,
        "entry_order_id": f"entry-{position_id}",
        "closed_quantity": 1.0,
        "remaining_quantity": 0.0,
        "exit_price": 110.0,
        "exit_time": T0.isoformat(),
        "exit_order_id": "700",
        "pnl": pnl,
        "fee": 0.01,
    }
    return {**body, **overrides}


def _event(body: dict) -> ExecutionEvent:
    event = ExecutionEvent.from_nats_message(body)
    assert event is not None
    return event


class _Cursor:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    def sort(self, *_a: Any) -> _Cursor:
        return self

    batch_size = limit = sort

    async def to_list(self, length: int) -> list[dict]:
        return self.rows[:length]


class _Stores:
    """Mongo keyed by ``_id`` and MySQL keyed by ``event_key``: insert-only, except for a merged close (#1165)."""

    def __init__(self) -> None:
        self.mongo: dict[str, dict] = {}
        self.mysql: dict[str, dict] = {}
        self.lookup_error: Exception | None = None
        adapter = MagicMock()
        adapter._prepare_for_bson.side_effect = lambda doc: doc
        adapter.db = {module.EXECUTION_EVENTS_COLLECTION: self}
        self.manager = SimpleNamespace(
            mongodb_adapter=adapter, mysql_adapter=SimpleNamespace(write=self._write)
        )
        self.consumer = ExecutionEventsConsumer(db_manager=self.manager)

    async def insert_one(self, doc: dict) -> None:
        if doc["_id"] in self.mongo:
            raise DuplicateKeyError("dup")
        self.mongo[doc["_id"]] = doc

    async def find_one(self, query: dict) -> dict | None:
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.mongo.get(query["_id"])

    async def update_many(self, query: dict, update: dict) -> None:
        for key in query["_id"]["$in"]:
            if key in self.mongo:
                self.mongo[key].setdefault(
                    "mysql_copied_at", update["$set"]["mysql_copied_at"]
                )

    async def find_one_and_update(
        self, query: dict, update: dict, return_document: bool
    ) -> dict:
        doc = self.mongo[query["_id"]]
        for path, value in update["$set"].items():
            *parents, leaf = path.split(".")
            target = doc
            for part in parents:
                target = target[part]
            target[leaf] = value
        for path in update["$unset"]:
            doc.pop(path, None)
        return doc

    def find(self, query: dict, **_kw: Any) -> _Cursor:
        if query["received_at"] is None:
            return _Cursor([])
        return _Cursor([d for d in self.mongo.values() if "mysql_copied_at" not in d])

    def _write(self, rows: list[Any], _collection: str, **kw: Any) -> Any:
        assert kw["natural_key"] == "event_key"
        for row in rows:
            if kw["insert_only"]:
                self.mysql.setdefault(row.event_key, row.model_dump())
            else:
                assert self.mongo[row.event_key]["close_merged"] is True
                self.mysql[row.event_key] = row.model_dump()
        return SimpleNamespace(failed=0)

    def store_old(self, body: dict, **extra: Any) -> dict:
        doc = {**_event(body).model_dump(), "_id": OLD_ID, **extra}
        self.mongo[OLD_ID] = doc
        return doc

    async def deliver(self, *bodies: dict) -> None:
        for body in bodies:
            await self.consumer._process_message(
                MagicMock(data=json.dumps(body).encode(), subject="execution.events.S1")
            )
        await asyncio.gather(*self.consumer._mysql_persist_tasks)


@pytest.fixture
def stores() -> _Stores:
    return _Stores()


def _performance(rows: Any) -> dict:
    (report,) = build_strategy_performance(
        list(rows), start=T0 - timedelta(days=1), end=T0 + timedelta(days=1)
    )
    return report


@pytest.mark.asyncio
async def test_two_positions_on_one_order_give_two_events(stores):
    await stores.deliver(_close("pos-a", 10.0), _close("pos-b", -3.0))
    assert sorted(stores.mongo) == [
        "700:entry-pos-a:position_closed",
        "700:entry-pos-b:position_closed",
    ]
    assert sorted(stores.mysql) == sorted(stores.mongo)
    for rows in (stores.mongo.values(), stores.mysql.values()):
        report = _performance(rows)
        assert report["realized_pnl_usd"] == pytest.approx(7.0)
        assert report["trade_count"] == 2


@pytest.mark.asyncio
async def test_replayed_close_is_stored_once_under_the_same_key(stores):
    await stores.deliver(_close("pos-a"), _close("pos-a"))
    assert list(stores.mongo) == ["700:entry-pos-a:position_closed"]
    assert list(stores.mysql) == list(stores.mongo)


def _copies(number: int, *, restarted: bool, **overrides: Any) -> tuple[dict, dict]:
    """The two events tradeengine publishes for one close, as captured from its two publishers.

    The first comes from the strategy position, the second from the exchange position. A strategy position that was
    reloaded after a restart has no ``position_id``; its ``entry_order_id`` is stored and survives.
    """
    entry, position = f"900{number}", f"P{number}"
    shared = {
        "decision_id": f"dec-{number}",
        "entry_order_id": entry,
        "actor": "protective_leg",
        "pnl_basis": "fifo_attributed",
        **overrides,
    }
    strategy_copy = _close(
        None if restarted else position,
        9.99,
        client_order_id=f"cio-{number}",
        idempotency_key=f"position_closed:700:cio-{number}",
        strategy_position_id=f"sp-{number}",
        **shared,
    )
    exchange_copy = _close(
        position,
        10.0,
        client_order_id=position,
        idempotency_key=f"position_closed:700:{position}",
        pnl_from_exchange=False,
        closure_reason=None,
        candidate_fills=[],
        **{**shared, "decision_id": shared["decision_id"] if restarted else ""},
    )
    return strategy_copy, exchange_copy


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("order", [1, -1])
async def test_two_publishers_of_one_close_are_stored_once(stores, restarted, order):
    await stores.deliver(*_copies(1, restarted=restarted)[::order])
    assert list(stores.mongo) == ["700:9001:position_closed"]
    assert list(stores.mysql) == list(stores.mongo)
    for rows in (stores.mongo.values(), stores.mysql.values()):
        report = _performance(rows)
        assert report["realized_pnl_usd"] == pytest.approx(10.0, abs=0.02)
        assert report["trade_count"] == 1


@pytest.mark.asyncio
async def test_two_reloaded_positions_on_one_order_give_two_events(stores):
    """After a restart neither strategy copy has a position id."""
    await stores.deliver(_copies(1, restarted=True)[0], _copies(2, restarted=True)[0])
    assert sorted(stores.mongo) == [
        "700:9001:position_closed",
        "700:9002:position_closed",
    ]
    assert sorted(stores.mysql) == sorted(stores.mongo)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [1, -1])
async def test_two_exits_after_a_restart_are_two_events(stores, order):
    """Two positions on one side, each with its own exit order (petrosa-tradeengine#1028).

    The rows are as tradeengine sends them once a reloaded strategy position keeps its ``position_id``: both
    copies name the position, and the exchange copy carries the exit order that closed it.
    """
    events = []
    for number, exit_order, pnl in ((1, "801", 10.0), (2, "802", 5.0)):
        for body in _copies(number, restarted=False, order_id=exit_order):
            events.append({**body, "exit_order_id": exit_order, "pnl": pnl})
    await stores.deliver(*events[::order])
    assert sorted(stores.mongo) == [
        "801:9001:position_closed",
        "802:9002:position_closed",
    ]
    assert sorted(stores.mysql) == sorted(stores.mongo)
    for rows in (stores.mongo.values(), stores.mysql.values()):
        report = _performance(rows)
        assert report["realized_pnl_usd"] == pytest.approx(15.0)
        assert report["trade_count"] == 2


@pytest.mark.asyncio
async def test_old_row_without_an_entry_order_id_matches_on_the_position(stores):
    """The old row's best id is the position, the arriving copy's is the entry order: any shared id counts."""
    old = stores.store_old(_close("pos-a", entry_order_id=None))
    await stores.deliver(_close("pos-a"))
    assert stores.mongo == {OLD_ID: old}
    assert stores.mysql == {}


def test_a_dropped_row_still_joins_a_later_one():
    """The second row is dropped, but it is the only link between the first and the third."""
    rows = [
        _close(None, entry_order_id="e1"),
        _close("p1", entry_order_id="e1"),
        _close("p1", entry_order_id=None),
    ]
    assert drop_repeated_closes(rows) == rows[:1]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [0, 1])
@pytest.mark.parametrize("arriving", [0, 1])
async def test_old_row_of_either_copy_is_not_doubled_after_a_restart(
    stores, stored, arriving
):
    copies = _copies(1, restarted=True)
    old = stores.store_old(copies[stored])
    await stores.deliver(copies[arriving])
    assert stores.mongo == {OLD_ID: old}
    assert stores.mysql == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [1, -1])
async def test_copy_without_an_entry_order_id_is_counted_once(stores, order):
    """``position_id`` still joins the copies when only one of them has the entry order id."""
    strategy_copy, exchange_copy = _copies(1, restarted=False)
    exchange_copy["entry_order_id"] = None
    await stores.deliver(*[strategy_copy, exchange_copy][::order])
    assert _performance(stores.mongo.values())["trade_count"] == 1


@pytest.mark.asyncio
async def test_old_row_keeps_its_key_and_is_not_doubled_on_replay(stores):
    old = stores.store_old(_close("pos-a"))
    await stores.deliver(_close("pos-a"))
    assert stores.mongo == {OLD_ID: old}
    assert stores.mysql == {}


@pytest.mark.asyncio
async def test_old_row_does_not_hide_the_other_position(stores):
    stores.store_old(_close("pos-a"))
    await stores.deliver(_close("pos-b"))
    assert sorted(stores.mongo) == ["700:entry-pos-b:position_closed", OLD_ID]


@pytest.mark.asyncio
async def test_old_row_is_copied_to_mysql_under_its_old_key(stores):
    stores.store_old(_close("pos-a"), received_at=T0)
    job = ExecutionEventsRecopy(stores.manager)
    for _ in range(2):
        await job.run_once(now=T0 + timedelta(days=1))
    await stores.deliver(_close("pos-a"))
    assert list(stores.mysql) == list(stores.mongo) == [OLD_ID]


@pytest.mark.asyncio
async def test_failed_lookup_keeps_the_close_and_the_report_counts_it_once(
    stores, monkeypatch
):
    monkeypatch.setattr(module, "LEGACY_LOOKUP_RETRY_DELAYS", (0.0,))
    stores.store_old(_close("pos-a", 10.0))
    stores.lookup_error = RuntimeError("mongo down")
    await stores.deliver(_close("pos-a", 10.0), _close("pos-b", 5.0))
    assert len(stores.mongo) == 3
    flagged = stores.mongo["700:entry-pos-a:position_closed"]
    assert flagged["payload"]["legacy_check_failed"] is True
    report = _performance(stores.mongo.values())
    assert report["realized_pnl_usd"] == pytest.approx(15.0)
    assert report["trade_count"] == 2


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"symbol": "BTCUSDT"}, "BTCUSDT:700:entry-pos-a:position_closed"),
        ({"trade_id": 9}, "700:entry-pos-a:9:position_closed"),
        (
            {"symbol": "BTCUSDT", "trade_id": "9"},
            "BTCUSDT:700:entry-pos-a:9:position_closed",
        ),
        ({"position_id": None}, "700:entry-pos-a:position_closed"),
        ({"entry_order_id": None}, "700:pos-a:position_closed"),
        ({"entry_order_id": ""}, "700:pos-a:position_closed"),
        ({"entry_order_id": None, "position_id": None}, OLD_ID),
        ({"entry_order_id": "", "position_id": ""}, OLD_ID),
        # Only position_closed changes: the other close types keep their id.
        (
            {"event_type": "unattributed_exchange_close"},
            "700:unattributed_exchange_close",
        ),
        (
            {"order_id": ""},
            "position_closed:700:cio-pos-a:position_closed",
        ),
    ],
)
def test_close_id(overrides, expected):
    body = {**_close("pos-a"), **overrides}
    assert execution_event_id(_event(body)) == expected
