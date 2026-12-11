"""Back up and quarantine funding_rates rows stored under symbol='rates' (dm#1056).

Run inside a data-manager pod or Job (uses MONGODB_URL and MYSQL_URI). Every
step is dry-run unless --apply is given. Rows are copied before they are
removed, and the removal only happens when the copy counts match.

Steps (``python -m data_manager.maintenance.funding_rates_rates_quarantine_1056 STEP``):
  backup      copy 'rates' docs/rows and a full Mongo dump to *_bak_1056
  counts      print counts and the per-symbol baseline since --since
  quarantine  copy 'rates' rows to *_quarantine_1056, compare, then remove them
  verify      per symbol: records, per-day rate, max gap (hours), 'rates' left
  rollback    merge quarantine back, restore backup rows, remove backfill rows
              of the real symbols later than --since up to --until (required)

Side tables stay in place; a later step drops them. Real-symbol rows are never
touched except by ``rollback`` (rows after the backfill window start only).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import UTC, datetime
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
QUAR = f"{SCHEMA}.funding_rates_quarantine_1056"
M_LIVE = "funding_rates"
M_BAD_BAK = "funding_rates_bak_1056"
M_FULL_BAK = "funding_rates_full_bak_1056"
M_QUAR = "funding_rates_quarantine_1056"
TOLERANCE = 0.05
EXPECT_MONGO = 900
EXPECT_MYSQL = 524
DEFAULT_SINCE = "2026-08-21T00:00:00+00:00"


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


def _since(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _mongo_copy(src: Any, dst: Any, query: dict[str, Any]) -> int:
    """Insert missing docs (same _id) from src to dst; return dst count for query."""
    async for doc in src.find(query):
        await dst.replace_one({"_id": doc["_id"]}, doc, upsert=True)
    return await dst.count_documents(query)


def _sql(engine: sa.engine.Engine, text: str, **params: Any) -> Any:
    with engine.begin() as conn:
        return conn.execute(sa.text(text), params)


def _scalar(engine: sa.engine.Engine, text: str, **params: Any) -> int:
    with engine.connect() as conn:
        return int(conn.execute(sa.text(text), params).scalar() or 0)


def _table_exists(engine: sa.engine.Engine, table: str) -> bool:
    schema, name = table.split(".")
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


def _mysql_copy(engine: sa.engine.Engine, src: str, dst: str, where: str) -> int:
    _sql(engine, f"CREATE TABLE IF NOT EXISTS {dst} LIKE {LIVE}")  # noqa: S608
    _sql(engine, f"INSERT IGNORE INTO {dst} SELECT * FROM {src} WHERE {where}")  # noqa: S608
    return _scalar(engine, f"SELECT COUNT(*) FROM {dst} WHERE {where}")  # noqa: S608


async def step_counts(db: Any, engine: Any, since: datetime) -> dict[str, Any]:
    mongo_bad = await db[M_LIVE].count_documents({"symbol": BAD})
    mysql_bad = _scalar(engine, f"SELECT COUNT(*) FROM {LIVE} WHERE symbol=:s", s=BAD)  # noqa: S608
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
                t=since.replace(tzinfo=None),
            ),
        }
    out["baseline_since"] = base
    return out


async def step_backup(db: Any, engine: Any, apply: bool) -> dict[str, Any]:
    c = await step_counts(db, engine, _since(DEFAULT_SINCE))
    if not (c["mongo_ok"] and c["mysql_ok"]):
        return {"stopped": "counts more than 5% off expectation", **c}
    if not apply:
        return {"dry_run": True, **c}
    mongo_bad = await _mongo_copy(db[M_LIVE], db[M_BAD_BAK], {"symbol": BAD})
    mongo_full = await _mongo_copy(db[M_LIVE], db[M_FULL_BAK], {})
    mysql_bad = _mysql_copy(engine, LIVE, BAK, f"symbol='{BAD}'")
    return {
        **c,
        "bak_mongo_rates": mongo_bad,
        "bak_mongo_full": mongo_full,
        "bak_mysql_rates": mysql_bad,
    }


async def step_quarantine(db: Any, engine: Any, apply: bool) -> dict[str, Any]:
    c = await step_counts(db, engine, _since(DEFAULT_SINCE))
    if not (c["mongo_ok"] and c["mysql_ok"]):
        return {"stopped": "counts more than 5% off expectation", **c}
    if not apply:
        return {"dry_run": True, **c}
    # Backup must already match the live 'rates' rows.
    if await db[M_BAD_BAK].count_documents({"symbol": BAD}) < c["mongo_rates"]:
        return {"stopped": "mongo backup incomplete; run backup first", **c}
    if (
        not _table_exists(engine, BAK)
        or _scalar(
            engine,
            f"SELECT COUNT(*) FROM {BAK} WHERE symbol='{BAD}'",  # noqa: S608
        )
        < c["mysql_rates"]
    ):
        return {"stopped": "mysql backup incomplete; run backup first", **c}
    q_mongo = await _mongo_copy(db[M_LIVE], db[M_QUAR], {"symbol": BAD})
    q_mysql = _mysql_copy(engine, LIVE, QUAR, f"symbol='{BAD}'")
    if q_mongo != c["mongo_rates"] or q_mysql != c["mysql_rates"]:
        return {"stopped": "quarantine counts differ; nothing removed", **c}
    removed_mongo = (await db[M_LIVE].delete_many({"symbol": BAD})).deleted_count
    removed_mysql = _sql(engine, f"DELETE FROM {LIVE} WHERE symbol=:s", s=BAD).rowcount  # noqa: S608
    return {
        **c,
        "quarantined_mongo": q_mongo,
        "quarantined_mysql": q_mysql,
        "removed_mongo": removed_mongo,
        "removed_mysql": removed_mysql,
    }


def step_verify(engine: Any, since: datetime) -> dict[str, Any]:
    out: dict[str, Any] = {
        "rates_left_mysql": _scalar(
            engine, f"SELECT COUNT(*) FROM {LIVE} WHERE symbol=:s", s=BAD
        )
    }  # noqa: S608
    days = max((datetime.now(UTC) - since).total_seconds() / 86400, 1e-9)
    for sym in SYMBOLS:
        with engine.connect() as conn:
            rows = conn.execute(
                sa.text(
                    f"SELECT timestamp FROM {LIVE} WHERE symbol=:s AND timestamp>=:t"  # noqa: S608
                ),
                {"s": sym, "t": since.replace(tzinfo=None)},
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


async def step_rollback(
    db: Any, engine: Any, apply: bool, since: datetime, until: datetime
) -> dict[str, Any]:
    plan = {
        "mongo_to_merge": await db[M_QUAR].count_documents({}),
        "mysql_to_merge": _scalar(engine, f"SELECT COUNT(*) FROM {QUAR}")  # noqa: S608
        if _table_exists(engine, QUAR)
        else 0,
    }
    if not apply:
        return {"dry_run": True, **plan}
    await _mongo_copy(db[M_QUAR], db[M_LIVE], {})
    await _mongo_copy(db[M_BAD_BAK], db[M_LIVE], {})
    if _table_exists(engine, QUAR):
        _sql(engine, f"INSERT IGNORE INTO {LIVE} SELECT * FROM {QUAR}")  # noqa: S608
    if _table_exists(engine, BAK):
        _sql(engine, f"INSERT IGNORE INTO {LIVE} SELECT * FROM {BAK}")  # noqa: S608
    # Backfill rows: only the ten real symbols, after the old last record.
    cut = datetime(2026, 8, 21, 16, 5, 11, tzinfo=UTC)
    lo = max(since, cut)
    m_del = (
        await db[M_LIVE].delete_many(
            {"symbol": {"$in": list(SYMBOLS)}, "timestamp": {"$gte": lo, "$lte": until}}
        )
    ).deleted_count
    in_list = ",".join(f"'{s}'" for s in SYMBOLS)  # constants only
    s_del = _sql(
        engine,
        f"DELETE FROM {LIVE} WHERE symbol IN ({in_list}) "  # noqa: S608
        "AND timestamp>=:lo AND timestamp<=:hi",
        lo=lo.replace(tzinfo=None),
        hi=until.replace(tzinfo=None),
    ).rowcount
    return {**plan, "backfill_removed_mongo": m_del, "backfill_removed_mysql": s_del}


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "step", choices=["backup", "counts", "quarantine", "verify", "rollback"]
    )
    p.add_argument("--apply", action="store_true", help="write; default is dry-run")
    p.add_argument("--since", default=DEFAULT_SINCE)
    p.add_argument("--until", default=None, help="rollback: end of backfill window")
    return p


async def _main(args: argparse.Namespace) -> int:
    uri = os.getenv("MYSQL_URI")
    if not uri:
        logger.error("MYSQL_URI is not set")
        return 2
    engine = build_engine(uri, role="adhoc")
    configure_utc_session(engine)
    client = AsyncIOMotorClient(constants.MONGODB_URL)
    db = client[constants.CANDLE_MONGO_DATABASE]
    since = _since(args.since)
    try:
        if args.step == "counts":
            res = await step_counts(db, engine, since)
        elif args.step == "backup":
            res = await step_backup(db, engine, args.apply)
        elif args.step == "quarantine":
            res = await step_quarantine(db, engine, args.apply)
        elif args.step == "verify":
            res = step_verify(engine, since)
        else:
            if not args.until:
                logger.error("rollback needs --until")
                return 2
            res = await step_rollback(db, engine, args.apply, since, _since(args.until))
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
