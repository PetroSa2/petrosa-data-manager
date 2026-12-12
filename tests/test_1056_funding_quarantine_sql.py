"""dm#1056: run the quarantine SQL against a real SQLite database, not only text checks.

The script's SQL is written to run on MySQL and SQLite (4 dialect helpers), so these
tests execute the real delete, restore and guard statements.
"""

from datetime import UTC, datetime
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

from data_manager.maintenance import funding_rates_rates_quarantine_1056 as m
from tests.test_1056_funding_quarantine import FakeColl, FakeDb

BTC = m.SYMBOLS[0]
SNAP = datetime(2026, 9, 2, 1, 0, tzinfo=UTC)
SNAP_NOW = datetime(2026, 9, 2, 2, 0, tzinfo=UTC)
T = datetime(2026, 9, 1, 0, 0)  # naive, as stored by the script
TA = T.replace(tzinfo=UTC)  # the same moment as Mongo stores it


def _engine() -> Any:
    engine = sa.create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    @sa.event.listens_for(engine, "connect")
    def _attach(dbapi_conn: Any, _rec: Any) -> None:
        dbapi_conn.execute("ATTACH DATABASE ':memory:' AS petrosa_crypto")

    m._sql(
        engine,
        "CREATE TABLE petrosa_crypto.funding_rates (id INTEGER PRIMARY KEY, symbol TEXT, "
        "timestamp TIMESTAMP, funding_rate TEXT)",
    )
    return engine


def _put(engine: Any, rid: int, symbol: str, rate: str, ts: datetime = T) -> None:
    m._sql(
        engine,
        f"INSERT OR REPLACE INTO {m.LIVE} VALUES (:i, :s, :t, :r)",
        i=rid,
        s=symbol,
        t=ts,
        r=rate,
    )


def _rates(engine: Any) -> dict[int, str]:
    with engine.connect() as conn:
        rows = conn.execute(sa.text(f"SELECT id, funding_rate FROM {m.LIVE}"))
        return {r[0]: r[1] for r in rows}


def _count(engine: Any, table: str, where: str = "1=1") -> int:
    return m._scalar(engine, f"SELECT COUNT(*) FROM {table} WHERE {where}")  # noqa: S608


@pytest.mark.asyncio
async def test_quarantine_runs_on_a_real_database_and_a_rerun_finishes_it(monkeypatch):
    engine = _engine()
    for i in range(524):
        _put(engine, i + 1, m.BAD, "x")
    _put(engine, 9001, BTC, "real")
    db = FakeDb()
    db[m.M_LIVE] = FakeColl(
        [{"_id": f"r{i}", "symbol": m.BAD} for i in range(900)]
        + [{"_id": "real", "symbol": BTC}]
    )
    assert "stopped" not in await m.step_backup(db, engine, True)

    real_sql = m._sql
    state = {"failed": False}

    def flaky(eng: Any, text: str, **params: Any) -> Any:
        if text.startswith("DELETE") and not state["failed"]:
            state["failed"] = True
            raise RuntimeError("mysql went away")
        return real_sql(eng, text, **params)

    monkeypatch.setattr(m, "_sql", flaky)
    with pytest.raises(RuntimeError):
        await m.step_quarantine(db, engine, True)
    # mongo is cleaned, mysql still holds the rows: the old counts guard would stop here
    assert await db[m.M_LIVE].count_documents({"symbol": m.BAD}) == 0
    assert _count(engine, m.LIVE, f"symbol='{m.BAD}'") == 524

    res = await m.step_quarantine(db, engine, True)
    assert "stopped" not in res, (
        res.get("stopped"),
        res.get("quarantined_mongo"),
        res.get("quarantined_mysql"),
    )
    assert res["removed_mysql"] == 524
    assert _count(engine, m.LIVE, f"symbol='{m.BAD}'") == 0
    assert _count(engine, m.LIVE, f"symbol='{BTC}'") == 1
    assert _count(engine, m.QUAR) == 524
    assert _count(engine, m.BAK) == 524


@pytest.mark.asyncio
async def test_off_count_still_stops_without_a_complete_quarantine():
    engine = _engine()
    for i in range(100):
        _put(engine, i + 1, m.BAD, "x")
    db = FakeDb()
    db[m.M_LIVE] = FakeColl({"_id": f"r{i}", "symbol": m.BAD} for i in range(900))
    res = await m.step_quarantine(db, engine, True)
    assert "counts more than 5%" in res["stopped"]
    assert _count(engine, m.LIVE) == 100


