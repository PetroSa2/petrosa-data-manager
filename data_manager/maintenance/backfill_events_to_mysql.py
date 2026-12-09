"""Backfill MongoDB audit events into the durable MySQL archive.

The command is intentionally dry-run by default.  Use ``--apply`` only after
reviewing the reported counts; MySQL writes are idempotent on ``event_key``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import constants
from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.db.mysql_adapter import MySQLAdapter
from data_manager.models.alert import AlertEvent
from data_manager.models.execution_event import ExecutionEvent, KeyedExecutionEvent
from data_manager.models.intent import IntentEvent
from data_manager.models.market_data import FundingRate
from data_manager.models.pnl_event import KeyedPnlEvent, PnlEvent

logger = logging.getLogger(__name__)

EVENT_SPECS: tuple[tuple[str, type[Any]], ...] = (
    ("execution_events", ExecutionEvent),
    ("pnl_events", PnlEvent),
    ("intents", IntentEvent),
    ("alerts", AlertEvent),
    ("funding_rates", FundingRate),
)

KEYED_MODELS: dict[str, type[Any]] = {
    "execution_events": KeyedExecutionEvent,
    "pnl_events": KeyedPnlEvent,
}


async def backfill_collection(
    mongo_collection: Any,
    mysql_adapter: Any,
    collection: str,
    model_factory: Callable[..., Any],
    *,
    batch_size: int = 500,
    dry_run: bool = True,
) -> int:
    """Copy one Mongo collection in bounded batches and return valid count."""
    cursor = mongo_collection.find({})
    total = 0
    while True:
        documents = await cursor.to_list(length=batch_size)
        if not documents:
            break
        models = []
        ids = []
        for document in documents:
            document = dict(document)
            doc_id = document.pop("_id", None)
            try:
                if collection in KEYED_MODELS and doc_id is not None:
                    # The MySQL event_key is the Mongo _id, as in the live copy (#1034).
                    models.append(
                        KEYED_MODELS[collection](**document, event_key=str(doc_id))
                    )
                else:
                    models.append(model_factory(**document))
                ids.append(doc_id)
            except Exception:
                logger.warning(
                    "Skipping invalid %s document during backfill",
                    collection,
                    exc_info=True,
                )
        total += len(models)
        if models and not dry_run:
            result = mysql_adapter.write(models, collection)
            # Stamp only after MySQL confirmed every row, so the Mongo TTL cannot expire an uncopied row.
            if getattr(result, "failed", 1) == 0:
                await mongo_collection.update_many(
                    {"_id": {"$in": ids}, "mysql_copied_at": {"$exists": False}},
                    {"$set": {"mysql_copied_at": datetime.now(UTC)}},
                )
    return total


async def run_backfill(
    mongo_adapter: Any,
    mysql_adapter: Any,
    *,
    batch_size: int = 500,
    dry_run: bool = True,
    collections: list[str] | None = None,
) -> dict[str, int]:
    """Backfill selected durable streams and return per-collection counts."""
    counts: dict[str, int] = {}
    selected = collections or ["execution_events", "pnl_events"]
    for collection, model_factory in EVENT_SPECS:
        if collection not in selected:
            continue
        mongo_collections = [collection]
        if collection == "funding_rates":
            names = mongo_adapter.db.list_collection_names()
            if hasattr(names, "__await__"):
                names = await names
            mongo_collections = [
                name for name in names if name.startswith("funding_rates_")
            ]
        count = 0
        for mongo_name in mongo_collections:
            count += await backfill_collection(
                mongo_adapter.db[mongo_name],
                mysql_adapter,
                collection,
                model_factory,
                batch_size=batch_size,
                dry_run=dry_run,
            )
        counts[collection] = count
    return counts


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write rows to MySQL")
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="report counts without writing (the default)",
    )
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument(
        "--collections",
        default=None,
        help="comma-separated collections (default: all durable collections)",
    )
    return parser.parse_args(argv)


async def _amain(args: argparse.Namespace) -> int:
    if args.batch_size < 1:
        raise ValueError("--batch-size must be positive")
    mongo = MongoDBAdapter(connection_string=constants.MONGODB_URL)
    mysql = MySQLAdapter(connection_string=constants.MYSQL_URI, role="adhoc")
    mongo.connect()
    mysql.connect()
    try:
        counts = await run_backfill(
            mongo,
            mysql,
            batch_size=args.batch_size,
            dry_run=not args.apply,
            collections=(
                [item.strip() for item in args.collections.split(",") if item.strip()]
                if getattr(args, "collections", None)
                else None
            ),
        )
        mode = "apply" if args.apply else "dry-run"
        print(
            "mode="
            + mode
            + " "
            + " ".join(f"{key}={value}" for key, value in counts.items())
        )
        return 0
    finally:
        mongo.disconnect()
        mysql.disconnect()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(_amain(_parse_args(argv)))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
