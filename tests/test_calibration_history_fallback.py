"""Calibration with the MySQL decision history (petrosa-data-manager#585).

Mongo ``cio_decisions`` keeps one day; the permanent copy is in MySQL. The engine below is SQLite with
``check_same_thread=False`` because the lookup really runs in a worker thread.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from bson import BSON
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient
from sqlalchemy import event

import data_manager.api.app as api_module
import data_manager.services.calibration_service as calibration
from data_manager.api.routes.analysis import (
    compute_calibration_confidence,
    get_calibration_confidence,
)
from data_manager.db.base_adapter import DatabaseError
from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.db.mysql_adapter import MySQLAdapter
from data_manager.services.report_precompute import ReportPrecomputer

T0 = datetime(2026, 10, 1, tzinfo=UTC)


def _mongo() -> MongoDBAdapter:
    adapter = object.__new__(MongoDBAdapter)
    adapter._connected = True
    adapter.db = AsyncMongoMockClient()["calibration"]
    return adapter


def _engine(rows: list[dict] | None = None):
    engine = sa.create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=sa.pool.StaticPool,
        connect_args={"check_same_thread": False},
    )
    table = sa.Table(
        "cio_decisions",
        sa.MetaData(),
        sa.Column("decision_id", sa.String(128), primary_key=True),
        sa.Column("strategy_id", sa.String(128)),
        sa.Column("timestamp", sa.DateTime),
        sa.Column("action", sa.String(20)),
        sa.Column("confidence", sa.Numeric(6, 5)),
    )
    table.create(engine)
    if rows:
        with engine.begin() as connection:
            connection.execute(table.insert(), rows)
    return engine


def _mysql(rows: list[dict]):
    class Adapter:
        def find_paginated(self, *args, **kwargs):
            return rows, None

    return Adapter()


@pytest.fixture
def sqlite_mysql():
    adapter = MySQLAdapter("sqlite:///:memory:", role="serving")
    adapter.engine_options = {}
    adapter.engine = sa.create_engine(
        "sqlite://",
        poolclass=sa.pool.StaticPool,
        connect_args={"check_same_thread": False},
    )
    adapter._connected = True
    adapter._create_tables()
    return adapter


def _row(decision_id, action="buy", confidence=Decimal("0.71234"), strategy="s1"):
    return {
        "decision_id": decision_id,
        "strategy_id": strategy,
        "timestamp": datetime(2026, 10, 1),
        "action": action,
        "confidence": confidence,
    }


def _fills(decision_id, start, *, close=True, strategy="s1"):
    rows = [
        {
            "event_type": "filled",
            "strategy_id": strategy,
            "symbol": "BTCUSDT",
            "side": "BUY",
            "fill_qty": "1",
            "fill_price": "100",
            "fee": "0",
            "decision_id": decision_id,
            "order_id": f"{decision_id}-entry",
            "fill_time": start,
            "timestamp": start,
            "position_side": "LONG",
        }
    ]
    if close:
        rows.append(
            {
                **rows[0],
                "side": "SELL",
                "order_id": f"{decision_id}-exit",
                "fill_price": "110",
                "fill_time": start + timedelta(minutes=5),
                "timestamp": start + timedelta(minutes=5),
            }
        )
    return rows


def _sqlite_execution_events(adapter, rows):
    table = adapter.tables["execution_events"]
    rows = [
        {
            **row,
            "event_key": row.get("event_key")
            or f"{row['order_id']}:{row['event_type']}",
            "payload": row.get("payload") or {},
            "received_at": row.get("received_at") or row["timestamp"],
        }
        for row in rows
    ]
    with adapter.engine.begin() as connection:
        connection.execute(table.insert(), rows)


def _tz_aware_mongo() -> MongoDBAdapter:
    adapter = object.__new__(MongoDBAdapter)
    adapter._connected = True
    adapter.db = AsyncMongoMockClient(tz_aware=True)["calibration"]
    return adapter


async def _seed(mongo, fills, decisions=()):
    if fills:
        await mongo.db["execution_events"].insert_many(fills)
    if decisions:
        await mongo.db["cio_decisions"].insert_many(list(decisions))


def _mongo_decision(decision_id, action="buy", confidence=0.9, strategy="s1"):
    return {
        "decision_id": decision_id,
        "strategy_id": strategy,
        "action": action,
        "confidence": confidence,
        "timestamp": T0,
    }


@pytest.mark.asyncio
async def test_calibration_history_uses_real_sqlite_adapter_and_preserves_fill_order(
    sqlite_mysql,
):
    mongo = _mongo()
    when = T0.replace(tzinfo=None)
    rows = [
        {
            "event_key": "o1:filled",
            "decision_id": "d1",
            "strategy_id": "s1",
            "order_id": "o1",
            "event_type": "filled",
            "timestamp": when,
            "symbol": "BTCUSDT",
            "side": "BUY",
            "fill_qty": 1,
            "fill_price": 100,
            "fill_time": when,
            "fee": Decimal("0.05"),
            "fee_asset": "USDT",
            "pnl": 0,
            "payload": {},
            "received_at": when,
        },
        {
            "event_key": "o2:filled",
            "decision_id": "d1",
            "strategy_id": "s1",
            "order_id": "o2",
            "event_type": "filled",
            "timestamp": when,
            "symbol": "BTCUSDT",
            "side": "SELL",
            "fill_qty": 1,
            "fill_price": 110,
            "fill_time": when,
            "fee": Decimal("0.05"),
            "fee_asset": "USDT",
            "pnl": Decimal("10"),
            "payload": {},
            "received_at": when + timedelta(microseconds=1),
        },
    ]
    with sqlite_mysql.engine.begin() as conn:
        conn.execute(sqlite_mysql.tables["execution_events"].insert(), rows)
    await mongo.db["cio_decisions"].insert_one(_mongo_decision("d1"))

    report = await calibration.get_calibration_records(
        mongo,
        mysql_adapter=sqlite_mysql,
        strategy_id="s1",
    )

    assert report
    assert report["records"][0]["costs"] == Decimal("0.10")


@pytest.mark.asyncio
async def test_calibration_history_sqlite_fills_are_timestamp_ordered(sqlite_mysql):
    mongo = _mongo()
    when = T0.replace(tzinfo=None)
    rows = []
    for decision_id, minutes, side, price in (
        ("d1", 0, "BUY", 100),
        ("d1", 5, "SELL", 110),
    ):
        timestamp = when + timedelta(minutes=minutes)
        rows.append(
            {
                "event_key": f"{decision_id}:{side}",
                "decision_id": decision_id,
                "strategy_id": "s1",
                "order_id": f"{decision_id}-{side.lower()}",
                "event_type": "filled",
                "timestamp": timestamp,
                "symbol": "BTCUSDT",
                "side": side,
                "fill_qty": 1,
                "fill_price": price,
                "fill_time": timestamp,
                "fee": Decimal("0.05"),
                "fee_asset": "USDT",
                "pnl": Decimal("10") if side == "SELL" else Decimal("0"),
                "payload": {},
                "received_at": timestamp,
            }
        )
    with sqlite_mysql.engine.begin() as conn:
        conn.execute(
            sqlite_mysql.tables["execution_events"].insert(), list(reversed(rows))
        )
    await mongo.db["cio_decisions"].insert_one(_mongo_decision("d1"))

    report = await calibration.get_calibration_records(
        mongo,
        mysql_adapter=sqlite_mysql,
        strategy_id="s1",
    )

    assert report["records"][0]["costs"] == Decimal("0.10")


@pytest.mark.asyncio
async def test_calibration_history_deduplicates_by_order_and_event_not_decision(
    sqlite_mysql,
):
    mongo = _mongo()
    when = T0.replace(tzinfo=None)
    rows = [
        {
            **row,
            "event_key": f"{row['order_id']}:{row['event_type']}",
            "payload": {},
            "received_at": row["timestamp"],
        }
        for row in _fills("d1", when)
    ]
    rows.extend(
        {
            **row,
            "event_key": f"{row['order_id'].replace('d1', 'd2')}:{row['event_type']}",
            "payload": {},
            "received_at": row["timestamp"],
        }
        for row in _fills("d2", when + timedelta(minutes=10))
    )
    with sqlite_mysql.engine.begin() as conn:
        conn.execute(sqlite_mysql.tables["execution_events"].insert(), rows)
    await mongo.db["cio_decisions"].insert_many(
        [_mongo_decision("d1"), _mongo_decision("d2")]
    )

    report = await calibration.get_calibration_records(
        mongo,
        mysql_adapter=sqlite_mysql,
        strategy_id="s1",
    )

    assert len(report["records"]) == 2


@pytest.mark.asyncio
async def test_calibration_history_mysql_does_not_reverse_already_chronological_rows(
    sqlite_mysql,
):
    mongo = _mongo()
    when = T0.replace(tzinfo=None)
    rows = [
        {
            **row,
            "event_key": f"{row['order_id']}:{row['event_type']}",
            "payload": {},
            "received_at": row["timestamp"],
        }
        for row in _fills("d1", when)
    ]
    with sqlite_mysql.engine.begin() as conn:
        conn.execute(sqlite_mysql.tables["execution_events"].insert(), rows)
    await mongo.db["cio_decisions"].insert_one(_mongo_decision("d1"))

    report = await calibration.get_calibration_records(
        mongo,
        mysql_adapter=sqlite_mysql,
        strategy_id="s1",
    )

    assert report["records"][0]["decision_id"] == "d1"


def test_calibration_history_sqlite_fill_timestamps_are_utc_aware():
    naive = datetime(2026, 10, 1)
    assert calibration.calibration_freshness(
        [{"closed_at": naive.isoformat()}], now=naive.replace(tzinfo=UTC)
    )["latest_at"].endswith("+00:00")


def _record_queries(engine) -> list[list[str]]:
    """The decision ids of every SELECT sent to the engine."""
    seen: list[list[str]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, parameters, context, executemany):
        seen.append([str(p) for p in parameters])

    return seen


def test_the_executed_action_rule_is_one_set_and_case_insensitive():
    assert calibration.EXECUTED_DECISION_ACTIONS == {"execute", "buy", "sell"}
    for action in ("execute", "buy", "sell", "BUY", "Sell", "EXECUTE"):
        assert calibration.is_executed_decision({"action": action})
    for action in ("hold", "skip", "pause_strategy", "", None):
        assert not calibration.is_executed_decision({"action": action})
    assert calibration._executed_action_filter() == {
        "$regex": "^(buy|execute|sell)$",
        "$options": "i",
    }


@pytest.mark.asyncio
async def test_a_decision_only_in_mysql_gives_a_record_with_its_confidence():
    mongo = _mongo()
    await _seed(mongo, _fills("d-old", T0))
    adapter = _mysql(_fills("d-old", T0))
    adapter.engine = _engine([_row("d-old")])
    report = await calibration.get_calibration_records(mongo, mysql_adapter=adapter)
    assert [r["decision_id"] for r in report["records"]] == ["d-old"]
    assert report["records"][0]["confidence"] == Decimal("0.71234")
    assert report["skipped"] == 0
    assert "history_unavailable" not in report


@pytest.mark.asyncio
async def test_fills_use_the_bounded_mysql_reader_with_strategy_filter(monkeypatch):
    mongo = _mongo()
    await _seed(mongo, _fills("d1", T0), [_mongo_decision("d1")])
    calls = []

    def read_events(mysql, strategy_id):
        calls.append((mysql, strategy_id))
        return _fills("d1", T0)

    monkeypatch.setattr(
        "data_manager.services.calibration_service._read_calibration_fills", read_events
    )
    mysql = _mysql(_fills("d1", T0))
    report = await calibration.get_calibration_records(
        mongo, strategy_id="s1", mysql_adapter=mysql
    )

    assert len(report["records"]) == 1
    assert calls == [(mysql, "s1")]


@pytest.mark.asyncio
async def test_sqlite_history_preserves_same_fill_time_close_then_reopen(sqlite_mysql):
    mongo = _tz_aware_mongo()
    start = T0
    first = _fills("d1", start)
    second = _fills("d2", start + timedelta(minutes=5))
    first[1]["fill_time"] = second[0]["fill_time"] = start + timedelta(minutes=5)
    first[1]["timestamp"] = start + timedelta(minutes=5)
    second[0]["timestamp"] = start + timedelta(minutes=5, milliseconds=1)
    _sqlite_execution_events(sqlite_mysql, first + second)
    await _seed(mongo, [], [_mongo_decision("d1"), _mongo_decision("d2")])

    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=sqlite_mysql
    )

    assert [record["decision_id"] for record in report["records"]] == ["d1", "d2"]


@pytest.mark.asyncio
async def test_sqlite_history_merges_uncopied_tail_and_deduplicates(sqlite_mysql):
    mongo = _tz_aware_mongo()
    fills = _fills("d1", T0)
    _sqlite_execution_events(sqlite_mysql, fills)
    for row in fills:
        row["mysql_copied_at"] = None
    await _seed(mongo, fills, [_mongo_decision("d1")])

    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=sqlite_mysql
    )

    assert report["records"][0]["net_pnl"] == pytest.approx(10.0)
    assert report["records"][0]["costs"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_sqlite_history_keeps_newest_rows_when_capped(sqlite_mysql, monkeypatch):
    mongo = _tz_aware_mongo()
    monkeypatch.setattr(calibration, "MAX_ROWS", 4)
    fills = []
    decisions = []
    for index in range(3):
        decision_id = f"d{index}"
        fills.extend(_fills(decision_id, T0 + timedelta(hours=index)))
        decisions.append(_mongo_decision(decision_id))
    _sqlite_execution_events(sqlite_mysql, fills)
    await _seed(mongo, [], decisions)

    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=sqlite_mysql
    )

    assert [record["decision_id"] for record in report["records"]] == ["d1", "d2"]


@pytest.mark.asyncio
async def test_sqlite_history_normalizes_tz_aware_merge(sqlite_mysql):
    mongo = _tz_aware_mongo()
    fills = _fills("d1", T0)
    _sqlite_execution_events(sqlite_mysql, fills)
    await _seed(mongo, [], [_mongo_decision("d1")])

    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=sqlite_mysql
    )

    assert report["records"][0]["decision_id"] == "d1"
    assert "history_unavailable" not in report


def _recent(minutes=0):
    return datetime.now(UTC).replace(microsecond=0) - timedelta(
        hours=1, minutes=-minutes
    )


async def _ids(mongo, sqlite_mysql, decision_ids):
    await _seed(mongo, [], [_mongo_decision(d) for d in decision_ids])
    return await calibration.get_calibration_records(mongo, mysql_adapter=sqlite_mysql)


@pytest.mark.asyncio
async def test_a_fill_only_in_mongo_and_uncopied_joins_mysql_history(sqlite_mysql):
    mongo = _tz_aware_mongo()
    _sqlite_execution_events(sqlite_mysql, _fills("d1", T0))
    await mongo.db["execution_events"].insert_many(_fills("d2", _recent()))

    report = await _ids(mongo, sqlite_mysql, ["d1", "d2"])

    assert "history_unavailable" not in report
    assert [r["decision_id"] for r in report["records"]] == ["d1", "d2"]
    assert report["records"][1]["net_pnl"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_a_copied_mongo_fill_missing_from_mysql_is_not_added(sqlite_mysql):
    mongo = _tz_aware_mongo()
    _sqlite_execution_events(sqlite_mysql, _fills("d1", T0))
    copied = [{**f, "mysql_copied_at": _recent()} for f in _fills("d2", _recent())]
    await mongo.db["execution_events"].insert_many(copied)

    report = await _ids(mongo, sqlite_mysql, ["d1", "d2"])

    assert [r["decision_id"] for r in report["records"]] == ["d1"]


@pytest.mark.asyncio
async def test_a_fill_in_both_stores_counts_once_with_one_fee(sqlite_mysql):
    mongo = _tz_aware_mongo()
    start = _recent()
    fills = _fills("d1", start)
    for fill in fills:
        fill["fee"] = "0.5"
    _sqlite_execution_events(sqlite_mysql, fills)
    await mongo.db["execution_events"].insert_many(
        [{**f, "event_key": f"{f['order_id']}:{f['event_type']}"} for f in fills]
    )

    report = await _ids(mongo, sqlite_mysql, ["d1"])

    assert len(report["records"]) == 1
    assert report["records"][0]["costs"] == pytest.approx(1.0)
    assert report["records"][0]["net_pnl"] == pytest.approx(9.0)


@pytest.mark.asyncio
async def test_a_fill_in_both_stores_without_event_key_counts_once(sqlite_mysql):
    mongo = _tz_aware_mongo()
    fills = _fills("d1", _recent())
    _sqlite_execution_events(sqlite_mysql, fills)
    await mongo.db["execution_events"].insert_many(fills)

    report = await _ids(mongo, sqlite_mysql, ["d1"])

    assert len(report["records"]) == 1
    assert report["records"][0]["net_pnl"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_the_cap_keeps_the_newest_fills_when_the_mongo_tail_adds_rows(
    sqlite_mysql, monkeypatch
):
    mongo = _tz_aware_mongo()
    monkeypatch.setattr(calibration, "MAX_ROWS", 4)
    _sqlite_execution_events(sqlite_mysql, _fills("d0", T0))
    tail = _fills("d1", _recent()) + _fills("d2", _recent(30))
    await mongo.db["execution_events"].insert_many(tail)

    report = await _ids(mongo, sqlite_mysql, ["d0", "d1", "d2"])

    assert [r["decision_id"] for r in report["records"]] == ["d1", "d2"]


@pytest.mark.asyncio
async def test_mysql_fill_read_falls_back_to_mongo_and_marks_history_unavailable(
    monkeypatch,
):
    mongo = _mongo()
    await _seed(mongo, _fills("d1", T0), [_mongo_decision("d1")])

    def read_events(*args, **kwargs):
        raise RuntimeError("historic unavailable")

    monkeypatch.setattr(
        "data_manager.services.calibration_service._read_calibration_fills", read_events
    )
    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=_mysql(_fills("d1", T0))
    )

    assert len(report["records"]) == 1
    assert report["history_unavailable"] is True


@pytest.mark.asyncio
async def test_mongo_overrides_mysql_for_the_same_decision_and_is_not_looked_up():
    mongo = _mongo()
    engine = _engine([_row("d1", confidence=Decimal("0.10000"))])
    queries = _record_queries(engine)
    await _seed(mongo, _fills("d1", T0), [_mongo_decision("d1", confidence=0.9)])
    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=SimpleNamespace(engine=engine)
    )
    assert report["records"][0]["confidence"] == Decimal("0.9")
    assert queries == []  # nothing was missing from Mongo, so MySQL was not asked


@pytest.mark.asyncio
async def test_a_mongo_decision_stored_in_upper_case_is_found_by_the_filter():
    mongo = _mongo()
    await _seed(mongo, _fills("d1", T0), [_mongo_decision("d1", action="BUY")])
    report = await calibration.get_calibration_records(mongo)
    assert len(report["records"]) == 1


@pytest.mark.asyncio
async def test_each_skip_reason_is_reported():
    mongo = _mongo()
    fills = (
        _fills("no-history", T0)
        + _fills("held", T0 + timedelta(hours=1))
        + _fills("bad", T0 + timedelta(hours=2))
        + _fills("none", T0 + timedelta(hours=3))
        + _fills("good", T0 + timedelta(hours=4))
    )
    no_id = _fills("", T0 + timedelta(hours=5))
    for row in no_id:
        row.pop("decision_id")
    engine = _engine(
        [
            _row("held", action="hold"),
            _row("bad", confidence=Decimal("1.50000")),
            _row("none", confidence=None),
            _row("good"),
        ]
    )
    await _seed(mongo, fills + no_id)
    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=SimpleNamespace(engine=engine)
    )
    assert [r["decision_id"] for r in report["records"]] == ["good"]
    assert report["skipped_reasons"] == {
        "decision_not_in_history": 1,
        "invalid_confidence": 1,
        "missing_confidence": 1,
        "entry_decision_unavailable": 1,
        "non_execute_decision": 1,
    }
    assert report["skipped"] == 5


@pytest.mark.asyncio
async def test_no_matching_decision_stays_the_reason_when_history_cannot_be_read():
    mongo = _mongo()
    await _seed(mongo, _fills("d1", T0))
    report = await calibration.get_calibration_records(mongo, mysql_adapter=None)
    assert report["skipped_reasons"] == {"no_matching_cio_decision": 1}
    assert report["history_unavailable"] is True


@pytest.mark.asyncio
async def test_only_the_decisions_of_closed_rounds_within_since_are_looked_up():
    mongo = _mongo()
    engine = _engine([_row(d) for d in ("closed-new", "closed-old", "still-open")])
    queries = _record_queries(engine)
    fills = (
        _fills("closed-old", T0)
        + _fills("closed-new", T0 + timedelta(days=10))
        + _fills("still-open", T0 + timedelta(days=11), close=False)
    )
    await _seed(mongo, fills)
    report = await calibration.get_calibration_records(
        mongo,
        since=T0 + timedelta(days=5),
        mysql_adapter=SimpleNamespace(engine=engine),
    )
    assert [r["decision_id"] for r in report["records"]] == ["closed-new"]
    assert queries == [["closed-new"]]


@pytest.mark.asyncio
async def test_lookups_are_batched(monkeypatch):
    mongo = _mongo()
    ids = [f"d{i}" for i in range(5)]
    engine = _engine([_row(d) for d in ids])
    queries = _record_queries(engine)
    await _seed(
        mongo,
        [row for i, d in enumerate(ids) for row in _fills(d, T0 + timedelta(hours=i))],
    )
    monkeypatch.setattr(calibration, "MYSQL_DECISION_BATCH_SIZE", 2)
    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=SimpleNamespace(engine=engine)
    )
    assert len(report["records"]) == 5
    assert [len(q) for q in queries] == [2, 2, 1]  # three queries for five ids


@pytest.mark.asyncio
async def test_the_id_cap_warns_and_keeps_the_newest_rounds(monkeypatch, caplog):
    mongo = _mongo()
    ids = [f"d{i}" for i in range(4)]
    engine = _engine([_row(d) for d in ids])
    queries = _record_queries(engine)
    await _seed(
        mongo,
        [row for i, d in enumerate(ids) for row in _fills(d, T0 + timedelta(hours=i))]
        + _fills("d-missing", T0 + timedelta(hours=4)),
    )
    monkeypatch.setattr(calibration, "MAX_HISTORIC_DECISION_IDS", 3)
    caplog.set_level(
        logging.WARNING, logger="data_manager.services.calibration_service"
    )
    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=SimpleNamespace(engine=engine)
    )
    assert any(
        "decision lookup reached cap: 3" in r.getMessage() for r in caplog.records
    )
    assert sorted(i for q in queries for i in q) == [
        "d-missing",
        "d2",
        "d3",
    ]  # the three newest rounds, including one absent from history
    assert sorted(r["decision_id"] for r in report["records"]) == ["d2", "d3"]
    assert report["skipped_reasons"] == {
        "decision_not_in_history": 1,
        "history_lookup_capped": 2,
    }


class _BrokenEngine:
    def connect(self):
        raise RuntimeError("Lost connection to MySQL server")


@pytest.mark.asyncio
async def test_a_failing_history_read_is_a_marker_for_an_uncached_caller_and_an_error_for_a_cached_one():
    mongo = _mongo()
    await _seed(mongo, _fills("d1", T0))
    broken = SimpleNamespace(engine=_BrokenEngine())
    degraded = await calibration.get_calibration_records(mongo, mysql_adapter=broken)
    assert degraded["history_unavailable"] is True
    assert degraded["records"] == []
    with pytest.raises(calibration.CalibrationHistoryUnavailable):
        await calibration.get_calibration_records(
            mongo, mysql_adapter=broken, strict_history=True
        )


@pytest.fixture
def served(monkeypatch):
    mongo = _mongo()
    manager = SimpleNamespace(mongodb_adapter=mongo, mysql_adapter=None)
    precomputer = ReportPrecomputer(manager)
    monkeypatch.setattr(api_module, "db_manager", manager, raising=False)
    monkeypatch.setattr(api_module, "report_precomputer", precomputer, raising=False)
    yield mongo, manager, precomputer
    monkeypatch.setattr(api_module, "db_manager", None, raising=False)
    monkeypatch.setattr(api_module, "report_precomputer", None, raising=False)


@pytest.mark.asyncio
async def test_mysql_down_keeps_the_last_good_cache_and_caches_nothing_cold(served):
    mongo, manager, precomputer = served
    await _seed(mongo, _fills("d1", T0), [_mongo_decision("d1")])
    good = await get_calibration_confidence()  # cold route: computed and cached
    assert len(good["records"]) == 1
    # a new round whose decision is only in MySQL, and MySQL goes down
    await mongo.db["execution_events"].insert_many(_fills("d2", T0 + timedelta(days=1)))
    manager.mysql_adapter = SimpleNamespace(engine=_BrokenEngine())
    await precomputer._refresh(
        "calibration",
        lambda: compute_calibration_confidence(
            manager, source="refresh", strict_history=True
        ),
        source="refresh",
    )
    row = await mongo.db["report_cache"].find_one({"_id": "calibration"})
    assert (
        len(row["body"]["records"]) == 1
    )  # the good report was kept, not replaced by a partial one
    assert "history_unavailable" not in row["body"]
    # a cold cache with MySQL down: a clear error, nothing cached
    await mongo.db["report_cache"].delete_many({})
    with pytest.raises(HTTPException) as error:
        await get_calibration_confidence()
    assert error.value.status_code == 503
    assert await mongo.db["report_cache"].find_one({"_id": "calibration"}) is None
    # a filtered (uncached) call gets the degraded marker
    degraded = await get_calibration_confidence(strategy_id="s1")
    assert degraded["history_unavailable"] is True


@pytest.mark.asyncio
async def test_a_decimal_confidence_from_mysql_is_a_bson_float_in_the_cache(served):
    mongo, manager, _precomputer = served
    manager.mysql_adapter = _mysql(_fills("d1", T0))
    manager.mysql_adapter.engine = _engine([_row("d1")])
    await _seed(mongo, _fills("d1", T0))
    report = await get_calibration_confidence()
    assert report["records"][0]["confidence"] == pytest.approx(0.71234)
    row = await mongo.db["report_cache"].find_one({"_id": "calibration"})
    stored = row["body"]["records"][0]
    assert isinstance(stored["confidence"], float)
    assert isinstance(stored["net_pnl"], float)
    BSON.encode({"body": row["body"]})  # the stored document is plain BSON


@pytest.mark.asyncio
async def test_the_production_refresh_loop_keeps_the_last_good_cache_when_mysql_is_down(
    served, monkeypatch
):
    """The wiring in ReportPrecomputer._run (not a test-local lambda) must pass strict_history=True."""
    import asyncio

    import data_manager.api.routes.analysis as analysis
    import data_manager.api.routes.risk as risk
    from data_manager.services import report_precompute

    mongo, manager, precomputer = served
    await _seed(mongo, _fills("d1", T0), [_mongo_decision("d1")])
    assert (
        len((await get_calibration_confidence())["records"]) == 1
    )  # the good cache row
    # a new closed round whose decision is only in MySQL, and MySQL is down
    await mongo.db["execution_events"].insert_many(_fills("d2", T0 + timedelta(days=1)))
    manager.mysql_adapter = SimpleNamespace(engine=_BrokenEngine())
    # the other reports are not under test
    for module, name in (
        (analysis, "compute_slippage_by_regime"),
        (analysis, "compute_closed_rounds"),
        (risk, "compute_risk_inputs"),
    ):
        monkeypatch.setattr(module, name, AsyncMock(return_value={}))
    precomputer.running = True

    # The loop cancels an unfinished calibration task when it exits, so let it run until the refresh is done.
    real_sleep = asyncio.sleep
    refreshed: list[str] = []
    original_refresh = precomputer._refresh

    async def tracked_refresh(report, callback, **params):
        await original_refresh(report, callback, **params)
        refreshed.append(report)

    precomputer._refresh = tracked_refresh
    ticks = 0

    async def sleep_until_the_calibration_refresh_is_done(_seconds):
        nonlocal ticks
        ticks += 1
        if "calibration" in refreshed or ticks > 500:
            precomputer.running = False
        await real_sleep(0.005)

    monkeypatch.setattr(
        report_precompute.asyncio, "sleep", sleep_until_the_calibration_refresh_is_done
    )
    await precomputer._run()
    assert "calibration" in refreshed  # the production loop really ran the refresh

    row = await mongo.db["report_cache"].find_one({"_id": "calibration"})
    assert (
        len(row["body"]["records"]) == 1
    )  # not replaced by a report missing the MySQL decisions
    assert "history_unavailable" not in row["body"]


@pytest.mark.asyncio
async def test_a_failing_fill_read_raises_for_a_strict_caller_with_a_working_engine(
    monkeypatch,
):
    """The strict_history raise in the fill read path: a cached caller must get an error, not a marker."""
    mongo = _mongo()
    await _seed(mongo, _fills("d1", T0), [_mongo_decision("d1")])

    def read_events(*args, **kwargs):
        raise RuntimeError("historic unavailable")

    monkeypatch.setattr(
        "data_manager.services.calibration_service._read_calibration_fills", read_events
    )
    with pytest.raises(calibration.CalibrationHistoryUnavailable):
        await calibration.get_calibration_records(
            mongo, mysql_adapter=_mysql(_fills("d1", T0)), strict_history=True
        )


@pytest.mark.asyncio
async def test_shared_reader_and_its_consumers_are_unchanged_from_main(sqlite_mysql):
    """The shared reader keeps main's order and cap; since #820 it also reads fee, fee_asset and pnl, so fees are known."""
    import data_manager.api.routes.strategy_net_r as net_r
    from data_manager.services import historic_analytics as ha
    from data_manager.services.round_book import replay_book
    from data_manager.services.strategy_net_r import score_rounds, strategy_net_r

    assert {"fee", "fee_asset", "pnl"} <= set(ha.EXECUTION_EVENT_ANALYTICS_COLUMNS)
    fills = []
    for index in (2, 0, 1):
        fills.extend(_fills(f"d{index}", T0 + timedelta(hours=index)))
    for row in fills:
        row["fee"], row["fee_asset"] = Decimal("0.05"), "USDT"
    _sqlite_execution_events(sqlite_mysql, fills)
    expected = sorted(fills, key=lambda row: row["timestamp"])

    rows, _ = ha.read_execution_events(sqlite_mysql, strategy_id="s1")
    assert [row["order_id"] for row in rows] == [row["order_id"] for row in expected]
    assert all(Decimal(str(row["fee"])) == Decimal("0.05") for row in rows)
    capped, _ = ha.read_execution_events(sqlite_mysql, strategy_id="s1", limit=4)
    assert [row["order_id"] for row in capped] == [
        row["order_id"] for row in expected[:4]
    ]

    book = replay_book(rows)
    scored = score_rounds(book.closed)
    figures = strategy_net_r(scored)["strategies"]["s1"]
    assert figures["closed_rounds"] == 3
    assert figures["fee_unknown_fills"] == 0
    assert len(rows) == 6
    assert sum(r.fees for r in scored) == Decimal("0.30")

    net_r._reset_fill_cache()
    await net_r._refresh_fills(sqlite_mysql)
    assert [row["order_id"] for row in net_r._fill_rows] == [
        row["order_id"] for row in expected
    ]
    net_r._reset_fill_cache()