async def _scenario() -> tuple[Any, Any]:
    """Live rows 1,2 old; the refetch then changes row 1 and 2 and adds 3 and 4."""
    engine = _engine()
    for rid in (1, 2):
        _put(engine, rid, BTC, f"old{rid}")
    db = FakeDb()
    db[m.M_LIVE] = FakeColl([{"_id": "m1", "symbol": BTC, "timestamp": TA}])
    await m._mongo_copy(db[m.M_LIVE], db[m.M_FULL_BAK], {}, overwrite=True)
    m._mysql_copy(engine, m.LIVE, m.FULL_BAK, "1=1")
    assert "stopped" not in await m.step_snapshot(db, engine, True)
    await db[m.M_META].replace_one(
        {"_id": "snapshot"}, {"_id": "snapshot", "snapshot_at": SNAP}, upsert=True
    )
    # the refetch Job: overwrites rows 1 and 2 in place, adds rows 3 and 4
    _put(engine, 1, BTC, "refetch1")
    _put(engine, 2, BTC, "refetch2")
    _put(engine, 3, BTC, "refetch3")
    _put(engine, 4, BTC, "refetch4")
    db[m.M_LIVE].docs["m2"] = {"_id": "m2", "symbol": BTC, "timestamp": TA}
    res = await m.step_manifest(db, engine, True, now=SNAP_NOW)
    assert res["recorded_mysql"] == 2
    assert res["changed_in_place_mysql"] == 2
    return db, engine


KW: dict[str, Any] = {"confirmed": True, "max_delete": 100}


@pytest.mark.asyncio
async def test_rollback_restores_and_deletes_only_unchanged_rows_on_sqlite():
    db, engine = await _scenario()
    _put(
        engine, 5, BTC, "live-job-row"
    )  # live write after the Job, not in the manifest
    _put(engine, 4, BTC, "live-update")  # live update after the refetch
    _put(engine, 1, BTC, "live-update")  # live update to a row the refetch overwrote
    res = await m.step_rollback(db, engine, apply=True, **KW)
    assert "stopped" not in res
    assert _rates(engine) == {
        1: "live-update",  # changed since the refetch: not restored
        2: "old2",  # unchanged since the refetch: restored from the snapshot
        4: "live-update",  # manifest row changed since: kept
        5: "live-job-row",  # never in the manifest: kept
    }
    assert res["removed_mysql"] == 1
    assert res["skipped_changed_since_mysql"] == 1
    assert res["skipped_in_place_mysql"] == 1


@pytest.mark.asyncio
async def test_rollback_deletes_a_manifest_row_the_refetch_wrote_and_nothing_moved():
    db, engine = await _scenario()
    res = await m.step_rollback(db, engine, apply=True, **KW)
    assert _rates(engine) == {1: "old1", 2: "old2"}
    assert res["removed_mysql"] == 2
    assert res["skipped_changed_since_mysql"] == 0
    assert "m2" not in db[m.M_LIVE].docs
    assert "m1" in db[m.M_LIVE].docs


@pytest.mark.asyncio
async def test_rollback_keeps_a_mongo_row_changed_after_the_refetch():
    db, engine = await _scenario()
    db[m.M_LIVE].docs["m2"]["funding_rate"] = "live-update"
    res = await m.step_rollback(db, engine, apply=True, **KW)
    assert "m2" in db[m.M_LIVE].docs
    assert res["skipped_changed_since_mongo"] == 1
    assert res["removed_mongo"] == 0


@pytest.mark.asyncio
async def test_rollback_dry_run_on_sqlite_changes_nothing():
    db, engine = await _scenario()
    before = _rates(engine)
    res = await m.step_rollback(db, engine, apply=False, **KW)
    assert res["dry_run"] is True
    assert res["mysql_to_delete"] == 2
    assert _rates(engine) == before


@pytest.mark.asyncio
async def test_snapshot_rerun_is_refused_unless_forced():
    db, engine = await _scenario()
    pre_before = dict(db[m.M_PRE].docs)
    res = await m.step_snapshot(db, engine, True)
    assert "a snapshot exists" in res["stopped"]
    assert db[m.M_META].docs["snapshot"]["snapshot_at"] == SNAP
    assert db[m.M_PRE].docs == pre_before
    assert _count(engine, m.PRE) == 2
    _put(engine, 7, BTC, "after-first-snapshot")
    res = await m.step_snapshot(db, engine, True, force=True)
    assert "stopped" not in res
    assert db[m.M_META].docs["snapshot"]["snapshot_at"] > SNAP  # a new, later time
    assert _count(engine, m.PRE) == 5  # rows 1-4 and the new row 7


@pytest.mark.asyncio
async def test_quarantine_rerun_stops_when_live_holds_rows_the_copy_lacks():
    engine = _engine()
    for i in range(524):
        _put(engine, i + 1, m.BAD, "x")
    # a partial quarantine copy: 520 of 524 rows, inside the 5% band
    m._mysql_copy(engine, m.LIVE, m.QUAR, f"symbol='{m.BAD}' AND id<=520")
    db = FakeDb()
    db[m.M_QUAR] = FakeColl({"_id": f"r{i}", "symbol": m.BAD} for i in range(900))
    res = await m.step_quarantine(db, engine, True)
    assert "counts more than 5%" in res["stopped"]
    assert _count(engine, m.LIVE, f"symbol='{m.BAD}'") == 524
    assert _count(engine, m.QUAR) == 520
