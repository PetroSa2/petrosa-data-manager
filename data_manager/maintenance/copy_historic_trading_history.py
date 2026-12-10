"""Copy MongoDB trading history into the durable MySQL tables."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from bson import json_util

import constants
from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.db.mysql_adapter import MySQLAdapter
from data_manager.db.write_result import WriteResult
from data_manager.models.execution_event import ExecutionEvent, KeyedExecutionEvent
from data_manager.models.market_data import TradeFill

COLLECTIONS = ("execution_events", "trades")
MODEL_TYPES = {"execution_events": ExecutionEvent, "trades": TradeFill}
# The column an insert-only write matches duplicates on (never rewritten, never the surrogate id).
NATURAL_KEYS = {"execution_events": "event_key", "trades": ("symbol", "trade_id")}


def _timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        numeric: Decimal | None = None
        if not isinstance(value, bool) and isinstance(value, int | float | Decimal):
            numeric = Decimal(str(value))
        elif isinstance(value, str):
            try:
                numeric = Decimal(value)
            except (InvalidOperation, ValueError):
                numeric = None

        if numeric is not None:
            if not numeric.is_finite():
                raise ValueError(f"invalid numeric timestamp: {value!r}")
            if abs(numeric) >= Decimal("1e11"):
                numeric /= Decimal(1000)
            try:
                parsed = datetime.fromtimestamp(float(numeric), UTC)
            except (OverflowError, OSError, ValueError) as exc:
                raise ValueError(f"invalid epoch timestamp: {value!r}") from exc
        else:
            timestamp = str(value)
            if timestamp.endswith("Z"):
                if re.search(r"[+-]\d{2}:\d{2}Z$", timestamp):
                    timestamp = timestamp[:-1]
                else:
                    timestamp = f"{timestamp[:-1]}+00:00"
            try:
                parsed = datetime.fromisoformat(timestamp)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid timestamp: {value!r}") from exc
    try:
        return (
            parsed.replace(tzinfo=UTC)
            if parsed.tzinfo is None
            else parsed.astimezone(UTC)
        )
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"invalid timestamp: {value!r}") from exc


def _collection_names(names: list[str], requested: str | None) -> list[str]:
    selected = [
        name
        for name in names
        if name == "execution_events" or name == "trades" or name.startswith("trades_")
    ]
    if requested is None:
        return sorted(selected)
    if requested not in selected:
        raise ValueError(f"copy collection not found: {requested}")
    return [requested]


def _checkpoint(path: Path | None) -> dict[str, Any]:
    """Read the checkpoint file: per collection a legacy timestamp string or a ``{timestamp, _id}`` object."""
    if path is None or not path.exists():
        return {}
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("checkpoint must contain an object")
    return {
        str(key): item if isinstance(item, dict) else str(item)
        for key, item in value.items()
    }


def _save_checkpoint(path: Path, values: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(values, sort_keys=True) + "\n")
    os.replace(temporary, path)


def _position(timestamp: datetime, doc_id: Any) -> dict[str, Any]:
    """The compound checkpoint: ``_id`` is stored as extended JSON so an ObjectId survives the file."""
    return {
        "timestamp": timestamp.isoformat(),
        "_id": json.loads(json_util.dumps(doc_id)),
    }


def _resume_query(
    saved: Any, since: datetime | None, until: datetime | None
) -> dict[str, Any]:
    """Build the Mongo filter. A compound checkpoint resumes strictly after ``(timestamp, _id)``;
    a legacy string checkpoint resumes with ``$gte`` (the write is insert-only, so a repeat is harmless).
    shortcut: the equality on ``timestamp`` matches BSON dates only; a document whose ``timestamp`` is stored
    as a string or number was never reachable by a date bound either. Upgrade if such documents must resume."""
    bound: dict[str, Any] = {}
    if since:
        bound["$gt"] = since
    if until:
        bound["$lt"] = until
    query: dict[str, Any] = {}
    if isinstance(saved, dict):
        at = _timestamp(saved["timestamp"])
        doc_id = json_util.loads(json.dumps(saved["_id"]))
        query["$or"] = [
            {"timestamp": {"$gt": at}},
            {"timestamp": at, "_id": {"$gt": doc_id}},
        ]
        if since is None or at > since:
            bound["$gte"] = at
            bound.pop("$gt", None)
    elif saved:
        at = _timestamp(saved)
        if since is None or at >= since:
            bound["$gte"] = at
            bound.pop("$gt", None)
    if bound:
        query["timestamp"] = bound
    return query


def _model(collection: str, document: dict[str, Any]) -> Any:
    value = {key: item for key, item in document.items() if key != "_id"}
    value["timestamp"] = _timestamp(value["timestamp"])
    if collection != "execution_events":
        order_id = value["order_id"]
        if isinstance(order_id, int | float | Decimal) and not isinstance(
            order_id, bool
        ):
            if not Decimal(str(order_id)).is_finite():
                raise ValueError(f"invalid order ID: {order_id!r}")
            value["order_id"] = str(order_id)
        value["trade_time"] = _timestamp(value["trade_time"])
        value["extracted_at"] = _timestamp(value["extracted_at"])
    if collection == "execution_events":
        # The MySQL event_key is the Mongo _id, as in the live copy: the fallback order_id:event_type would
        # fold several fills of one order (and equal order ids on two symbols) into one row (#1034).
        return KeyedExecutionEvent(**value, event_key=str(document["_id"]))
    return MODEL_TYPES["trades"](**value)


async def copy_collection(
    mongo_collection: Any,
    mysql: Any,
    collection: str,
    *,
    batch_size: int,
    apply: bool,
    checkpoint: dict[str, Any],
    checkpoint_path: Path | None,
    since: datetime | None,
    until: datetime | None,
) -> dict[str, Any]:
    query = _resume_query(checkpoint.get(collection), since, until)
    cursor = mongo_collection.find(query).sort([("timestamp", 1), ("_id", 1)])
    counts: Counter[str] = Counter()
    invalid = 0
    copied = 0
    inserted = 0
    duplicates = 0
    failed = 0
    conflicts = 0
    # Once a batch has failed rows the checkpoint stops moving, so a re-run retries them.
    advance = True
    while True:
        documents = await cursor.to_list(length=batch_size)
        if not documents:
            break
        models = []
        ids: list[Any] = []
        last: tuple[datetime, Any] | None = None
        for document in documents:
            try:
                model = _model(collection, dict(document))
            except (KeyError, TypeError, ValueError):
                invalid += 1
                continue
            models.append(model)
            ids.append(document["_id"])
            last = (_timestamp(document["timestamp"]), document["_id"])
            counts[model.timestamp.astimezone(UTC).date().isoformat()] += 1
        if models and apply:
            table = "execution_events" if collection == "execution_events" else "trades"
            result: WriteResult = mysql.write_batch(
                models,
                table,
                batch_size,
                insert_only=True,
                natural_key=NATURAL_KEYS[table],
            )
            inserted += result.inserted
            duplicates += result.duplicates
            failed += result.failed
            if result.failed:
                advance = False
            else:
                # Stamp only rows MySQL confirmed, so the Mongo TTL can expire them. Only the exact
                # (symbol, trade_id) pair confirms a row; another symbol's trade_id (old global index) is not this row.
                stampable = ids
                if table == "trades":
                    stored = mysql.existing_trade_keys([m.trade_id for m in models])
                    stampable = [
                        doc_id
                        for doc_id, m in zip(ids, models, strict=True)
                        if (m.symbol, m.trade_id) in stored
                    ]
                    conflicts += len(ids) - len(stampable)
                await mongo_collection.update_many(
                    {"_id": {"$in": stampable}, "mysql_copied_at": {"$exists": False}},
                    {"$set": {"mysql_copied_at": datetime.now(UTC)}},
                )
            if advance and checkpoint_path and last:
                checkpoint[collection] = _position(*last)
                _save_checkpoint(checkpoint_path, checkpoint)
        copied += len(models)
    return {
        "collection": collection,
        "rows": copied,
        "invalid": invalid,
        "inserted": inserted,
        "duplicates": duplicates,
        "failed": failed,
        "trade_id_conflicts": conflicts,
        "days": dict(sorted(counts.items())),
    }


async def run(args: argparse.Namespace) -> list[dict[str, Any]]:
    mongo = MongoDBAdapter(
        constants.MONGODB_URL, database_name=constants.CANDLE_MONGO_DATABASE
    )
    mysql = MySQLAdapter(constants.MYSQL_URI, role="adhoc")
    mongo.connect()
    mysql.connect()
    try:
        names = await mongo.list_collections()
        selected = _collection_names(names, args.collection)
        if not selected:
            raise RuntimeError("no execution_events or trades collections found")
        checkpoint = _checkpoint(args.checkpoint)
        since = _timestamp(args.since) if args.since else None
        until = _timestamp(args.until) if args.until else None
        results = []
        for name in selected:
            collection_handle = mongo.db[name]
            if args.apply:
                # Backs the (timestamp, _id) sort and resume filter; idempotent.
                await collection_handle.create_index(
                    [("timestamp", 1), ("_id", 1)], name="timestamp_id", background=True
                )
            results.append(
                await copy_collection(
                    collection_handle,
                    mysql,
                    name,
                    batch_size=args.batch_size,
                    apply=args.apply,
                    checkpoint=checkpoint,
                    checkpoint_path=args.checkpoint,
                    since=since,
                    until=until,
                )
            )
        return results
    finally:
        mongo.disconnect()
        mysql.disconnect()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", choices=COLLECTIONS)
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    results = asyncio.run(run(args))
    print(json.dumps(results, sort_keys=True))
    if args.apply and any(
        result["inserted"] + result["duplicates"] != result["rows"]
        for result in results
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