@pytest.mark.asyncio
async def test_the_local_reader_reads_fee_columns_newest_first_and_reverses(
    sqlite_mysql,
):
    fills = []
    for index in (2, 0, 1):
        fills.extend(_fills(f"d{index}", T0 + timedelta(hours=index)))
    for row in fills:
        row["fee"], row["fee_asset"] = Decimal("0.05"), "USDT"
    _sqlite_execution_events(sqlite_mysql, fills)
    calls = []
    real = sqlite_mysql.find_paginated
    sqlite_mysql.find_paginated = lambda *a, **k: (calls.append(k), real(*a, **k))[1]

    rows = calibration._read_calibration_fills(sqlite_mysql, "s1")

    assert calls[0]["sort_list"] == [("timestamp", -1)]
    assert calls[0]["limit"] == calibration.MAX_ROWS
    assert {"fee", "fee_asset", "pnl"} <= set(calls[0]["columns"])
    assert [row["order_id"] for row in rows] == [
        row["order_id"] for row in sorted(fills, key=lambda r: r["timestamp"])
    ]
    assert all(row["timestamp"].tzinfo for row in rows)
    assert rows[0]["fee"] == Decimal("0.05")


@pytest.mark.asyncio
async def test_the_fills_are_sorted_once_not_inside_the_dedupe_loop(
    sqlite_mysql, monkeypatch
):
    class Row(dict):
        reads = 0

        def get(self, key, default=None):
            if key == "timestamp":
                Row.reads += 1
            return super().get(key, default)

    fills = []
    for index in range(20):
        fills.extend(_fills(f"d{index}", T0 + timedelta(hours=index)))
    monkeypatch.setattr(
        calibration,
        "_read_calibration_fills",
        lambda *args: [Row(row) for row in fills],
    )
    await calibration.get_calibration_records(
        _tz_aware_mongo(), strategy_id="s1", mysql_adapter=sqlite_mysql
    )

    assert Row.reads < 5 * len(fills)


