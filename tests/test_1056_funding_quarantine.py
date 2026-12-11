"""dm#1056: quarantine script, registry TTL guard, dry-run, count stop and rollback."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from data_manager.maintenance import funding_rates_rates_quarantine_1056 as m
from data_manager.persistence_registry import (
    NO_TTL_COLLECTIONS,
    entry_for_collection,
    ttl_policy_for_collection,
)

UNTIL = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
STARTED = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
T_IN = datetime(2026, 9, 1, tzinfo=UTC)
T_OLD = datetime(2026, 8, 1, tzinfo=UTC)
SNAP = datetime(2026, 9, 2, 1, 0, tzinfo=UTC)
SNAP_NOW = datetime(2026, 9, 2, 2, 0, tzinfo=UTC)
SNAP_LATER = datetime(2026, 9, 2, 1, 30, tzinfo=UTC)


def _match(doc, query):
    for key, cond in query.items():
        if key == "$expr":  # only the "same number of fields" form used by _exact
            if len(doc) != cond["$eq"][1]:
                return False
            continue
        value = doc.get(key)
        if isinstance(cond, dict):
            if "$in" in cond and value not in cond["$in"]:
                return False
            if "$gt" in cond and not value > cond["$gt"]:
                return False
            if "$lte" in cond and not value <= cond["$lte"]:
                return False
        elif value != cond:
            return False
    return True


class FakeColl:
    def __init__(self, docs=()):
        self.docs = {d["_id"]: dict(d) for d in docs}
        self.writes = 0

    async def find(self, query, projection=None):
        for doc in [d for d in self.docs.values() if _match(d, query)]:
            yield dict(doc)

    async def find_one(self, query):
        for doc in self.docs.values():
            if _match(doc, query):
                return dict(doc)
        return None

    async def count_documents(self, query):
        return sum(1 for d in self.docs.values() if _match(d, query))

    async def replace_one(self, flt, doc, upsert=False):
        hit = [k for k, d in self.docs.items() if _match(d, flt)]
        if not hit and not upsert:
            return SimpleNamespace(matched_count=0)
        self.writes += 1
        self.docs[hit[0] if hit else flt["_id"]] = dict(doc)
        return SimpleNamespace(matched_count=len(hit))

    async def insert_one(self, doc):
        self.writes += 1
        self.docs[doc["_id"]] = dict(doc)

    async def delete_many(self, query):
        gone = [k for k, d in self.docs.items() if _match(d, query)]
        for k in gone:
            del self.docs[k]
        self.writes += 1
        return SimpleNamespace(deleted_count=len(gone))


class FakeDb(dict):
    def __missing__(self, name):
        self[name] = FakeColl()
        return self[name]


class _Conn:
    def __init__(self, engine):
        self.engine = engine

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, clause, params=None):
        text = str(clause)
        self.engine.sql.append(text)
        for needle, scalar, rowcount in self.engine.rules:
            if needle in text:
                return SimpleNamespace(
                    scalar=lambda s=scalar: s,
                    rowcount=rowcount,
                    fetchall=lambda: self.engine.rows,
                )
        return SimpleNamespace(
            scalar=lambda: self.engine.default,
            rowcount=0,
            fetchall=lambda: self.engine.rows,
        )


class FakeEngine:
    def __init__(self, rules=(), default=524):
        self.rules = list(rules)
        self.default = default
        self.rows = []
        self.sql = []
        self.dialect = SimpleNamespace(name="mysql")

    def connect(self):
        return _Conn(self)

    begin = connect

    def writes(self):
        return [
            s
            for s in self.sql
            if s.lstrip().upper().startswith(("CREATE", "INSERT", "DELETE", "REPLACE"))
        ]


def _rates_db(n=900):
    db = FakeDb()
    db[m.M_LIVE] = FakeColl({"_id": f"r{i}", "symbol": m.BAD} for i in range(n))
    return db


def test_helpers():
    assert m.within_tolerance(855, 900)
    assert not m.within_tolerance(854, 900)
    t = datetime(2026, 8, 21, tzinfo=UTC)
    assert m.max_gap_hours([t, t + timedelta(hours=8), t + timedelta(hours=24)]) == 16.0


def test_side_collections_get_no_ttl_and_are_registered():
    for name in NO_TTL_COLLECTIONS:
        assert entry_for_collection(name) is not None
        assert ttl_policy_for_collection(name) is None
    assert m.M_BAD_BAK in NO_TTL_COLLECTIONS
    assert m.M_FULL_BAK in NO_TTL_COLLECTIONS
    assert m.M_QUAR in NO_TTL_COLLECTIONS
    assert ttl_policy_for_collection("funding_rates") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("step", [m.step_backup, m.step_quarantine])
async def test_dry_run_writes_nothing(step):
    db, engine = _rates_db(), FakeEngine()
    res = await step(db, engine, False)
    assert res["dry_run"] is True
    assert res["mongo_rates"] == 900
    assert engine.writes() == []
    assert all(db[name].writes == 0 for name in db)
    assert len(db[m.M_LIVE].docs) == 900


@pytest.mark.asyncio
async def test_count_mismatch_stops_before_any_delete():
    db = _rates_db()
    db[m.M_BAD_BAK] = FakeColl(db[m.M_LIVE].docs.values())
    engine = FakeEngine(
        rules=[
            ("information_schema", 1, 0),
            ("funding_rates_bak_1056 b", 0, 0),
            ("funding_rates_quarantine_1056 q", 500, 0),
        ]
    )
    res = await m.step_quarantine(db, engine, True)
    assert "stopped" in res
    assert not [s for s in engine.sql if s.lstrip().upper().startswith("DELETE")]
    assert len(db[m.M_LIVE].docs) == 900


@pytest.mark.asyncio
async def test_off_expectation_counts_stop_the_run():
    res = await m.step_backup(_rates_db(100), FakeEngine(), True)
    assert "stopped" in res


@pytest.mark.asyncio
async def test_quarantine_deletes_only_copied_ids():
    db = _rates_db()
    db[m.M_BAD_BAK] = FakeColl(db[m.M_LIVE].docs.values())
    engine = FakeEngine(
        rules=[
            ("information_schema", 1, 0),
            ("funding_rates_bak_1056 b", 0, 0),
            ("DELETE", 0, 524),
        ]
    )
    orig = db[m.M_LIVE].find

    async def find_then_late_row(query, projection=None):
        async for doc in orig(query, projection):
            yield doc
        db[m.M_LIVE].docs["late"] = {"_id": "late", "symbol": m.BAD}

    db[m.M_LIVE].find = find_then_late_row
    res = await m.step_quarantine(db, engine, True)
    assert res["removed_mongo"] == 900
    assert list(db[m.M_LIVE].docs) == ["late"]
    delete_sql = [s for s in engine.sql if s.lstrip().upper().startswith("DELETE")]
    assert len(delete_sql) == 1
    assert "id IN (SELECT q.id FROM" in delete_sql[0]


def _rollback_db():
    db = FakeDb()
    sym = m.SYMBOLS[0]
    db[m.M_LIVE] = FakeColl(
        [
            {"_id": "A", "symbol": sym, "timestamp": T_IN},
            {"_id": "B", "symbol": sym, "timestamp": T_IN},
            {"_id": "C", "symbol": sym, "timestamp": T_IN},
            {"_id": "D", "symbol": sym, "timestamp": T_OLD},
            # written by the live funding job inside the window, not by the backfill
            {"_id": "L", "symbol": sym, "timestamp": T_IN},
        ]
    )
    db[m.M_MANIFEST] = FakeColl([dict(db[m.M_LIVE].docs[k]) for k in ("B", "C")])
    db[m.M_FULL_BAK] = FakeColl([{"_id": "A"}, {"_id": "D"}, {"_id": "q1"}])
    db[m.M_QUAR] = FakeColl(
        [{"_id": "q1", "symbol": m.BAD}, {"_id": "q2", "symbol": m.BAD}]
    )
    db[m.M_BAD_BAK] = FakeColl([{"_id": "q1", "symbol": m.BAD}])
    return db


def _rb_engine(candidates=2):
    return FakeEngine(
        rules=[
            ("information_schema", 1, 0),
            ("LEFT JOIN", candidates, candidates),
            ("FROM petrosa_crypto.funding_rates_full_bak_1056", 5, 0),
        ]
    )


KW: dict[str, Any] = {"confirmed": True, "max_delete": 100}


@pytest.mark.asyncio
async def test_rollback_restores_exactly_and_deletes_only_absent_rows():
    db, engine = _rollback_db(), _rb_engine()
    res = await m.step_rollback(db, engine, apply=True, **KW)
    assert res["removed_mongo"] == 2
    assert set(db[m.M_LIVE].docs) == {
        "A",
        "D",
        "L",
        "q1",
        "q2",
    }  # live-job row L survives
    inserts = [
        s for s in engine.sql if "INSERT IGNORE INTO petrosa_crypto.funding_rates " in s
    ]
    assert len(inserts) == 2
    delete_sql = [s for s in engine.sql if s.lstrip().upper().startswith("DELETE")]
    assert len(delete_sql) == 1
    assert "b.id IS NULL" in delete_sql[0]
    assert "funding_rates_manifest_1056" in delete_sql[0]
    assert "EXISTS" in delete_sql[0]


@pytest.mark.asyncio
async def test_rollback_dry_run_shows_counts_and_writes_nothing():
    db, engine = _rollback_db(), _rb_engine()
    res = await m.step_rollback(db, engine, apply=False, **KW)
    assert res["dry_run"] is True
    assert res["mongo_to_delete"] == 2
    assert res["mysql_to_delete"] == 2
    assert engine.writes() == []
    assert len(db[m.M_LIVE].docs) == 5


@pytest.mark.asyncio
async def test_rollback_guards():
    db, engine = _rollback_db(), _rb_engine()
    res = await m.step_rollback(db, engine, apply=True, **{**KW, "confirmed": False})
    assert "stopped" in res
    res = await m.step_rollback(db, engine, apply=True, **{**KW, "max_delete": 1})
    assert "stopped" in res
    assert engine.writes() == []
    empty = _rollback_db()
    empty[m.M_FULL_BAK] = FakeColl()
    res = await m.step_rollback(empty, _rb_engine(), apply=True, **KW)
    assert "stopped" in res


@pytest.mark.asyncio
async def test_ttl_coverage_adds_no_ttl_index_to_side_collections():
    from unittest.mock import AsyncMock, MagicMock

    from data_manager.db.mongodb_adapter import MongoDBAdapter

    adapter: Any = MongoDBAdapter("mongodb://localhost:27017/test_db")
    adapter._connected = True
    collections = {}
    for name in sorted(NO_TTL_COLLECTIONS):
        coll = MagicMock()
        coll.index_information = AsyncMock(return_value={})
        coll.create_index = AsyncMock()
        coll.create_indexes = AsyncMock()
        collections[name] = coll
    database = MagicMock()
    database.list_collection_names = AsyncMock(return_value=list(collections))
    database.__getitem__ = MagicMock(side_effect=collections.__getitem__)
    adapter.client = MagicMock()
    adapter.client.list_database_names = AsyncMock(return_value=["petrosa"])
    adapter.client.__getitem__ = MagicMock(return_value=database)
    adapter.db = database

    await adapter.ensure_ttl_coverage()  # must not raise for no-TTL collections

    for coll in collections.values():
        for call in [
            *coll.create_index.await_args_list,
            *coll.create_indexes.await_args_list,
        ]:
            assert "expireAfterSeconds" not in str(call)


@pytest.mark.asyncio
async def test_rollback_refuses_without_manifest():
    db = _rollback_db()
    db[m.M_MANIFEST] = FakeColl()
    engine = _rb_engine()
    res = await m.step_rollback(db, engine, apply=True, **KW)
    assert "no backfill manifest" in res["stopped"]
    assert engine.writes() == []
    assert len(db[m.M_LIVE].docs) == 5


@pytest.mark.asyncio
async def test_manifest_records_only_rows_new_since_snapshot():
    db = _rollback_db()
    db[m.M_MANIFEST] = FakeColl()
    db[m.M_PRE] = FakeColl([{"_id": "A"}, {"_id": "D"}, {"_id": "L"}])
    db[m.M_META] = FakeColl([{"_id": "snapshot", "snapshot_at": SNAP}])
    # dated after snapshot_at, so it cannot come from the Job
    db[m.M_LIVE].docs["N"] = {
        "_id": "N",
        "symbol": m.SYMBOLS[0],
        "timestamp": SNAP_LATER,
    }
    res = await m.step_manifest(db, _rb_engine(), True, now=SNAP_NOW)
    assert res["manifest_mongo"] == 2
    assert set(db[m.M_MANIFEST].docs) == {"B", "C"}


@pytest.mark.asyncio
async def test_manifest_needs_a_snapshot_and_dry_run_writes_nothing():
    db = _rollback_db()
    res = await m.step_manifest(db, _rb_engine(), True)
    assert "stopped" in res
    db[m.M_PRE] = FakeColl([{"_id": "A"}])
    res = await m.step_manifest(db, _rb_engine(), True)
    assert "snapshot_at not recorded" in res["stopped"]
    db[m.M_META] = FakeColl([{"_id": "snapshot", "snapshot_at": SNAP}])
    db[m.M_MANIFEST] = FakeColl()
    engine = _rb_engine()
    res = await m.step_manifest(db, engine, False, now=SNAP_NOW)
    assert res["dry_run"] is True
    assert engine.writes() == []
    assert db[m.M_MANIFEST].docs == {}


@pytest.mark.asyncio
async def test_backup_apply_copies_everything_and_checks_counts():
    db, engine = _rates_db(), FakeEngine()
    res = await m.step_backup(db, engine, True)
    assert "stopped" not in res
    assert res["bak_mongo_rates"] == 900
    assert res["bak_mongo_full"] == 900
    assert any("CREATE TABLE" in s and m.FULL_BAK in s for s in engine.sql)
    assert len(db[m.M_LIVE].docs) == 900  # backup never removes anything


@pytest.mark.asyncio
async def test_backup_stops_when_a_copy_is_short():
    db, engine = _rates_db(), FakeEngine()
    db[m.M_FULL_BAK] = _NoWriteColl()
    res = await m.step_backup(db, engine, True)
    assert res["stopped"] == "backup counts below live counts"


class _NoWriteColl(FakeColl):
    async def replace_one(self, flt, doc, upsert=False):
        return None


@pytest.mark.asyncio
async def test_quarantine_stops_when_a_backup_is_missing():
    db, engine = _rates_db(), FakeEngine(rules=[("information_schema", 1, 0)])
    res = await m.step_quarantine(db, engine, True)
    assert "mongo backup misses" in res["stopped"]
    db[m.M_BAD_BAK] = FakeColl(db[m.M_LIVE].docs.values())
    engine = FakeEngine(rules=[("information_schema", 0, 0)])
    res = await m.step_quarantine(db, engine, True)
    assert "mysql backup misses" in res["stopped"]
    assert engine.writes() == []
    assert len(db[m.M_LIVE].docs) == 900


def test_verify_reports_per_symbol_gaps():
    engine = FakeEngine(default=0)
    t = datetime(2026, 9, 1, tzinfo=UTC)
    engine.rows = [(t,), (t + timedelta(hours=8),), (t + timedelta(hours=20),)]
    res = m.step_verify(engine, datetime(2026, 8, 21, tzinfo=UTC))
    assert res["rates_left_mysql"] == 0
    assert res[m.SYMBOLS[0]]["records"] == 3
    assert res[m.SYMBOLS[0]]["max_gap_h"] == 12.0
    assert res[m.SYMBOLS[0]]["ok"] is False
    engine.rows = [(t,), (t + timedelta(hours=8),)]
    assert m.step_verify(engine, datetime(2026, 8, 21, tzinfo=UTC))[m.SYMBOLS[1]]["ok"]


@pytest.mark.asyncio
async def test_snapshot_dry_run_and_apply():
    db, engine = _rollback_db(), _rb_engine()
    res = await m.step_snapshot(db, engine, False)
    assert res["dry_run"] is True
    assert engine.writes() == []
    assert m.M_PRE not in db
    res = await m.step_snapshot(db, engine, True)
    assert res["pre_mongo"] == 5
    assert any(m.PRE in s for s in engine.sql if "INSERT" in s)


class _Client:
    def __init__(self, db):
        self.db = db

    def __getitem__(self, name):
        return self.db

    def close(self):
        pass


def _run_main(monkeypatch, argv, db, engine, uri="mysql://x"):
    if uri:
        monkeypatch.setenv("MYSQL_URI", uri)
    else:
        monkeypatch.delenv("MYSQL_URI", raising=False)
    monkeypatch.setattr(m, "build_engine", lambda *a, **k: engine)
    monkeypatch.setattr(m, "configure_utc_session", lambda e: None)
    monkeypatch.setattr(m, "mark_engine_closing", lambda e: None)
    monkeypatch.setattr(m, "AsyncIOMotorClient", lambda url: _Client(db))
    return asyncio.run(m._main(m._parser().parse_args(argv)))


def test_main_runs_each_step_and_exit_codes(monkeypatch, capsys):
    assert _run_main(monkeypatch, ["counts"], _rates_db(), FakeEngine()) == 0
    assert "mongo_rates: 900" in capsys.readouterr().out
    assert _run_main(monkeypatch, ["backup"], _rates_db(100), FakeEngine()) == 3
    assert _run_main(monkeypatch, ["verify"], _rates_db(), FakeEngine(default=0)) == 0
    assert _run_main(monkeypatch, ["snapshot"], _rollback_db(), _rb_engine()) == 0
    assert _run_main(monkeypatch, ["manifest"], _rollback_db(), _rb_engine()) == 3
    assert _run_main(monkeypatch, ["quarantine"], _rates_db(), FakeEngine()) == 0
    assert _run_main(monkeypatch, ["rollback"], _rollback_db(), _rb_engine()) == 0
    assert _run_main(monkeypatch, ["counts"], _rates_db(), FakeEngine(), uri="") == 2


def test_job_run_between_sees_the_00_08_16_05_runs():
    day = datetime(2026, 9, 2, tzinfo=UTC)
    assert m.job_run_between(day + timedelta(hours=7), day + timedelta(hours=9))
    assert not m.job_run_between(day + timedelta(hours=1), day + timedelta(hours=2))
    assert not m.job_run_between(
        day + timedelta(hours=8, minutes=31), day + timedelta(hours=9)
    )
    # a late start still counts as busy
    assert m.job_run_between(
        day + timedelta(hours=8, minutes=20), day + timedelta(hours=9)
    )
    assert m.job_run_between(
        day + timedelta(hours=20), day + timedelta(days=1, hours=1)
    )


@pytest.mark.asyncio
async def test_manifest_refused_when_a_job_run_fell_after_snapshot():
    db = _rollback_db()
    db[m.M_MANIFEST] = FakeColl()
    db[m.M_PRE] = FakeColl([{"_id": "A"}])
    db[m.M_META] = FakeColl([{"_id": "snapshot", "snapshot_at": SNAP}])
    engine = _rb_engine()
    res = await m.step_manifest(db, engine, True, now=SNAP + timedelta(hours=8))
    assert "funding job run" in res["stopped"]
    assert db[m.M_MANIFEST].docs == {}
    assert engine.writes() == []


@pytest.mark.asyncio
async def test_snapshot_apply_records_snapshot_at():
    db = _rollback_db()
    res = await m.step_snapshot(db, _rb_engine(), True)
    assert (
        db[m.M_META].docs["snapshot"]["snapshot_at"].isoformat() == res["snapshot_at"]
    )


def _overwrite_db(live_rate):
    db = _rollback_db()
    sym = m.SYMBOLS[0]
    row = {"_id": "A", "symbol": sym, "timestamp": T_IN}
    db[m.M_PRE] = FakeColl([{**row, "funding_rate": "OLD"}])
    db[m.M_CHANGED] = FakeColl([{**row, "funding_rate": "REFETCH"}])
    db[m.M_LIVE].docs["A"] = {**row, "funding_rate": live_rate}
    return db


@pytest.mark.asyncio
async def test_rollback_restores_overwritten_row_from_snapshot():
    db, engine = _overwrite_db("REFETCH"), _rb_engine()
    engine.rows = [("id",), ("funding_rate",)]
    res = await m.step_rollback(db, engine, apply=True, **KW)
    assert res["restored_in_place_mongo"] == 1
    assert db[m.M_LIVE].docs["A"]["funding_rate"] == "OLD"
    assert "L" in db[m.M_LIVE].docs
    sql = [s for s in engine.sql if s.lstrip().startswith("REPLACE INTO")]
    assert len(sql) == 1
    assert "funding_rates_pre_1056" in sql[0]
    assert "l.`funding_rate` <=> c.`funding_rate`" in sql[0]


@pytest.mark.asyncio
async def test_rollback_leaves_a_live_update_after_the_refetch_alone():
    db, engine = _overwrite_db("LIVE-UPDATE"), _rb_engine()
    res = await m.step_rollback(db, engine, apply=True, **KW)
    assert res["restored_in_place_mongo"] == 0
    assert res["skipped_in_place_mongo"] == 1
    assert "skipped_in_place_mysql" in res
    assert db[m.M_LIVE].docs["A"]["funding_rate"] == "LIVE-UPDATE"


@pytest.mark.asyncio
async def test_manifest_records_rows_changed_in_place():
    db = _overwrite_db("REFETCH")
    db[m.M_CHANGED] = FakeColl()
    db[m.M_MANIFEST] = FakeColl()
    db[m.M_META] = FakeColl([{"_id": "snapshot", "snapshot_at": SNAP}])
    res = await m.step_manifest(db, _rb_engine(), True, now=SNAP_NOW)
    assert res["changed_in_place_mongo"] == 1
    assert db[m.M_CHANGED].docs["A"]["funding_rate"] == "REFETCH"


def _change_after_read(coll, doc_id, field, value):
    """Make a live write land right after the script reads the doc (check-then-write race)."""
    orig = coll.find_one

    async def find_one(query):
        found = await orig(query)
        if query.get("_id") == doc_id:
            coll.docs[doc_id][field] = value
        return found

    coll.find_one = find_one


@pytest.mark.asyncio
async def test_mongo_rollback_delete_keeps_a_doc_written_between_plan_and_delete():
    db, engine = _rollback_db(), _rb_engine()
    _change_after_read(db[m.M_LIVE], "B", "funding_rate", "late-live-write")
    res = await m.step_rollback(db, engine, apply=True, **KW)
    assert db[m.M_LIVE].docs["B"]["funding_rate"] == "late-live-write"
    assert "C" not in db[m.M_LIVE].docs
    assert res["removed_mongo"] == 1
    assert res["skipped_changed_since_mongo"] == 1


@pytest.mark.asyncio
async def test_mongo_rollback_restore_keeps_a_doc_written_between_read_and_write():
    db, engine = _overwrite_db("REFETCH"), _rb_engine()
    _change_after_read(db[m.M_LIVE], "A", "funding_rate", "late-live-write")
    res = await m.step_rollback(db, engine, apply=True, **KW)
    assert db[m.M_LIVE].docs["A"]["funding_rate"] == "late-live-write"
    assert res["restored_in_place_mongo"] == 0
    assert res["skipped_in_place_mongo"] == 1
