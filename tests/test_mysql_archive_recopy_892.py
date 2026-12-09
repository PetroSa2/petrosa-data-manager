"""pnl_events and funding_rates never expire from Mongo before a MySQL copy exists (#892)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import DataError

from data_manager.consumer.pnl_consumer import PnlConsumer
from data_manager.db.base_adapter import DatabaseError
from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.maintenance.mysql_archive_recopy import MysqlArchiveRecopy
from data_manager.models.pnl_event import PnlEvent
from data_manager.persistence_registry import ttl_policy_for_collection

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
COPIED = {"mysql_copied_at": {"$exists": True}}


class FakeMysql:
    """Upsert on the row key, like the real adapter; can fail or reject chosen rows."""

    def __init__(self):
        self.rows: dict[str, object] = {}
        self.down = False
        self.failed_rows = 0
        self.reject: set[str] = set()
        self.fail_quietly: set[str] = set()
        self.transient: set[str] = set()
        self.calls = 0

    @staticmethod
    def _key(model):
        return getattr(model, "id", None) or f"{model.decision_id}:{model.pnl_kind}"

    def write(self, models, collection, **kwargs):
        self.calls += 1
        if self.down:
            raise ConnectionError("mysql is down")
        if len(models) == 1 and self._key(models[0]) in self.transient:
            raise ConnectionError("mysql blipped on this row")
        if any(self._key(m) in self.reject for m in models):
            raise DatabaseError("Error in MySQL write: Data too long") from DataError(
                "INSERT", {}, Exception("1406 Data too long for column 'id'")
            )
        if self.failed_rows or any(self._key(m) in self.fail_quietly for m in models):
            return SimpleNamespace(
                inserted=0, duplicates=0, failed=self.failed_rows or len(models)
            )
        for model in models:
            self.rows[self._key(model)] = model
        return SimpleNamespace(inserted=len(models), duplicates=0, failed=0)


class _Cursor:
    def __init__(self, found):
        self.found = found

    def sort(self, field, direction=1):
        # BSON order: strings sort before dates.
        self.found.sort(
            key=lambda d: (not isinstance(d[field], str), str(d[field])),
            reverse=direction < 0,
        )
        return self

    def limit(self, n):
        self.found = self.found[:n]
        return self

    async def to_list(self, length=None):
        return list(self.found)


class FakeCollection:
    def __init__(self, documents):
        self.documents = documents
        self.queries = []

    def find(self, query, **kwargs):
        self.queries.append(query)
        skipped = set(query.get("_id", {}).get("$nin", []))

        def old(ts):
            for branch in query["$or"]:
                cond = branch["timestamp"]
                is_str = cond.get("$type") == "string"
                if isinstance(ts, str) == is_str and ts < cond["$lt"]:
                    return True
            return False

        return _Cursor(
            [
                d
                for d in self.documents
                if "mysql_copied_at" not in d
                and old(d["timestamp"])
                and d["_id"] not in skipped
            ]
        )

    async def update_many(self, query, update):
        for document in self.documents:
            if document["_id"] in query["_id"]["$in"] and (
                "mysql_copied_at" not in document
            ):
                document.update(update["$set"])

    async def update_one(self, query, update):
        await self.update_many({**query, "_id": {"$in": [query["_id"]]}}, update)


def _pnl_doc(key, age_seconds, **extra):
    return {
        "_id": f"{key}:closed:1",
        "decision_id": key,
        "strategy_id": "s",
        "pnl_kind": "closed",
        "timestamp": NOW - timedelta(seconds=age_seconds),
        **extra,
    }


def _funding_doc(symbol, age_seconds, **extra):
    return {
        "_id": f"oid-{symbol}",
        "symbol": symbol,
        "timestamp": NOW - timedelta(seconds=age_seconds),
        "funding_rate": 0.0001,
        **extra,
    }


def _job(collection, documents, mysql):
    coll = FakeCollection(documents)
    manager = SimpleNamespace(
        mongodb_adapter=SimpleNamespace(db={collection: coll}), mysql_adapter=mysql
    )
    return MysqlArchiveRecopy(manager, collection), coll


def _expires(document, policy):
    """What Mongo's TTL monitor may delete: the partial filter must match the document."""
    flt = policy.partial_filter_expression or {}
    return all((field in document) == cond["$exists"] for field, cond in flt.items())