@pytest.mark.asyncio
async def test_the_uncopied_tail_is_sorted_into_time_order_before_the_cap(
    sqlite_mysql, monkeypatch
):
    mongo = _tz_aware_mongo()
    monkeypatch.setattr(calibration, "MAX_ROWS", 4)
    _sqlite_execution_events(
        sqlite_mysql, _fills("d1", _recent(10)) + _fills("d2", _recent(30))
    )
    await mongo.db["execution_events"].insert_many(_fills("d0", _recent(-30)))

    report = await _ids(mongo, sqlite_mysql, ["d0", "d1", "d2"])

    assert [r["decision_id"] for r in report["records"]] == ["d1", "d2"]


@pytest.mark.asyncio
async def test_an_uncopied_fill_older_than_the_lookback_is_not_added(sqlite_mysql):
    mongo = _tz_aware_mongo()
    _sqlite_execution_events(sqlite_mysql, _fills("d1", T0))
    old = _recent() - timedelta(seconds=calibration.UNCOPIED_LOOKBACK_SECONDS + 3600)
    await mongo.db["execution_events"].insert_many(_fills("d2", old))

    report = await _ids(mongo, sqlite_mysql, ["d1", "d2"])

    assert [r["decision_id"] for r in report["records"]] == ["d1"]


