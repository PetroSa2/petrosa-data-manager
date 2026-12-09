"""Re-copy of Mongo execution_events without mysql_copied_at, insert-only on event_key (#914)."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import DataError, IntegrityError, OperationalError

from data_manager.consumer import execution_events_consumer as mod
from data_manager.consumer.execution_events_consumer import (
    ExecutionEventsConsumer,
    ExecutionEventsRecopy,
)
from data_manager.db.base_adapter import DatabaseError
from data_manager.models.execution_event import ExecutionEvent

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


class FakeMysql:
    """Insert-only on event_key, like MySQLAdapter.write(insert_only=True)."""

    def __init__(self, fail=False, fail_rows=0):
        self.rows: dict[str, object] = {}
        self.fail = fail
        self.fail_rows = fail_rows
        self.calls = 0
        self.reject: set[str] = set()
        self.reject_as_failed = False
        self.outage: set[str] = set()
        self.spare_flags: list[bool] = []

    def write(
        self,
        events,
        collection,
        insert_only=False,
        natural_key=None,
        data_errors_spare_breaker=False,
    ):
        self.calls += 1
        self.spare_flags.append(data_errors_spare_breaker)
        if self.fail:
            raise ConnectionError("mysql is down")
        if any(e.event_key in self.reject for e in events):
            if self.reject_as_failed:
                return SimpleNamespace(inserted=0, duplicates=0, failed=len(events))
            raise DatabaseError("Error in MySQL write: Data too long") from DataError(
                "INSERT", {}, Exception("1406 Data too long for column 'event_key'")
            )
        if any(e.event_key in self.outage for e in events):
            raise DatabaseError("Error in MySQL write: lost connection") from (
                OperationalError("INSERT", {}, Exception("2013 lost connection"))
            )
        assert insert_only and natural_key == "event_key"
        assert collection == "execution_events"
        inserted = 0
        for event in events:
            if event.event_key not in self.rows:
                self.rows[event.event_key] = event
                inserted += 1
        return SimpleNamespace(
            inserted=inserted, duplicates=len(events) - inserted, failed=self.fail_rows
        )


class FakeCollection:
    def __init__(self, documents):
        self.documents = documents
        self.queries = []
        self.cursors = []
        self.indexes = []
        self.index_error = None

    async def create_index(self, keys, **kwargs):
        if self.index_error:
            raise self.index_error
        self.indexes.append((keys, kwargs))

    def find(self, query, **kwargs):
        self.queries.append(query)
        skipped = set(query.get("_id", {}).get("$nin", []))
        if query["received_at"] is None:  # the timestamp fallback (#893)
            cursor = _Cursor(
                [
                    d
                    for d in self.documents
                    if "mysql_copied_at" not in d
                    and d.get("received_at") is None
                    and d["timestamp"] < query["timestamp"]["$lt"]
                    and d["_id"] not in skipped
                ]
            )
            self.cursors.append(cursor)
            return cursor
        cutoff = query["received_at"]["$lt"]
        floor = query["received_at"].get("$gte")
        found = [
            d
            for d in self.documents
            if "mysql_copied_at" not in d
            and d.get("received_at") is not None
            and d["received_at"] < cutoff
            and d["_id"] not in skipped
            and (floor is None or d["received_at"] >= floor)
        ]
        cursor = _Cursor(found)
        self.cursors.append(cursor)
        return cursor

    async def update_many(self, query, update):
        for document in self.documents:
            unstamped_only = query.get("mysql_copied_at") == {"$exists": False}
            if document["_id"] in query["_id"]["$in"] and (
                not unstamped_only or "mysql_copied_at" not in document
            ):
                document.update(update["$set"])


class _Cursor:
    def __init__(self, found):
        self.found = found

    def sort(self, field, direction=1):
        self.sort_args = (field, direction)
        self.found.sort(key=lambda d: d[field], reverse=direction < 0)
        return self

    def batch_size(self, n):
        self.batch = n
        return self

    def limit(self, n):
        self.found = self.found[:n]
        return self

    async def to_list(self, length=None):
        return list(self.found)


def _document(key, age_seconds, **extra):
    when = NOW - timedelta(seconds=age_seconds)
    return {
        "_id": key,
        "decision_id": "d",
        "strategy_id": "s",
        "order_id": key.split(":")[0],
        "event_type": "filled",
        "timestamp": when,
        "received_at": when,
        "payload": {},
        **extra,
    }


def _manager(documents, mysql):
    collection = FakeCollection(documents)
    mongo = SimpleNamespace(db={"execution_events": collection})
    return SimpleNamespace(mongodb_adapter=mongo, mysql_adapter=mysql), collection


@pytest.mark.asyncio
async def test_unstamped_document_older_than_grace_is_copied_and_stamped_once():
    old, fresh = _document("o1:filled", 3600), _document("o2:filled", 10)
    mysql = FakeMysql()
    manager, _ = _manager([old, fresh], mysql)
    job = ExecutionEventsRecopy(manager)

    assert await job.run_once(now=NOW) == 1
    assert list(mysql.rows) == ["o1:filled"]
    stamped = old["mysql_copied_at"]
    assert "mysql_copied_at" not in fresh

    assert await job.run_once(now=NOW) == 0
    assert mysql.calls == 1
    assert old["mysql_copied_at"] == stamped


@pytest.mark.asyncio
async def test_batch_is_bounded_oldest_first(monkeypatch):
    monkeypatch.setattr(mod, "RECOPY_BATCH", 2)
    docs = [_document(f"o{i}:filled", 4000 - i) for i in range(5)]
    mysql = FakeMysql()
    manager, _ = _manager(docs, mysql)

    assert await ExecutionEventsRecopy(manager).run_once(now=NOW) == 2
    assert list(mysql.rows) == ["o0:filled", "o1:filled"]


@pytest.mark.asyncio
async def test_two_runs_on_two_pods_leave_one_row_and_keep_first_stamp():
    doc = _document("o1:filled", 3600)
    mysql = FakeMysql()
    manager, _ = _manager([doc], mysql)
    await ExecutionEventsRecopy(manager).run_once(now=NOW)
    first = doc["mysql_copied_at"]
    del doc["mysql_copied_at"]  # the second pod read it before the first stamped
    await ExecutionEventsRecopy(manager).run_once(now=NOW)

    assert len(mysql.rows) == 1
    assert doc["mysql_copied_at"] >= first


@pytest.mark.asyncio
async def test_a_copy_keeps_an_existing_stamp():
    first = NOW - timedelta(days=1)
    doc = _document("o1:filled", 3600, mysql_copied_at=first)
    manager, _ = _manager([doc], FakeMysql())
    event = ExecutionEvent(
        strategy_id="s", order_id="o1", event_type="filled", timestamp=NOW
    )
    await mod.copy_events_to_mysql(manager, [("o1:filled", event)])
    assert doc["mysql_copied_at"] == first


@pytest.mark.asyncio
async def test_recopy_uses_the_mongo_id_as_event_key():
    doc = _document("idem-1:filled", 3600, order_id="")
    mysql = FakeMysql()
    manager, _ = _manager([doc], mysql)
    await ExecutionEventsRecopy(manager).run_once(now=NOW)

    assert list(mysql.rows) == ["idem-1:filled"]


@pytest.mark.asyncio
async def test_mysql_down_leaves_no_stamp_and_loop_logs_error(monkeypatch, caplog):
    doc = _document("o1:filled", 3600)
    mysql = FakeMysql(fail=True)
    manager, _ = _manager([doc], mysql)
    job = ExecutionEventsRecopy(manager)
    monkeypatch.setattr(mod, "RECOPY_INTERVAL_SECONDS", 0)

    with pytest.raises(ConnectionError):
        await job.run_once(now=NOW)
    assert "mysql_copied_at" not in doc

    async def stop_after_one_pass(_):
        job.running = False

    monkeypatch.setattr(mod.asyncio, "sleep", stop_after_one_pass)
    with caplog.at_level(logging.ERROR):
        await job.start()
    assert any(
        r.levelno == logging.ERROR
        and "ConnectionError: mysql is down" in r.getMessage()
        for r in caplog.records
    )
    assert "mysql_copied_at" not in doc


@pytest.mark.asyncio
async def test_failed_rows_in_the_write_result_are_not_stamped():
    doc = _document("o1:filled", 3600)
    manager, _ = _manager([doc], FakeMysql(fail_rows=1))

    assert await ExecutionEventsRecopy(manager).run_once(now=NOW) == 0
    assert "mysql_copied_at" not in doc


@pytest.mark.asyncio
async def test_follower_does_nothing(monkeypatch):
    mysql = FakeMysql()
    manager, _ = _manager([_document("o1:filled", 3600)], mysql)
    job = ExecutionEventsRecopy(
        manager, leader_election=SimpleNamespace(is_leader=False)
    )

    async def stop(_):
        job.running = False

    monkeypatch.setattr(mod.asyncio, "sleep", stop)
    await job.start()
    assert mysql.calls == 0


@pytest.mark.asyncio
async def test_invalid_document_is_skipped_and_does_not_block_the_batch(caplog):
    bad = _document("bad:filled", 7000)
    del bad["strategy_id"]
    good = _document("o1:filled", 3600)
    mysql = FakeMysql()
    manager, _ = _manager([bad, good], mysql)
    job = ExecutionEventsRecopy(manager)

    with caplog.at_level(logging.ERROR):
        assert await job.run_once(now=NOW) == 1
    assert list(mysql.rows) == ["o1:filled"]
    assert "bad:filled" in caplog.text
    assert "mysql_copied_at" not in bad


@pytest.mark.asyncio
async def test_redelivered_event_does_not_overwrite_the_mysql_row():
    mysql = FakeMysql()
    doc = _document("o1:filled", 60)
    manager, _ = _manager([doc], mysql)
    consumer = ExecutionEventsConsumer(db_manager=manager)
    first = ExecutionEvent(
        decision_id="d",
        strategy_id="s",
        order_id="o1",
        event_type="filled",
        timestamp=NOW,
        price=1.0,
    )
    again = first.model_copy(update={"price": 2.0})

    await consumer._dual_write_mysql(first, "o1:filled")
    await consumer._dual_write_mysql(again, "o1:filled")

    assert len(mysql.rows) == 1
    # the live writer keeps the breaker's normal accounting
    assert mysql.spare_flags == [False, False]
    assert mysql.rows["o1:filled"].price == 1.0


@pytest.mark.asyncio
async def test_dual_write_failure_logs_error_and_does_not_stamp(caplog):
    doc = _document("o1:filled", 60)
    manager, _ = _manager([doc], FakeMysql(fail=True))
    consumer = ExecutionEventsConsumer(db_manager=manager)
    event = ExecutionEvent(
        decision_id="d",
        strategy_id="s",
        order_id="o1",
        event_type="filled",
        timestamp=NOW,
    )

    with caplog.at_level(logging.ERROR):
        await consumer._dual_write_mysql(event, "o1:filled")
    assert "dual-write failed" in caplog.text
    assert "mysql_copied_at" not in doc


@pytest.mark.asyncio
async def test_without_mysql_nothing_runs_and_the_skipped_ids_are_excluded_next_time():
    bad = _document("bad:filled", 7000)
    del bad["strategy_id"]
    mysql = FakeMysql()
    manager, collection = _manager([bad], mysql)
    job = ExecutionEventsRecopy(manager)

    assert job._is_leader() is True
    assert await job.run_once(now=NOW) == 0
    assert await job.run_once(now=NOW) == 0
    scans = [q for q in collection.queries if q["received_at"] is not None]
    assert scans[1]["_id"] == {"$nin": ["bad:filled"]}

    manager.mysql_adapter = None
    assert await job.run_once(now=NOW) == 0
    event = ExecutionEvent(
        strategy_id="s", order_id="o", event_type="filled", timestamp=NOW
    )
    await ExecutionEventsConsumer(db_manager=manager)._dual_write_mysql(event)
    assert (
        len(collection.queries) == 4
    )  # two runs, each a scan plus the timestamp fallback


def _recopy_counter(reason):
    return mod.metrics.EXECUTION_EVENTS_RECOPY_SKIPPED.labels(
        reason=reason
    )._value.get()


@pytest.mark.asyncio
async def test_oldest_received_first_even_when_event_time_order_differs(monkeypatch):
    monkeypatch.setattr(mod, "RECOPY_BATCH", 2)
    docs = [_document(f"o{i}:filled", 4000 - i * 100) for i in range(4)]
    docs[0]["timestamp"] = NOW  # newest event time, oldest receipt
    docs.reverse()
    mysql = FakeMysql()
    manager, collection = _manager(docs, mysql)

    assert await ExecutionEventsRecopy(manager).run_once(now=NOW) == 2
    assert list(mysql.rows) == ["o0:filled", "o1:filled"]
    cursor = collection.cursors[0]
    assert cursor.sort_args == ("received_at", 1)
    assert cursor.batch == 2


@pytest.mark.asyncio
async def test_event_key_of_a_persisted_event_is_what_recopy_and_dual_write_use():
    stored = []

    class Coll:
        async def insert_one(self, doc):
            stored.append(doc)

    mysql = FakeMysql()
    manager = SimpleNamespace(
        mongodb_adapter=SimpleNamespace(
            db={"execution_events": Coll()}, _prepare_for_bson=lambda d: d
        ),
        mysql_adapter=mysql,
    )
    consumer = ExecutionEventsConsumer(db_manager=manager)
    with_order = ExecutionEvent(
        decision_id="d",
        strategy_id="s",
        order_id="o9",
        event_type="filled",
        timestamp=NOW,
    )
    no_order = ExecutionEvent(
        decision_id="d",
        strategy_id="s",
        order_id="",
        event_type="rejected",
        timestamp=NOW,
        reason="why",
        payload={},
    )
    assert await consumer._persist(with_order) is True
    assert await consumer._persist(no_order) is True
    await asyncio.gather(*consumer._mysql_persist_tasks)

    assert [d["_id"] for d in stored] == [
        "o9:filled",
        f"s:rejected:{NOW.isoformat()}:why:rejected",
    ]
    assert list(mysql.rows) == [d["_id"] for d in stored]


@pytest.mark.asyncio
async def test_a_row_mysql_rejects_is_skipped_once_and_the_rest_are_copied(caplog):
    before = _recopy_counter("mysql_rejected")
    docs = [_document(f"o{i}:filled", 4000 - i) for i in range(3)]
    mysql = FakeMysql()
    mysql.reject = {"o0:filled"}
    manager, collection = _manager(docs, mysql)
    job = ExecutionEventsRecopy(manager)

    with caplog.at_level(logging.ERROR):
        assert await job.run_once(now=NOW) == 2
    assert sorted(mysql.rows) == ["o1:filled", "o2:filled"]
    assert "mysql_copied_at" not in docs[0] and "mysql_copied_at" in docs[1]
    errors = [r for r in caplog.records if "o0:filled" in r.getMessage()]
    assert len(errors) == 1 and "DatabaseError" in errors[0].getMessage()
    assert "Data too long" in errors[0].getMessage()
    assert _recopy_counter("mysql_rejected") == before + 1

    caplog.clear()
    assert await job.run_once(now=NOW) == 0
    scan = [q for q in collection.queries if q["received_at"] is not None][-1]
    assert scan["received_at"]["$gte"] == docs[0]["received_at"]
    assert scan["_id"] == {"$nin": ["o0:filled"]}
    assert not caplog.records
    assert docs[0] == {k: v for k, v in docs[0].items() if k != "mysql_copied_at"}


@pytest.mark.asyncio
async def test_a_row_reported_as_failed_by_the_write_is_skipped_too():
    docs = [_document("a:filled", 4000), _document("b:filled", 3000)]
    mysql = FakeMysql()
    mysql.reject, mysql.reject_as_failed = {"a:filled"}, True
    manager, _ = _manager(docs, mysql)
    job = ExecutionEventsRecopy(manager)

    assert await job.run_once(now=NOW) == 1
    assert job._cursor_ids == {"a:filled"}
    assert list(mysql.rows) == ["b:filled"]


@pytest.mark.asyncio
async def test_a_lone_rejected_row_is_skipped_but_a_lone_outage_error_is_not():
    doc = _document("a:filled", 4000)
    mysql = FakeMysql()
    mysql.reject, mysql.reject_as_failed = {"a:filled"}, True
    manager, _ = _manager([doc], mysql)
    job = ExecutionEventsRecopy(manager)
    assert await job.run_once(now=NOW) == 0
    assert job._cursor_ids == {"a:filled"}

    down = FakeMysql(fail=True)
    manager, _ = _manager([_document("b:filled", 4000)], down)
    job = ExecutionEventsRecopy(manager)
    with pytest.raises(ConnectionError):
        await job.run_once(now=NOW)
    assert job._cursor is None


@pytest.mark.asyncio
async def test_mysql_down_for_a_whole_batch_skips_nothing():
    docs = [_document(f"o{i}:filled", 4000 - i) for i in range(3)]
    mysql = FakeMysql(fail=True)
    manager, _ = _manager(docs, mysql)
    job = ExecutionEventsRecopy(manager)

    with pytest.raises(ConnectionError):
        await job.run_once(now=NOW)
    assert job._cursor is None
    assert mysql.calls == 1


@pytest.mark.asyncio
async def test_a_tail_of_several_poison_rows_is_skipped_and_logged_once(caplog):
    docs = [_document("good:filled", 5000)] + [
        _document(f"p{i}:filled", 4000 - i) for i in range(5)
    ]
    mysql = FakeMysql()
    mysql.reject = {f"p{i}:filled" for i in range(5)}
    manager, collection = _manager(docs, mysql)
    job = ExecutionEventsRecopy(manager)

    with caplog.at_level(logging.ERROR):
        assert await job.run_once(now=NOW) == 1
        assert len(caplog.records) == 5
        caplog.clear()
        assert await job.run_once(now=NOW) == 0
        assert await job.run_once(now=NOW) == 0
    assert not caplog.records
    assert job._cursor == docs[5]["received_at"]
    assert job._cursor_ids == {"p4:filled"}
    assert collection.cursors[-1].found == []
    assert [d["_id"] for d in docs if "mysql_copied_at" not in d] == [
        f"p{i}:filled" for i in range(5)
    ]


@pytest.mark.asyncio
async def test_more_poison_rows_than_one_batch_do_not_block_later_rows(monkeypatch):
    monkeypatch.setattr(mod, "RECOPY_BATCH", 2)
    docs = [_document(f"p{i}:filled", 6000 - i) for i in range(5)]
    docs.append(_document("good:filled", 1000))
    mysql = FakeMysql()
    mysql.reject = {f"p{i}:filled" for i in range(5)}
    manager, _ = _manager(docs, mysql)
    job = ExecutionEventsRecopy(manager)

    for _ in range(4):
        await job.run_once(now=NOW)
    assert list(mysql.rows) == ["good:filled"]


@pytest.mark.asyncio
async def test_a_mid_batch_outage_poisons_nothing_and_stamps_nothing_past_it(caplog):
    docs = [_document(f"o{i}:filled", 4000 - i) for i in range(4)]
    docs[0]["_id"] = "o0:filled"
    mysql = FakeMysql()
    mysql.reject = {"o0:filled"}
    mysql.outage = {"o1:filled"}
    manager, _ = _manager(docs, mysql)
    job = ExecutionEventsRecopy(manager)

    with pytest.raises(DatabaseError, match="lost connection"):
        await job.run_once(now=NOW)
    assert [("mysql_copied_at" in d) for d in docs] == [False, False, False, False]
    assert job._cursor == docs[0]["received_at"] and job._cursor_ids == {"o0:filled"}
    assert "o1:filled" not in job._cursor_ids

    mysql.outage = set()
    assert await job.run_once(now=NOW) == 3
    assert [("mysql_copied_at" in d) for d in docs] == [False, True, True, True]


@pytest.mark.asyncio
async def test_a_deadlock_on_the_first_row_poisons_nothing():
    docs = [_document(f"o{i}:filled", 4000 - i) for i in range(3)]
    mysql = FakeMysql()
    mysql.outage = {"o0:filled"}
    manager, _ = _manager(docs, mysql)
    job = ExecutionEventsRecopy(manager)

    with pytest.raises(DatabaseError):
        await job.run_once(now=NOW)
    assert job._cursor is None and job._cursor_ids == set()
    assert not any("mysql_copied_at" in d for d in docs)


def _driver_error(kind, code):
    import pymysql.err

    return kind("INSERT", {}, pymysql.err.OperationalError(code, f"mysql {code}"))


@pytest.mark.parametrize(
    ("exc", "permanent"),
    [
        (ConnectionError("down"), False),
        (TimeoutError("slow"), False),
        (ValueError("config"), False),
        (DatabaseError("wrapped"), False),
        (mod.MySqlRejectedRows("rejected"), True),
        (mod.TemporalValueError("bad time"), True),
        (DataError("INSERT", {}, Exception("1366 incorrect value")), True),
        (IntegrityError("INSERT", {}, Exception("1048 column cannot be null")), True),
        (OperationalError("INSERT", {}, Exception("1213 deadlock")), False),
        (OperationalError("INSERT", {}, Exception("1205 lock wait timeout")), False),
        (OperationalError("INSERT", {}, Exception("1040 too many connections")), False),
        (OperationalError("INSERT", {}, Exception("2006 server has gone away")), False),
        (_driver_error(OperationalError, 1292), True),
        (_driver_error(OperationalError, 1411), True),
        (_driver_error(OperationalError, 1264), True),
        (_driver_error(OperationalError, 1265), True),
        (_driver_error(OperationalError, 1406), True),
        (_driver_error(OperationalError, 1366), True),
        (_driver_error(OperationalError, 1213), False),
        (_driver_error(OperationalError, 9999), False),
    ],
)
def test_error_classification(exc, permanent):
    assert mod.is_permanent_row_error(exc) is permanent


def test_a_wrapped_driver_error_is_classified_by_its_cause():
    def wrapped(cause):
        try:
            raise DatabaseError("Error in MySQL write") from cause
        except DatabaseError as exc:
            return exc

    data = DataError("INSERT", {}, Exception("1406 data too long"))
    gone = OperationalError("INSERT", {}, Exception("2013 lost connection"))
    assert mod.is_permanent_row_error(wrapped(data)) is True
    assert mod.is_permanent_row_error(wrapped(gone)) is False


@pytest.mark.asyncio
async def test_invalid_document_is_counted():
    before = _recopy_counter("invalid_document")
    bad = _document("bad:filled", 7000)
    del bad["strategy_id"]
    manager, _ = _manager([bad], FakeMysql())
    await ExecutionEventsRecopy(manager).run_once(now=NOW)
    assert _recopy_counter("invalid_document") == before + 1


@pytest.mark.asyncio
async def test_index_is_ensured_at_start_and_a_failure_logs_error_and_does_not_block(
    monkeypatch, caplog
):
    manager, collection = _manager([], FakeMysql())
    job = ExecutionEventsRecopy(manager)
    collection.index_error = RuntimeError("atlas says no")

    async def stop(_):
        job.running = False

    monkeypatch.setattr(mod.asyncio, "sleep", stop)
    with caplog.at_level(logging.ERROR):
        await job.start()
    assert any(
        r.levelno == logging.ERROR
        and mod.RECOPY_INDEX_NAME in r.getMessage()
        and "RuntimeError: atlas says no" in r.getMessage()
        for r in caplog.records
    )

    collection.index_error = None
    await mod.ensure_recopy_index(manager)
    assert collection.indexes == [
        (
            [("mysql_copied_at", 1), ("received_at", 1)],
            {"name": "mysql_copied_at_received_at", "background": True},
        )
    ]


@pytest.mark.asyncio
async def test_a_full_batch_shortens_the_wait_before_the_next_run(monkeypatch):
    monkeypatch.setattr(mod, "RECOPY_BATCH", 2)
    docs = [_document(f"o{i}:filled", 4000 - i) for i in range(2)]
    manager, _ = _manager(docs, FakeMysql())
    job = ExecutionEventsRecopy(manager)
    waits = []

    async def stop(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            job.running = False

    monkeypatch.setattr(mod.asyncio, "sleep", stop)
    await job.start()
    assert waits == [mod.RECOPY_BACKLOG_PAUSE_SECONDS, mod.RECOPY_INTERVAL_SECONDS]


class _RealAdapterEngine:
    """Engine for a real MySQLAdapter: the key count answers 0, the insert fails per row key."""

    def __init__(self, poison, transient=()):
        self.poison, self.transient, self.inserted = poison, set(transient), []

    def connect(self):
        return self

    def begin(self):
        return self

    def commit(self):
        pass

    def rollback(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, stmt, records=None):
        if records is None:
            return SimpleNamespace(scalar=lambda: 0)
        keys = {r["event_key"] for r in records}
        if keys & self.transient:
            raise _driver_error(OperationalError, 2013)
        if keys & self.poison:
            raise _driver_error(OperationalError, 1292)
        self.inserted.extend(sorted(keys))
        return SimpleNamespace(rowcount=len(records))


def _real_adapter(engine):
    from data_manager.db.mysql_adapter import MySQLAdapter

    adapter = MySQLAdapter("sqlite:///:memory:", role="serving")
    adapter._connected = True
    adapter._ensure_connected = lambda: engine
    adapter._get_table = lambda _collection: _EXECUTION_TABLE
    return adapter


def _execution_table():
    import sqlalchemy as sa

    meta = sa.MetaData()
    return sa.Table(
        "execution_events",
        meta,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("event_key", sa.String(64)),
        sa.Column("decision_id", sa.String(64)),
        sa.Column("strategy_id", sa.String(64)),
        sa.Column("order_id", sa.String(64)),
        sa.Column("event_type", sa.String(64)),
        sa.Column("timestamp", sa.DateTime()),
        sa.Column("payload", sa.JSON()),
        sa.Column("received_at", sa.DateTime()),
    )


_EXECUTION_TABLE = _execution_table()


@pytest.mark.asyncio
async def test_ten_poison_rows_in_a_row_leave_the_shared_breaker_closed(monkeypatch):
    from data_manager.utils.circuit_breaker import CircuitBreakerState

    monkeypatch.setattr(mod, "RECOPY_BATCH", 50)
    docs = [_document("good:filled", 9000)] + [
        _document(f"p{i}:filled", 8000 - i) for i in range(10)
    ]
    engine = _RealAdapterEngine(poison={f"p{i}:filled" for i in range(10)})
    adapter = _real_adapter(engine)
    manager, _ = _manager(docs, adapter)
    live = _document("live:filled", 1)
    breaker = adapter.circuit_breaker

    assert await ExecutionEventsRecopy(manager).run_once(now=NOW) == 1
    assert engine.inserted == ["good:filled"]
    assert breaker.state is CircuitBreakerState.CLOSED
    assert breaker.failure_count == 0
    # a live write right after still goes through
    event = ExecutionEvent(
        **{k: v for k, v in live.items() if k in ExecutionEvent.model_fields}
    )
    result = adapter.write(
        [event], "execution_events", insert_only=True, natural_key="event_key"
    )
    assert result.inserted == 1


@pytest.mark.asyncio
async def test_a_transient_error_still_counts_toward_the_shared_breaker():
    engine = _RealAdapterEngine(poison=set(), transient={"t:filled"})
    adapter = _real_adapter(engine)
    manager, _ = _manager([_document("t:filled", 5000)], adapter)
    with pytest.raises(DatabaseError):
        await ExecutionEventsRecopy(manager).run_once(now=NOW)
    assert adapter.circuit_breaker.failure_count == 1


def test_live_write_data_errors_still_count_toward_the_breaker():
    engine = _RealAdapterEngine(poison={"p:filled"})
    adapter = _real_adapter(engine)
    event = ExecutionEvent(
        **{
            k: v
            for k, v in _document("p:filled", 5).items()
            if k in ExecutionEvent.model_fields
        }
    )
    for _ in range(5):
        with pytest.raises(DatabaseError):
            adapter.write(
                [event], "execution_events", insert_only=True, natural_key="event_key"
            )
    assert adapter.circuit_breaker.state.value == "open"


@pytest.mark.asyncio
async def test_the_recopy_job_asks_the_adapter_to_spare_the_breaker():
    mysql = FakeMysql()
    manager, _ = _manager([_document("a:filled", 5000)], mysql)
    await ExecutionEventsRecopy(manager).run_once(now=NOW)
    assert mysql.spare_flags == [True]


@pytest.mark.asyncio
async def test_document_without_received_at_is_copied_by_timestamp():
    """#893: imported history has no received_at; the recopy falls back to timestamp, so the TTL can expire it."""
    old = _document("o1:filled", 3600)
    del old["received_at"]
    fresh = _document("o2:filled", 10)
    del fresh["received_at"]
    normal = _document("o3:filled", 3600)
    mysql = FakeMysql()
    manager, collection = _manager([old, fresh, normal], mysql)
    job = ExecutionEventsRecopy(manager)

    assert await job.run_once(now=NOW) == 2
    assert sorted(mysql.rows) == ["o1:filled", "o3:filled"]
    assert "mysql_copied_at" in old and "mysql_copied_at" in normal
    assert "mysql_copied_at" not in fresh  # inside the grace period
    assert collection.cursors[-1].sort_args == ("timestamp", 1)