@pytest.mark.parametrize("collection", ["pnl_events", "funding_rates"])
def test_ttl_is_gated_on_mysql_copied_at(collection):
    policy = ttl_policy_for_collection(collection)
    assert policy.partial_filter_expression == COPIED
    assert policy.seconds == 30 * 86400
    assert not _expires({"_id": "x"}, policy)
    assert _expires({"_id": "x", "mysql_copied_at": NOW}, policy)


def test_signals_ttl_is_unchanged():
    assert ttl_policy_for_collection("signals").partial_filter_expression is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("collection", "make"), [("pnl_events", _pnl_doc), ("funding_rates", _funding_doc)]
)
async def test_failed_copy_is_retried_until_it_lands_and_doc_never_expires_before(
    collection, make
):
    old, fresh, done = make("a", 3600), make("b", 10), make("c", 3600)
    done["_id"] += "-done"
    done["mysql_copied_at"] = NOW
    documents = [old, fresh, done]
    mysql = FakeMysql()
    job, _ = _job(collection, documents, mysql)
    policy = ttl_policy_for_collection(collection)

    mysql.down = True
    with pytest.raises(ConnectionError):
        await job.run_once(now=NOW)
    assert "mysql_copied_at" not in old
    assert not _expires(old, policy)

    mysql.down = False
    mysql.failed_rows = 1  # MySQL answers but reports a failed row
    assert await job.run_once(now=NOW) == 0  # rejected row is skipped, not stamped
    assert "mysql_copied_at" not in old
    assert not _expires(old, policy)

    mysql.failed_rows = 0
    job._skip.clear()  # a restart retries the skipped row
    assert await job.run_once(now=NOW) == 1
    assert len(mysql.rows) == 1
    assert "mysql_copied_at" in old
    assert _expires(old, policy)
    assert (
        "mysql_copied_at" not in fresh
    )  # inside the grace period: left to the live write

    assert await job.run_once(now=NOW) == 0  # stamped documents are not read again
    assert mysql.calls == 4  # down, batch, row (rejected), landed


@pytest.mark.asyncio
async def test_failed_rows_reported_by_mysql_are_not_stamped():
    old = _pnl_doc("a", 3600)
    mysql = FakeMysql()
    mysql.failed_rows = 1
    job, _ = _job("pnl_events", [old], mysql)

    assert await job.run_once(now=NOW) == 0
    assert "mysql_copied_at" not in old
    assert old["_id"] in job._skip


@pytest.mark.asyncio
async def test_funding_batch_with_quietly_failed_row_stamps_the_good_ones():
    docs = [_funding_doc(s, 3600) for s in ("A", "BAD", "C")]
    bad_key = f"BAD:{docs[1]['timestamp'].isoformat()}"
    mysql = FakeMysql()
    mysql.fail_quietly = {bad_key}  # write returns failed=len(rows), no exception
    job, _ = _job("funding_rates", docs, mysql)

    assert await job.run_once(now=NOW) == 2
    assert "mysql_copied_at" in docs[0] and "mysql_copied_at" in docs[2]
    assert "mysql_copied_at" not in docs[1]
    assert docs[1]["_id"] in job._skip
    assert await job.run_once(now=NOW) == 0


@pytest.mark.asyncio
async def test_old_documents_without_the_stamp_are_copied_not_kept_forever():
    docs = [_funding_doc(f"S{i}", 40 * 86400) for i in range(3)]
    mysql = FakeMysql()
    job, _ = _job("funding_rates", docs, mysql)

    assert await job.run_once(now=NOW) == 3
    assert all("mysql_copied_at" in d for d in docs)
    assert set(mysql.rows) == {
        f"S{i}:{d['timestamp'].isoformat()}" for i, d in enumerate(docs)
    }