@pytest.mark.asyncio
async def test_the_mongo_fallback_is_chronological_for_a_same_ms_close_then_reopen(
    monkeypatch,
):
    mongo = _tz_aware_mongo()
    first = _fills("d1", T0)
    second = _fills("d2", T0 + timedelta(minutes=5))
    first[1]["fill_time"] = second[0]["fill_time"] = T0 + timedelta(minutes=5)
    first[1]["timestamp"] = T0 + timedelta(minutes=5)
    second[0]["timestamp"] = T0 + timedelta(minutes=5, milliseconds=1)
    await _seed(mongo, first + second, [_mongo_decision("d1"), _mongo_decision("d2")])

    def read_events(*args, **kwargs):
        raise RuntimeError("historic unavailable")

    monkeypatch.setattr(
        "data_manager.services.calibration_service._read_calibration_fills", read_events
    )
    report = await calibration.get_calibration_records(mongo, mysql_adapter=_mysql([]))

    assert [r["decision_id"] for r in report["records"]] == ["d1", "d2"]


@pytest.mark.asyncio
async def test_with_mysql_history_mongo_decisions_are_read_by_entry_id_only():
    mongo = _mongo()
    await _seed(
        mongo,
        _fills("d1", T0),
        [_mongo_decision("d1"), _mongo_decision("unrelated")],
    )
    calls = []
    real = mongo.find_filtered

    async def spy(collection, **kwargs):
        if collection == "cio_decisions":
            calls.append(kwargs)
        return await real(collection, **kwargs)

    mongo.find_filtered = spy
    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=SimpleNamespace(engine=_engine())
    )
    assert [r["decision_id"] for r in report["records"]] == ["d1"]
    assert len(calls) == 1
    assert calls[0]["filters"]["decision_id"] == {"$in": ["d1"]}
    assert calls[0]["limit"] == 1