@pytest.mark.asyncio
async def test_timestamp_fallback_waits_for_a_full_received_at_batch(monkeypatch):
    monkeypatch.setattr(mod, "RECOPY_BATCH", 2)
    docs = [_document(f"o{i}:filled", 4000 - i) for i in range(2)]
    legacy = _document("old:filled", 9000)
    del legacy["received_at"]
    manager, collection = _manager([*docs, legacy], FakeMysql())
    job = ExecutionEventsRecopy(manager)

    assert await job.run_once(now=NOW) == 2
    assert len(collection.queries) == 1  # a full batch: no fallback read
    assert await job.run_once(now=NOW) == 1
    assert "mysql_copied_at" in legacy


@pytest.mark.asyncio
async def test_rejected_document_without_received_at_is_skipped_once():
    bad = _document("bad:filled", 3600)
    del bad["received_at"]
    mysql = FakeMysql()
    mysql.reject = {"bad:filled"}
    manager, collection = _manager([bad], mysql)
    job = ExecutionEventsRecopy(manager)

    assert await job.run_once(now=NOW) == 0
    assert job._fallback_skip == {"bad:filled"}
    assert job._cursor is None
    assert await job.run_once(now=NOW) == 0
    assert collection.queries[-1]["_id"] == {"$nin": ["bad:filled"]}
    assert "mysql_copied_at" not in bad