@pytest.mark.asyncio
async def test_string_timestamps_older_than_cutoff_are_copied_with_a_real_datetime():
    old = _funding_doc("OLD", 0, timestamp="2026-01-01T08:00:00+00:00")
    naive = _funding_doc("NAIVE", 0, timestamp="2026-01-01T16:00:00")
    new = _funding_doc("NEW", 0, timestamp=(NOW - timedelta(seconds=10)).isoformat())
    date = _funding_doc("DATE", 40 * 86400)
    mysql = FakeMysql()
    job, _ = _job("funding_rates", [old, naive, new, date], mysql)

    assert await job.run_once(now=NOW) == 3
    assert "mysql_copied_at" in old and "mysql_copied_at" in naive
    assert "mysql_copied_at" in date and "mysql_copied_at" not in new
    assert isinstance(old["timestamp"], str)  # Mongo document is not rewritten
    row = mysql.rows["OLD:2026-01-01T08:00:00+00:00"]
    assert row.timestamp == datetime(2026, 1, 1, 8, tzinfo=UTC)
    assert mysql.rows["NAIVE:2026-01-01T16:00:00+00:00"].timestamp.tzinfo is UTC


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        # The live funding_rates format: an offset followed by a trailing 'Z'.
        (
            "2026-01-01T00:05:11.002000+00:00Z",
            datetime(2026, 1, 1, 0, 5, 11, 2000, tzinfo=UTC),
        ),
        ("2026-01-01T08:00:00+00:00Z", datetime(2026, 1, 1, 8, tzinfo=UTC)),
        ("2026-01-01T08:00:00Z", datetime(2026, 1, 1, 8, tzinfo=UTC)),
        ("2026-01-01T08:00:00.500Z", datetime(2026, 1, 1, 8, 0, 0, 500000, tzinfo=UTC)),
        ("2026-01-01T08:00:00+00:00", datetime(2026, 1, 1, 8, tzinfo=UTC)),
        ("2026-01-01T10:00:00+02:00", datetime(2026, 1, 1, 8, tzinfo=UTC)),
        ("2026-01-01T08:00:00", datetime(2026, 1, 1, 8, tzinfo=UTC)),
    ],
)
async def test_stored_string_formats_parse_to_utc_and_copy(stored, expected):
    doc = _funding_doc("S", 0, timestamp=stored)
    mysql = FakeMysql()
    job, _ = _job("funding_rates", [doc], mysql)

    assert await job.run_once(now=NOW) == 1
    assert "mysql_copied_at" in doc and doc["timestamp"] == stored
    (row,) = mysql.rows.values()
    assert row.timestamp == expected and row.timestamp.utcoffset() == timedelta(0)
    assert row.id == f"S:{expected.isoformat()}"


@pytest.mark.asyncio
async def test_malformed_string_timestamp_is_skipped_and_the_batch_goes_on():
    bad = _funding_doc("BAD", 0, timestamp="2026-01-01Tnot-a-time")
    good = _funding_doc("GOOD", 0, timestamp="2026-01-01T08:00:00+00:00Z")
    mysql = FakeMysql()
    job, coll = _job("funding_rates", [bad, good], mysql)

    assert await job.run_once(now=NOW) == 1
    assert "mysql_copied_at" in good and "mysql_copied_at" not in bad
    assert await job.run_once(now=NOW) == 0
    assert coll.queries[-1]["_id"] == {"$nin": ["oid-BAD"]}


@pytest.mark.asyncio
async def test_rejected_row_is_isolated_and_skipped_others_copy():
    bad, good = _pnl_doc("bad", 3600), _pnl_doc("good", 3600)
    mysql = FakeMysql()
    mysql.reject = {"bad:closed"}
    job, coll = _job("pnl_events", [bad, good], mysql)

    assert await job.run_once(now=NOW) == 1
    assert "mysql_copied_at" in good
    assert "mysql_copied_at" not in bad  # kept in Mongo, so it never expires
    assert await job.run_once(now=NOW) == 0
    assert coll.queries[-1]["_id"] == {"$nin": [bad["_id"]]}


@pytest.mark.asyncio
async def test_transient_row_error_after_permanent_batch_error_is_retried_not_skipped():
    good1, bad = _pnl_doc("good1", 5000), _pnl_doc("bad", 4000)
    flaky, good2 = _pnl_doc("flaky", 3000), _pnl_doc("good2", 2000)
    mysql = FakeMysql()
    mysql.reject = {
        "bad:closed"
    }  # batch fails permanently, so rows are retried one by one
    mysql.transient = {"flaky:closed"}  # then this row's own write fails transiently
    job, _ = _job("pnl_events", [good1, bad, flaky, good2], mysql)

    with pytest.raises(ConnectionError):
        await job.run_once(now=NOW)
    assert "mysql_copied_at" in good1
    assert "mysql_copied_at" not in flaky
    assert job._skip == {bad["_id"]}  # the transient row is not skipped

    mysql.transient = set()  # next run: the flaky row and the rest land
    assert await job.run_once(now=NOW) == 2
    assert "mysql_copied_at" in flaky and "mysql_copied_at" in good2
    assert "mysql_copied_at" not in bad
    assert job._skip == {bad["_id"]}