@pytest.mark.asyncio
async def test_a_timed_out_mongo_decision_read_falls_to_mysql_not_an_error(caplog):
    mongo = _mongo()
    await _seed(mongo, _fills("d1", T0))
    real = mongo.find_filtered

    async def timing_out(collection, **kwargs):
        if collection == "cio_decisions":
            raise DatabaseError("The read operation timed out")
        return await real(collection, **kwargs)

    mongo.find_filtered = timing_out
    with caplog.at_level(logging.WARNING):
        report = await calibration.get_calibration_records(
            mongo, mysql_adapter=SimpleNamespace(engine=_engine([_row("d1")]))
        )
    assert [r["decision_id"] for r in report["records"]] == ["d1"]
    assert report["records"][0]["confidence"] == Decimal("0.71234")
    assert "Mongo cio_decisions read failed" in caplog.text


@pytest.mark.asyncio
async def test_without_mysql_history_the_capped_newest_read_is_kept():
    mongo = _mongo()
    await _seed(mongo, _fills("d1", T0), [_mongo_decision("d1")])
    calls = []
    real = mongo.find_filtered

    async def spy(collection, **kwargs):
        if collection == "cio_decisions":
            calls.append(kwargs)
        return await real(collection, **kwargs)

    mongo.find_filtered = spy
    report = await calibration.get_calibration_records(mongo, strategy_id="s1")
    assert len(report["records"]) == 1
    assert calls[0]["limit"] == calibration.MAX_ROWS
    assert calls[0]["filters"]["strategy_id"] == "s1"


