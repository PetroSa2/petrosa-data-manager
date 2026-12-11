"""Back up and quarantine funding_rates rows stored under symbol='rates' (dm#1056).

Run inside a data-manager pod or Job (uses MONGODB_URL and MYSQL_URI). Every
step is dry-run unless --apply is given; dry-run prints the counts and writes
nothing. Rows are copied before they are removed, and only the exact rows that
were copied are removed.

Steps (``python -m data_manager.maintenance.funding_rates_rates_quarantine_1056 STEP``):
  counts      print counts and the per-symbol baseline since --since
  backup      Mongo: 'rates' docs plus a full dump; MySQL: 'rates' rows plus a
              full copy of funding_rates. All into *_1056 side tables
  quarantine  copy 'rates' rows to *_quarantine_1056, check every row landed,
              then delete only those copied ids from the live store
  verify      per symbol: records, per-day rate, max gap (hours), 'rates' left
  snapshot    right before the refetch Job: record every real-symbol row and
              snapshot_at (print it; pass it as the Job's --end-date)
  manifest    right after the Job: record the rows that are new since the
              snapshot and dated after the last old record up to snapshot_at.
              Refuses if a funding job window (00/08/16, :00 to :30) overlaps the time after snapshot_at,
              because that run could have written rows of its own.
  rollback    merge quarantine and backup 'rates' rows back (insert missing
              only), put rows the refetch overwrote in place back from the
              snapshot (only while the live row still equals what the refetch
              wrote; a row changed since is skipped and reported), and delete
              only manifest rows absent from the full backup. Refuses without a manifest or full backup; --apply also
              needs --confirm-rollback; refuses above --max-delete rows.

Proof for the manifest: the Job runs with --end-date = snapshot_at, so every row
it writes is dated at or before snapshot_at. With no live run after snapshot_at,
a new row in (last old record, snapshot_at] can only come from the refetch.
Rows the refetch overwrote in place were already in the snapshot, so they are not
in the manifest. The manifest step records them too, as they stand after the
refetch (rows of the snapshot whose live value differs), in the "changed" copy.

The side collections are listed in ``persistence_registry.NO_TTL_COLLECTIONS``
so no TTL index lands on them. A later step drops all side tables by hand.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from motor.motor_asyncio import AsyncIOMotorClient

import constants
from data_manager.db.engine_factory import build_engine, mark_engine_closing
from data_manager.db.mysql_session import configure_utc_session

logger = logging.getLogger(__name__)

BAD = "rates"
SYMBOLS = (
    "BTCUSDT",
    "ETHUSDT",
    "BNBUSDT",
    "ADAUSDT",
    "DOTUSDT",
    "LINKUSDT",
    "LTCUSDT",
    "BCHUSDT",
    "XLMUSDT",
    "XRPUSDT",
)
SCHEMA = "petrosa_crypto"
LIVE = f"{SCHEMA}.funding_rates"
BAK = f"{SCHEMA}.funding_rates_bak_1056"
FULL_BAK = f"{SCHEMA}.funding_rates_full_bak_1056"
PRE = f"{SCHEMA}.funding_rates_pre_1056"
MANIFEST = f"{SCHEMA}.funding_rates_manifest_1056"
CHANGED = f"{SCHEMA}.funding_rates_changed_1056"
QUAR = f"{SCHEMA}.funding_rates_quarantine_1056"
M_LIVE = "funding_rates"
M_BAD_BAK = "funding_rates_bak_1056"
M_FULL_BAK = "funding_rates_full_bak_1056"
M_QUAR = "funding_rates_quarantine_1056"
M_PRE = "funding_rates_pre_1056"
M_MANIFEST = "funding_rates_manifest_1056"
M_META = "funding_rates_meta_1056"
M_CHANGED = "funding_rates_changed_1056"
JOB_HOURS = (0, 8, 16)  # the regular funding job fires at hh:05 on these hours
TOLERANCE = 0.05
EXPECT_MONGO = 900
EXPECT_MYSQL = 524
DEFAULT_SINCE = "2026-08-21T00:00:00+00:00"
LAST_OLD_RECORD = datetime(2026, 8, 21, 16, 5, 11, tzinfo=UTC)
CHUNK = 500
_SYM_LIST = ",".join(f"'{s}'" for s in SYMBOLS)  # constants only, no user input


def within_tolerance(actual: int, expected: int, tol: float = TOLERANCE) -> bool:
    """True when ``actual`` is at most ``tol`` away from ``expected``."""
    return abs(actual - expected) <= expected * tol


def max_gap_hours(times: list[datetime]) -> float:
    """Largest gap in hours between consecutive timestamps (0 if under 2)."""
    ordered = sorted(times)
    gaps = [
        (b - a).total_seconds() / 3600
        for a, b in zip(ordered, ordered[1:], strict=False)
    ]
    return max(gaps, default=0.0)


def job_run_between(start: datetime, end: datetime) -> bool:
    """True when [start, end] overlaps a funding job window, (hh:00, hh:30] on 00/08/16 UTC.

    The CronJob fires at hh:05 but can start late or retry, so the whole half hour is busy.
    """
    day = start.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= end:
        for hour in JOB_HOURS:
            opens = day.replace(hour=hour, minute=0)
            if start < opens + timedelta(minutes=30) and end > opens:
                return True
        day += timedelta(days=1)
    return False


def _ts(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


# ---- Mongo helpers -------------------------------------------------------


async def _mongo_copy(
    src: Any, dst: Any, query: dict[str, Any], *, overwrite: bool
) -> None:
    """Copy docs matching query from src to dst by _id (insert-missing unless overwrite)."""
    async for doc in src.find(query):
        if overwrite:
            await dst.replace_one({"_id": doc["_id"]}, doc, upsert=True)
        elif await dst.count_documents({"_id": doc["_id"]}) == 0:
            await dst.insert_one(doc)


def _exact(doc: dict[str, Any]) -> dict[str, Any]:
    """Filter that matches only a doc equal to ``doc``: every field, and no extra field."""
    size = {"$size": {"$objectToArray": "$$ROOT"}}
    return {**doc, "$expr": {"$eq": [size, len(doc)]}}


async def _ids(coll: Any, query: dict[str, Any]) -> list[Any]:
    return [d["_id"] async for d in coll.find(query, {"_id": 1})]


async def _count_in(coll: Any, ids: list[Any]) -> int:
    total = 0
    for i in range(0, len(ids), CHUNK):
        total += await coll.count_documents({"_id": {"$in": ids[i : i + CHUNK]}})
    return total


async def _delete_ids(coll: Any, ids: list[Any], extra: dict[str, Any]) -> int:
    deleted = 0
    for i in range(0, len(ids), CHUNK):
        res = await coll.delete_many({**extra, "_id": {"$in": ids[i : i + CHUNK]}})
        deleted += res.deleted_count
    return deleted


# ---- MySQL helpers -------------------------------------------------------


def _sql(engine: Any, text: str, **params: Any) -> Any:
    with engine.begin() as conn:
        return conn.execute(sa.text(text), params)


def _scalar(engine: Any, text: str, **params: Any) -> int:
    with engine.connect() as conn:
        return int(conn.execute(sa.text(text), params).scalar() or 0)


def _mysql(engine: Any) -> bool:
    """True on MySQL. The tests run the same SQL on SQLite, which differs in 4 spots."""
    return bool(engine.dialect.name == "mysql")


def _insert_ignore(engine: Any) -> str:
    return "INSERT IGNORE" if _mysql(engine) else "INSERT OR IGNORE"


def _null_safe_eq(engine: Any) -> str:
    return "<=>" if _mysql(engine) else "IS"


def _table_exists(engine: Any, table: str) -> bool:
    schema, name = table.split(".")
    if not _mysql(engine):
        return (
            _scalar(
                engine,
                f"SELECT COUNT(*) FROM {schema}.sqlite_master WHERE name=:n",  # noqa: S608
                n=name,
            )
            > 0
        )
    return (
        _scalar(
            engine,
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema=:s AND table_name=:n",
            s=schema,
            n=name,
        )
        > 0
    )


def _create_like(engine: Any, dst: str) -> None:
    if _mysql(engine):
        _sql(engine, f"CREATE TABLE IF NOT EXISTS {dst} LIKE {LIVE}")  # noqa: S608
    else:  # SQLite: copy the DDL so the primary key survives and INSERT OR IGNORE dedupes
        schema, name = LIVE.split(".")
        with engine.connect() as conn:
            ddl = conn.execute(
                sa.text(f"SELECT sql FROM {schema}.sqlite_master WHERE name=:n"),  # noqa: S608
                {"n": name},
            ).scalar()
        _sql(
            engine,
            ddl.replace(f"CREATE TABLE {name}", f"CREATE TABLE IF NOT EXISTS {dst}", 1),
        )


def _mysql_copy(engine: Any, src: str, dst: str, where: str) -> None:
    _create_like(engine, dst)
    _sql(
        engine, f"{_insert_ignore(engine)} INTO {dst} SELECT * FROM {src} WHERE {where}"
    )  # noqa: S608


def _equal_cols(engine: Any, a: str, b: str) -> str:
    """SQL condition: every column of table alias a equals alias b (NULL-safe)."""
    schema, name = LIVE.split(".")
    with engine.connect() as conn:
        if _mysql(engine):
            rows = conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=:s AND table_name=:n ORDER BY ordinal_position"
                ),
                {"s": schema, "n": name},
            ).fetchall()
        else:
            rows = [
                (r[1],)
                for r in conn.execute(
                    sa.text(f"PRAGMA {schema}.table_info({name})")
                ).fetchall()
            ]
    op = _null_safe_eq(engine)
    return " AND ".join(f"{a}.`{r[0]}` {op} {b}.`{r[0]}`" for r in rows) or "1=0"


def _mysql_bad(engine: Any, table: str = LIVE) -> int:
    return _scalar(engine, f"SELECT COUNT(*) FROM {table} WHERE symbol=:s", s=BAD)  # noqa: S608


# ---- steps ---------------------------------------------------------------


async def step_counts(db: Any, engine: Any, since: datetime) -> dict[str, Any]:
    mongo_bad = await db[M_LIVE].count_documents({"symbol": BAD})
    mysql_bad = _mysql_bad(engine)
    out: dict[str, Any] = {
        "mongo_rates": mongo_bad,
        "mysql_rates": mysql_bad,
        "mongo_total": await db[M_LIVE].count_documents({}),
        "mysql_total": _scalar(engine, f"SELECT COUNT(*) FROM {LIVE}"),  # noqa: S608
        "mongo_ok": within_tolerance(mongo_bad, EXPECT_MONGO),
        "mysql_ok": within_tolerance(mysql_bad, EXPECT_MYSQL),
    }
    base = {}
    for sym in SYMBOLS:
        base[sym] = {
            "mongo": await db[M_LIVE].count_documents(
                {"symbol": sym, "timestamp": {"$gte": since}}
            ),
            "mysql": _scalar(
                engine,
                f"SELECT COUNT(*) FROM {LIVE} WHERE symbol=:s AND timestamp>=:t",  # noqa: S608
                s=sym,
                t=_naive(since),
            ),
        }
    out["baseline_since"] = base
    return out


async def step_backup(db: Any, engine: Any, apply: bool) -> dict[str, Any]:
    c = await step_counts(db, engine, _ts(DEFAULT_SINCE))
    if not (c["mongo_ok"] and c["mysql_ok"]):
        return {"stopped": "counts more than 5% off expectation", **c}
    if not apply:
        return {"dry_run": True, **c}
    await _mongo_copy(db[M_LIVE], db[M_BAD_BAK], {"symbol": BAD}, overwrite=True)
    await _mongo_copy(db[M_LIVE], db[M_FULL_BAK], {}, overwrite=True)
    _mysql_copy(engine, LIVE, BAK, f"symbol='{BAD}'")
    _mysql_copy(engine, LIVE, FULL_BAK, "1=1")
    res = {
        **c,
        "bak_mongo_rates": await db[M_BAD_BAK].count_documents({"symbol": BAD}),
        "bak_mongo_full": await db[M_FULL_BAK].count_documents({}),
        "bak_mysql_rates": _mysql_bad(engine, BAK),
        "bak_mysql_full": _scalar(engine, f"SELECT COUNT(*) FROM {FULL_BAK}"),  # noqa: S608
    }
    if (
        res["bak_mongo_rates"] < c["mongo_rates"]
        or res["bak_mongo_full"] < c["mongo_total"]
        or res["bak_mysql_rates"] < c["mysql_rates"]
        or res["bak_mysql_full"] < c["mysql_total"]
    ):
        res["stopped"] = "backup counts below live counts"
    return res


async def _quarantine_resumable(db: Any, engine: Any, c: dict[str, Any]) -> bool:
    """A rerun after a half-finished quarantine: both copies are complete and the live
    stores hold no 'rates' rows that the copies lack, so the rest can be removed."""
    if not _table_exists(engine, QUAR):
        return False
    q_mongo = await db[M_QUAR].count_documents({"symbol": BAD})
    q_mysql = _mysql_bad(engine, QUAR)
    return (
        within_tolerance(q_mongo, EXPECT_MONGO)
        and within_tolerance(q_mysql, EXPECT_MYSQL)
        and c["mongo_rates"] <= q_mongo
        and c["mysql_rates"] <= q_mysql
    )


async def step_quarantine(db: Any, engine: Any, apply: bool) -> dict[str, Any]:
    c = await step_counts(db, engine, _ts(DEFAULT_SINCE))
    if not (c["mongo_ok"] and c["mysql_ok"]) and not await _quarantine_resumable(
        db, engine, c
    ):
        return {"stopped": "counts more than 5% off expectation", **c}
    if not apply:
        return {"dry_run": True, **c}
    live = db[M_LIVE]
    mongo_ids = await _ids(live, {"symbol": BAD})
    if await _count_in(db[M_BAD_BAK], mongo_ids) != len(mongo_ids):
        return {"stopped": "mongo backup misses some 'rates' ids; run backup", **c}
    if not _table_exists(engine, BAK) or _scalar(
        engine,
        f"SELECT COUNT(*) FROM {LIVE} l LEFT JOIN {BAK} b ON l.id=b.id "  # noqa: S608
        "WHERE l.symbol=:s AND b.id IS NULL",
        s=BAD,
    ):
        return {"stopped": "mysql backup misses some 'rates' rows; run backup", **c}
    await _mongo_copy(live, db[M_QUAR], {"_id": {"$in": mongo_ids}}, overwrite=True)
    _mysql_copy(engine, LIVE, QUAR, f"symbol='{BAD}'")
    q_mongo = await _count_in(db[M_QUAR], mongo_ids)
    q_mysql = _scalar(
        engine,
        f"SELECT COUNT(*) FROM {LIVE} l JOIN {QUAR} q ON l.id=q.id WHERE l.symbol=:s",  # noqa: S608
        s=BAD,
    )
    live_mysql = _mysql_bad(engine)
    if q_mongo != len(mongo_ids) or q_mysql != live_mysql:
        return {
            "stopped": "quarantine counts differ; nothing removed",
            "quarantined_mongo": q_mongo,
            "quarantined_mysql": q_mysql,
            **c,
        }
    removed_mongo = await _delete_ids(live, mongo_ids, {"symbol": BAD})
    removed_mysql = _sql(
        engine,
        f"DELETE FROM {LIVE} WHERE symbol=:s "  # noqa: S608
        f"AND id IN (SELECT q.id FROM {QUAR} q)",
        s=BAD,
    ).rowcount
    return {
        **c,
        "quarantined_mongo": q_mongo,
        "quarantined_mysql": q_mysql,
        "removed_mongo": removed_mongo,
        "removed_mysql": removed_mysql,
    }


def step_verify(engine: Any, since: datetime) -> dict[str, Any]:
    out: dict[str, Any] = {"rates_left_mysql": _mysql_bad(engine)}
    days = max((datetime.now(UTC) - since).total_seconds() / 86400, 1e-9)
    for sym in SYMBOLS:
        with engine.connect() as conn:
            rows = conn.execute(
                sa.text(
                    f"SELECT timestamp FROM {LIVE} WHERE symbol=:s AND timestamp>=:t"  # noqa: S608
                ),
                {"s": sym, "t": _naive(since)},
            ).fetchall()
        times = [r[0] for r in rows]
        gap = max_gap_hours(times)
        out[sym] = {
            "records": len(times),
            "per_day": round(len(times) / days, 2),
            "max_gap_h": round(gap, 2),
            "ok": gap <= 8 and len(times) > 0,
        }
    return out


async def step_snapshot(
    db: Any, engine: Any, apply: bool, force: bool = False
) -> dict[str, Any]:
    """Run right before the refetch Job: record every real-symbol row that exists now."""
    real = {"symbol": {"$in": list(SYMBOLS)}}
    plan = {
        "mongo_real_rows": await db[M_LIVE].count_documents(real),
        "mysql_real_rows": _scalar(
            engine,
            f"SELECT COUNT(*) FROM {LIVE} WHERE symbol IN ({_SYM_LIST})",  # noqa: S608
        ),
    }
    if not apply:
        return {"dry_run": True, **plan}
    if not force and await db[M_META].find_one({"_id": "snapshot"}):
        return {
            "stopped": "a snapshot exists; a rerun would overwrite the pre-refetch "
            "state and snapshot_at. Pass --force-snapshot to replace it",
            **plan,
        }
    snapshot_at = datetime.now(UTC)
    await _mongo_copy(db[M_LIVE], db[M_PRE], real, overwrite=True)
    _mysql_copy(engine, LIVE, PRE, f"symbol IN ({_SYM_LIST})")
    await db[M_META].replace_one(
        {"_id": "snapshot"},
        {"_id": "snapshot", "snapshot_at": snapshot_at},
        upsert=True,
    )
    return {
        **plan,
        "snapshot_at": snapshot_at.isoformat(),
        "pre_mongo": await db[M_PRE].count_documents({}),
        "pre_mysql": _scalar(engine, f"SELECT COUNT(*) FROM {PRE}"),  # noqa: S608
    }


async def step_manifest(
    db: Any, engine: Any, apply: bool, now: datetime | None = None
) -> dict[str, Any]:
    """Run after the refetch Job: record the rows that were not there at snapshot time."""
    if not _table_exists(engine, PRE) or await db[M_PRE].count_documents({}) == 0:
        return {"stopped": "no pre-refetch snapshot; run snapshot before the Job"}
    meta = await db[M_META].find_one({"_id": "snapshot"})
    if not meta:
        return {"stopped": "snapshot_at not recorded; run snapshot before the Job"}
    snapshot_at = meta["snapshot_at"]
    if snapshot_at.tzinfo is None:
        snapshot_at = snapshot_at.replace(tzinfo=UTC)
    if job_run_between(snapshot_at, now or datetime.now(UTC)):
        return {
            "stopped": "a funding job run fell after snapshot_at; manifest not built",
            "snapshot_at": snapshot_at.isoformat(),
        }
    pre_ids = set(await _ids(db[M_PRE], {}))
    new_ids = [
        i
        for i in await _ids(
            db[M_LIVE],
            {
                "symbol": {"$in": list(SYMBOLS)},
                "timestamp": {"$gt": LAST_OLD_RECORD, "$lte": snapshot_at},
            },
        )
        if i not in pre_ids
    ]
    new_mysql = _scalar(
        engine,
        f"SELECT COUNT(*) FROM {LIVE} l LEFT JOIN {PRE} p ON l.id=p.id "  # noqa: S608
        f"WHERE p.id IS NULL AND l.symbol IN ({_SYM_LIST}) AND l.timestamp>:lo AND l.timestamp<=:hi",
        lo=_naive(LAST_OLD_RECORD),
        hi=_naive(snapshot_at),
    )
    changed_ids = []
    async for pre in db[M_PRE].find({}):
        live = await db[M_LIVE].find_one({"_id": pre["_id"]})
        if live is not None and live != pre:
            changed_ids.append(pre["_id"])
    same = _equal_cols(engine, "l", "p")
    changed_mysql = _scalar(
        engine,
        f"SELECT COUNT(*) FROM {LIVE} l JOIN {PRE} p ON l.id=p.id "  # noqa: S608
        f"WHERE NOT ({same})",
    )
    plan = {
        "manifest_mongo": len(new_ids),
        "manifest_mysql": new_mysql,
        "changed_in_place_mongo": len(changed_ids),
        "changed_in_place_mysql": changed_mysql,
    }
    if not apply:
        return {"dry_run": True, **plan}
    for i in range(0, len(new_ids), CHUNK):
        await _mongo_copy(
            db[M_LIVE],
            db[M_MANIFEST],
            {"_id": {"$in": new_ids[i : i + CHUNK]}},
            overwrite=True,
        )
    for i in range(0, len(changed_ids), CHUNK):
        await _mongo_copy(
            db[M_LIVE],
            db[M_CHANGED],
            {"_id": {"$in": changed_ids[i : i + CHUNK]}},
            overwrite=True,
        )
    _create_like(engine, CHANGED)
    _sql(
        engine,
        f"{_insert_ignore(engine)} INTO {CHANGED} SELECT l.* FROM {LIVE} l "  # noqa: S608
        f"JOIN {PRE} p ON l.id=p.id WHERE NOT ({same})",
    )
    _create_like(engine, MANIFEST)
    _sql(
        engine,
        f"{_insert_ignore(engine)} INTO {MANIFEST} SELECT l.* FROM {LIVE} l "  # noqa: S608
        f"LEFT JOIN {PRE} p ON l.id=p.id WHERE p.id IS NULL "
        f"AND l.symbol IN ({_SYM_LIST}) AND l.timestamp>:lo AND l.timestamp<=:hi",
        lo=_naive(LAST_OLD_RECORD),
        hi=_naive(snapshot_at),
    )
    return {
        **plan,
        "recorded_changed_mongo": await db[M_CHANGED].count_documents({}),
        "recorded_mongo": await db[M_MANIFEST].count_documents({}),
        "recorded_mysql": _scalar(engine, f"SELECT COUNT(*) FROM {MANIFEST}"),  # noqa: S608
    }


async def step_rollback(
    db: Any,
    engine: Any,
    *,
    apply: bool,
    confirmed: bool,
    max_delete: int,
) -> dict[str, Any]:
    """Restore quarantined/backup rows; remove only rows listed in the backfill manifest."""
    if not (
        _table_exists(engine, FULL_BAK)
        and await db[M_FULL_BAK].count_documents({}) > 0
        and _scalar(engine, f"SELECT COUNT(*) FROM {FULL_BAK}") > 0  # noqa: S608
    ):
        return {"stopped": "full backup missing or empty; rollback refused"}
    if (
        not _table_exists(engine, MANIFEST)
        or await db[M_MANIFEST].count_documents({}) == 0
    ):
        return {"stopped": "no backfill manifest; rollback refused"}
    full_ids = set(await _ids(db[M_FULL_BAK], {}))
    # delete a manifest row only while live still equals the refetch copy
    mongo_cand: list[dict[str, Any]] = []
    skipped_del_mongo = 0
    async for copy in db[M_MANIFEST].find({}):
        if copy["_id"] in full_ids:
            continue
        live_doc = await db[M_LIVE].find_one({"_id": copy["_id"]})
        if live_doc is None:
            continue
        if live_doc == copy:
            mongo_cand.append(copy)
        else:
            skipped_del_mongo += 1
    same_m = _equal_cols(engine, "l", "m")
    absent = (
        f"FROM {LIVE} l JOIN {MANIFEST} m ON l.id=m.id "  # noqa: S608
        f"LEFT JOIN {FULL_BAK} b ON l.id=b.id WHERE b.id IS NULL"
    )
    mysql_cand = _scalar(engine, f"SELECT COUNT(*) {absent} AND {same_m}")  # noqa: S608
    skipped_del_mysql = _scalar(engine, f"SELECT COUNT(*) {absent}") - mysql_cand  # noqa: S608
    plan = {
        "mongo_quarantine_to_restore": await db[M_QUAR].count_documents({}),
        "mysql_quarantine_to_restore": _scalar(engine, f"SELECT COUNT(*) FROM {QUAR}")  # noqa: S608
        if _table_exists(engine, QUAR)
        else 0,
        "mongo_to_delete": len(mongo_cand),
        "mysql_to_delete": mysql_cand,
        "skipped_changed_since_mongo": skipped_del_mongo,
        "skipped_changed_since_mysql": skipped_del_mysql,
    }
    if len(mongo_cand) > max_delete or mysql_cand > max_delete:
        return {"stopped": f"delete plan above --max-delete {max_delete}", **plan}
    if not apply:
        return {"dry_run": True, **plan}
    if not confirmed:
        return {"stopped": "--confirm-rollback missing", **plan}
    await _mongo_copy(db[M_QUAR], db[M_LIVE], {}, overwrite=False)
    await _mongo_copy(db[M_BAD_BAK], db[M_LIVE], {}, overwrite=False)
    for table in (QUAR, BAK):
        if _table_exists(engine, table):
            _sql(engine, f"{_insert_ignore(engine)} INTO {LIVE} SELECT * FROM {table}")  # noqa: S608
    # rows the refetch overwrote in place: put the snapshot value back, but only
    # while the live row still equals what the refetch wrote
    restored_mongo = skipped_mongo = 0
    async for written in db[M_CHANGED].find({}):
        live = await db[M_LIVE].find_one({"_id": written["_id"]})
        before = await db[M_PRE].find_one({"_id": written["_id"]})
        if live == written and before is not None:
            # the expected value is in the filter, so a write since the read is not lost
            res = await db[M_LIVE].replace_one(_exact(written), before)
            if res.matched_count == 1:
                restored_mongo += 1
            else:
                skipped_mongo += 1
        else:
            skipped_mongo += 1
    skipped_mysql = 0
    if _table_exists(engine, CHANGED):
        same = _equal_cols(engine, "l", "c")
        matching = _scalar(
            engine,
            f"SELECT COUNT(*) FROM {PRE} p JOIN {LIVE} l ON l.id=p.id "  # noqa: S608
            f"JOIN {CHANGED} c ON c.id=p.id WHERE {same}",
        )
        skipped_mysql = _scalar(engine, f"SELECT COUNT(*) FROM {CHANGED}") - matching  # noqa: S608
        _sql(
            engine,
            f"REPLACE INTO {LIVE} SELECT p.* FROM {PRE} p "  # noqa: S608
            f"JOIN {LIVE} l ON l.id=p.id JOIN {CHANGED} c ON c.id=p.id WHERE {same}",
        )
    removed_mongo = 0
    for copy in mongo_cand:
        # delete only while the whole doc still equals the refetch copy
        removed = (await db[M_LIVE].delete_many(_exact(copy))).deleted_count
        removed_mongo += removed
        skipped_del_mongo += 1 - removed
    removed_mysql = _sql(
        engine,
        f"DELETE FROM {LIVE} WHERE id IN (SELECT m.id FROM {MANIFEST} m "  # noqa: S608
        f"LEFT JOIN {FULL_BAK} b ON m.id=b.id WHERE b.id IS NULL) "
        f"AND EXISTS (SELECT 1 FROM {MANIFEST} m WHERE m.id={LIVE}.id "
        f"AND {_equal_cols(engine, LIVE, 'm')})",
    ).rowcount
    return {
        **plan,
        "skipped_changed_since_mongo": skipped_del_mongo,  # includes writes since plan
        "restored_in_place_mongo": restored_mongo,
        "skipped_in_place_mongo": skipped_mongo,
        "skipped_in_place_mysql": skipped_mysql,
        "removed_mongo": removed_mongo,
        "removed_mysql": removed_mysql,
    }


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "step",
        choices=[
            "backup",
            "counts",
            "quarantine",
            "snapshot",
            "manifest",
            "verify",
            "rollback",
        ],
    )
    p.add_argument("--apply", action="store_true", help="write; default is dry-run")
    p.add_argument("--since", default=DEFAULT_SINCE)
    p.add_argument("--confirm-rollback", action="store_true")
    p.add_argument("--force-snapshot", action="store_true")
    p.add_argument("--max-delete", type=int, default=5000)
    return p


async def _main(args: argparse.Namespace) -> int:
    uri = os.getenv("MYSQL_URI")
    if not uri:
        logger.error("MYSQL_URI is not set")
        return 2
    engine = build_engine(uri, role="adhoc")
    configure_utc_session(engine)
    client: Any = AsyncIOMotorClient(constants.MONGODB_URL)
    db = client[constants.CANDLE_MONGO_DATABASE]
    since = _ts(args.since)
    try:
        if args.step == "counts":
            res = await step_counts(db, engine, since)
        elif args.step == "backup":
            res = await step_backup(db, engine, args.apply)
        elif args.step == "quarantine":
            res = await step_quarantine(db, engine, args.apply)
        elif args.step == "snapshot":
            res = await step_snapshot(db, engine, args.apply, args.force_snapshot)
        elif args.step == "manifest":
            res = await step_manifest(db, engine, args.apply)
        elif args.step == "verify":
            res = step_verify(engine, since)
        else:
            res = await step_rollback(
                db,
                engine,
                apply=args.apply,
                confirmed=args.confirm_rollback,
                max_delete=args.max_delete,
            )
    finally:
        client.close()
        mark_engine_closing(engine)
    for key, value in res.items():
        print(f"{key}: {value}")
    return 3 if "stopped" in res else 0


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    sys.exit(asyncio.run(_main(_parser().parse_args())))


if __name__ == "__main__":
    main()
