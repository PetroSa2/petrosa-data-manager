"""Re-copy of Mongo execution_events without mysql_copied_at, insert-only on event_key (#914)."""

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from data_manager.consumer import execution_events_consumer as mod
from data_manager.consumer.execution_events_consumer import (
    ExecutionEventsConsumer,
    ExecutionEventsRecopy,
)
from data_manager.models.execution_event import ExecutionEvent

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


class FakeMysql:
    """Insert-only on event_key, like MySQLAdapter.write(insert_only=True)."""

    def __init__(self, fail=False, fail_rows=0):
        self.rows: dict[str, object] = {}
        self.fail = fail
        self.fail_rows = fail_rows
        self.calls = 0

    def write(self, events, collection, insert_only=False, natural_key=None):
        self.calls += 1
        if self.fail:
            raise ConnectionError("mysql is down")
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

    def find(self, query, **kwargs):
        self.queries.append(query)
        cutoff = query["received_at"]["$lt"]
        skipped = set(query.get("_id", {}).get("$nin", []))
        found = [
            d
            for d in self.documents
            if "mysql_copied_at" not in d
            and d["received_at"] < cutoff
            and d["_id"] not in skipped
        ]
        found.sort(key=lambda d: d["timestamp"])
        return _Cursor(found)

    async def update_many(self, query, update):
        for document in self.documents:
            if (
                document["_id"] in query["_id"]["$in"]
                and "mysql_copied_at" not in document
            ):
                document.update(update["$set"])


class _Cursor:
    def __init__(self, found):
        self.found = found

    def sort(self, *_):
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

    with pytest.raises(RuntimeError):
        await ExecutionEventsRecopy(manager).run_once(now=NOW)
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
    assert collection.queries[1]["_id"] == {"$nin": ["bad:filled"]}

    manager.mysql_adapter = None
    assert await job.run_once(now=NOW) == 0
    event = ExecutionEvent(
        strategy_id="s", order_id="o", event_type="filled", timestamp=NOW
    )
    await ExecutionEventsConsumer(db_manager=manager)._dual_write_mysql(event)
    assert len(collection.queries) == 2