@pytest.mark.asyncio
async def test_mongo_decision_reads_are_batched(monkeypatch):
    monkeypatch.setattr(calibration, "MYSQL_DECISION_BATCH_SIZE", 1)
    mongo = _mongo()
    fills = _fills("d1", T0) + _fills("d2", T0 + timedelta(hours=1))
    await _seed(mongo, fills, [_mongo_decision("d1"), _mongo_decision("d2")])
    batches = []
    real = mongo.find_filtered

    async def spy(collection, **kwargs):
        if collection == "cio_decisions":
            batches.append(kwargs["filters"]["decision_id"]["$in"])
        return await real(collection, **kwargs)

    mongo.find_filtered = spy
    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=SimpleNamespace(engine=_engine())
    )
    assert sorted(r["decision_id"] for r in report["records"]) == ["d1", "d2"]
    assert batches == [["d1"], ["d2"]]


def _failing_decision_reads(mongo, calls):
    real = mongo.find_filtered

    async def failing(collection, **kwargs):
        if collection == "cio_decisions":
            calls.append(kwargs)
            raise DatabaseError("The read operation timed out")
        return await real(collection, **kwargs)

    mongo.find_filtered = failing


@pytest.mark.asyncio
async def test_a_failed_mongo_batch_stops_the_read_and_mysql_serves_the_rest(
    monkeypatch,
):
    monkeypatch.setattr(calibration, "MYSQL_DECISION_BATCH_SIZE", 1)
    mongo = _mongo()
    ids = ["d1", "d2", "d3"]
    fills = [
        row for i, d in enumerate(ids) for row in _fills(d, T0 + timedelta(hours=i))
    ]
    await _seed(mongo, fills)
    calls = []
    _failing_decision_reads(mongo, calls)
    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=SimpleNamespace(engine=_engine([_row(d) for d in ids]))
    )
    assert len(calls) == 1
    assert sorted(r["decision_id"] for r in report["records"]) == ids