@pytest.mark.asyncio
async def test_invalid_document_is_skipped_without_blocking_the_batch():
    broken = _funding_doc("X", 3600)
    del broken["funding_rate"]
    good = _funding_doc("Y", 3600)
    job, _ = _job("funding_rates", [broken, good], FakeMysql())

    assert await job.run_once(now=NOW) == 1
    assert "mysql_copied_at" not in broken
    assert "mysql_copied_at" in good


@pytest.mark.asyncio
async def test_no_mysql_adapter_copies_nothing_and_stamps_nothing():
    old = _pnl_doc("a", 3600)
    job, _ = _job("pnl_events", [old], None)

    assert await job.run_once(now=NOW) == 0
    assert "mysql_copied_at" not in old


def test_unknown_collection_is_refused():
    with pytest.raises(ValueError) as err:
        MysqlArchiveRecopy(SimpleNamespace(), "signals")
    assert "signals" in str(err.value)


def _live_consumer(collection_doc, mysql):
    coll = FakeCollection([collection_doc])
    db_manager = SimpleNamespace(
        mongodb_adapter=SimpleNamespace(db={"pnl_events": coll}), mysql_adapter=mysql
    )
    consumer = PnlConsumer.__new__(PnlConsumer)
    consumer.db_manager = db_manager
    return consumer


def _event():
    return PnlEvent(decision_id="a", strategy_id="s", timestamp=NOW, pnl_kind="closed")


@pytest.mark.asyncio
async def test_live_write_stamps_only_after_mysql_succeeds():
    doc = _pnl_doc("a", 0)
    mysql = FakeMysql()
    consumer = _live_consumer(doc, mysql)

    mysql.failed_rows = 1
    await consumer._dual_write_mysql(_event(), doc["_id"])
    assert "mysql_copied_at" not in doc

    mysql.failed_rows = 0
    mysql.down = True
    await consumer._dual_write_mysql(_event(), doc["_id"])
    assert "mysql_copied_at" not in doc

    mysql.down = False
    await consumer._dual_write_mysql(_event(), doc["_id"])
    assert "mysql_copied_at" in doc


@pytest.mark.asyncio
@pytest.mark.parametrize("collection", ["pnl_events", "funding_rates"])
async def test_existing_plain_ttl_index_is_replaced_by_the_gated_one(collection):
    """At deploy, ensure_indexes drops the ungated TTL index and creates the gated one."""
    field = "_ttl_inserted_at" if collection == "pnl_events" else "timestamp"
    old_ttl = {"key": {field: 1}, "expireAfterSeconds": 30 * 86400}
    coll = MagicMock()
    coll.index_information = AsyncMock(return_value={"application_ttl": old_ttl})
    coll.drop_index = AsyncMock()
    coll.create_indexes = AsyncMock()
    coll.aggregate.return_value.to_list = AsyncMock(return_value=[])
    adapter = MongoDBAdapter.__new__(MongoDBAdapter)
    adapter._connected = True
    adapter.db = MagicMock()
    adapter.db.__getitem__ = MagicMock(return_value=coll)

    await adapter.ensure_indexes(collection)

    coll.drop_index.assert_awaited_once_with("application_ttl")
    created = [
        ix.document
        for ix in coll.create_indexes.call_args.args[0]
        if "expireAfterSeconds" in ix.document
    ]
    assert len(created) == 1
    assert created[0]["key"] == {field: 1}
    assert created[0]["partialFilterExpression"] == COPIED


class EventKeyMysql(FakeMysql):
    """Keys pnl rows like MySQLAdapter: ``event_key`` when set, else decision:kind:timestamp micros."""

    @staticmethod
    def _key(model):
        record = model.model_dump()
        if record.get("event_key"):
            return record["event_key"]
        micros = int(record["timestamp"].timestamp() * 1_000_000)
        return f"{record['decision_id']}:{record['pnl_kind']}:{micros}"


@pytest.mark.asyncio
async def test_two_pnl_rows_of_one_decision_at_one_instant_are_two_mysql_rows():
    """#1034: the recopy keys pnl rows by the Mongo _id, which carries the source fill digest."""
    at = NOW - timedelta(seconds=40 * 86400)
    docs = [
        {**_pnl_doc("d1", 0), "_id": f"d1:closed:1:{digest}", "timestamp": at}
        for digest in ("aaaa", "bbbb")
    ]
    mysql = EventKeyMysql()
    job, _ = _job("pnl_events", docs, mysql)

    assert await job.run_once(now=NOW) == 2
    assert sorted(mysql.rows) == ["d1:closed:1:aaaa", "d1:closed:1:bbbb"]
    assert all("mysql_copied_at" in d for d in docs)