@pytest.mark.asyncio
async def test_a_failed_mongo_read_with_a_lagging_mysql_is_a_partial_history():
    mongo = _mongo()
    await _seed(mongo, _fills("d1", T0))
    _failing_decision_reads(mongo, [])
    adapter = _mysql(_fills("d1", T0))
    adapter.engine = _engine()  # MySQL has not copied the decision d1 yet
    with pytest.raises(calibration.CalibrationHistoryUnavailable):
        await calibration.get_calibration_records(
            mongo, mysql_adapter=adapter, strict_history=True
        )
    report = await calibration.get_calibration_records(mongo, mysql_adapter=adapter)
    assert report["history_unavailable"] is True


@pytest.mark.asyncio
async def test_the_mongo_decision_read_filters_on_the_executed_action():
    mongo = _mongo()
    await _seed(
        mongo,
        _fills("d1", T0),
        [_mongo_decision("d1", action="hold")],
    )
    calls = []
    real = mongo.find_filtered

    async def spy(collection, **kwargs):
        if collection == "cio_decisions":
            calls.append(kwargs)
        return await real(collection, **kwargs)

    mongo.find_filtered = spy
    report = await calibration.get_calibration_records(
        mongo, mysql_adapter=SimpleNamespace(engine=_engine())
    )
    assert calls[0]["filters"]["action"] == calibration._executed_action_filter()
    assert report["records"] == []
