"""Leader-only MySQL re-copy of Mongo ``pnl_events`` and ``funding_rates`` (petrosa-data-manager#892).

MySQL is the permanent lake. The Mongo TTL of both collections only applies to documents that carry
``mysql_copied_at`` (see ``persistence_registry.ttl_policy_for_collection``), so a failed live copy is
never lost: the document stays in Mongo and this job retries it until MySQL accepts it.

Same pattern as ``ExecutionEventsRecopy`` (#914): read documents without ``mysql_copied_at`` older than a
grace period, oldest first; write them to MySQL with an idempotent upsert; stamp ``mysql_copied_at`` only
after MySQL reports no failed rows. Old documents written before the gate existed are copied and stamped
the same way, so they are neither deleted early nor kept forever.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from data_manager.api.middleware import metrics
from data_manager.consumer.execution_events_consumer import (
    MySqlRejectedRows,
    is_permanent_row_error,
)
from data_manager.db.repositories.funding_repository import FundingRateMySQLRow
from data_manager.maintenance.copy_historic_trading_history import _timestamp
from data_manager.models.market_data import FundingRate
from data_manager.models.pnl_event import KeyedPnlEvent, PnlEvent

logger = logging.getLogger(__name__)

#: Labelled fallbacks, overridable by environment.
RECOPY_INTERVAL_SECONDS = float(
    os.getenv("MYSQL_ARCHIVE_RECOPY_INTERVAL_SECONDS", "300")
)
RECOPY_BATCH = int(os.getenv("MYSQL_ARCHIVE_RECOPY_BATCH", "200"))
RECOPY_GRACE_SECONDS = float(os.getenv("MYSQL_ARCHIVE_RECOPY_GRACE_SECONDS", "300"))
RECOPY_BACKLOG_PAUSE_SECONDS = float(
    os.getenv("MYSQL_ARCHIVE_RECOPY_BACKLOG_PAUSE_SECONDS", "5")
)
_MAX_TIME_MS = 10_000
#: Covers the unstamped scan (a missing field is the index's null key).
RECOPY_INDEX_NAME = "mysql_copied_at_timestamp"
RECOPY_INDEX_KEYS = [("mysql_copied_at", 1), ("timestamp", 1)]


def _pnl_model(document: dict[str, Any]) -> KeyedPnlEvent:
    # The MySQL event_key is the Mongo _id, as in the live copy: the decision:kind:timestamp fallback would
    # fold two fills of one decision at one instant into one row (#1034).
    return KeyedPnlEvent(
        **{k: v for k, v in document.items() if k in PnlEvent.model_fields},
        event_key=str(document["_id"]),
    )


def _funding_row(document: dict[str, Any]) -> FundingRateMySQLRow:
    rate = FundingRate(
        **{k: v for k, v in document.items() if k in FundingRate.model_fields}
    )
    # Same row shape and id as FundingRepository._persist_mysql, so a re-copy is an upsert of that row.
    return FundingRateMySQLRow(
        id=f"{rate.symbol}:{rate.timestamp.isoformat()}",
        symbol=rate.symbol,
        timestamp=rate.timestamp,
        funding_rate=rate.funding_rate,
        funding_time=rate.next_funding_time or rate.timestamp,
        mark_price=rate.mark_price,
        extracted_at=datetime.now(UTC),
    )


def _parse_timestamp(document: dict[str, Any]) -> dict[str, Any]:
    """Return the document with a string ``timestamp`` parsed to an aware UTC datetime (Mongo is not touched)."""
    value = document.get("timestamp")
    if not isinstance(value, str):
        return document
    # Stored strings end in '+00:00Z', which datetime.fromisoformat rejects; _timestamp handles it.
    return {**document, "timestamp": _timestamp(value)}


#: collection -> converter from a Mongo document to the model MySQLAdapter.write takes.
CONVERTERS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "pnl_events": _pnl_model,
    "funding_rates": _funding_row,
}


class MysqlArchiveRecopy:
    """Copies one collection's documents without ``mysql_copied_at`` to MySQL while this pod leads.

    A document MySQL permanently rejects (a data error on that row) is logged once at ERROR, counted,
    and skipped for the rest of this process; it stays in Mongo and, having no stamp, never expires.
    A transient MySQL error aborts the run without stamping anything past it.
    shortcut: the skip set is in memory, so a restart retries each rejected row once; persist a
    failure mark if rejected rows become common.
    """

    def __init__(
        self, db_manager: Any, collection: str, leader_election: Any = None
    ) -> None:
        if collection not in CONVERTERS:
            raise ValueError(f"no MySQL re-copy for {collection}")
        self.db_manager = db_manager
        self.collection = collection
        self.leader_election = leader_election
        self.running = False
        self._skip: set[Any] = set()
        self._last_read = 0

    def _converter(self) -> Callable[[dict[str, Any]], Any]:
        return CONVERTERS[self.collection]

    def _is_leader(self) -> bool:
        if not self.leader_election:
            return True
        return bool(getattr(self.leader_election, "is_leader", False))

    def _write(self, models: list[Any]) -> None:
        result = self.db_manager.mysql_adapter.write(
            models, self.collection, data_errors_spare_breaker=True
        )
        if getattr(result, "failed", 0):
            raise MySqlRejectedRows(f"MySQL write failed for {result.failed} rows")

    async def _stamp(self, ids: list[Any]) -> None:
        await self.db_manager.mongodb_adapter.db[self.collection].update_many(
            {"_id": {"$in": ids}, "mysql_copied_at": {"$exists": False}},
            {"$set": {"mysql_copied_at": datetime.now(UTC)}},
        )

    def _reject(self, doc_id: Any, reason: str, exc: Exception) -> None:
        self._skip.add(doc_id)
        metrics.MYSQL_ARCHIVE_RECOPY_SKIPPED.labels(
            collection=self.collection, reason=reason
        ).inc()
        logger.error(
            "%s recopy skipped %s (%s): %s: %s",
            self.collection,
            doc_id,
            reason,
            type(exc).__name__,
            exc,
        )

    async def _copy(self, items: list[tuple[Any, Any]]) -> int:
        """Copy and stamp a batch; on a permanent row error retry row by row to isolate the bad rows."""
        try:
            await asyncio.to_thread(self._write, [m for _, m in items])
            await self._stamp([i for i, _ in items])
            return len(items)
        except Exception as batch_exc:
            if not is_permanent_row_error(batch_exc):
                raise
        copied = 0
        for doc_id, model in items:
            try:
                await asyncio.to_thread(self._write, [model])
                await self._stamp([doc_id])
                copied += 1
            except Exception as row_exc:
                if not is_permanent_row_error(row_exc):
                    raise
                self._reject(doc_id, "mysql_rejected", row_exc)
        return copied

    async def run_once(self, now: datetime | None = None) -> int:
        mongodb = self.db_manager.mongodb_adapter
        if (
            self.db_manager.mysql_adapter is None
            or getattr(mongodb, "db", None) is None
        ):
            return 0
        cutoff = (now or datetime.now(UTC)) - timedelta(seconds=RECOPY_GRACE_SECONDS)
        # Some documents store ``timestamp`` as an ISO string; a date ``$lt`` never matches them (BSON type
        # bracketing), so a second branch compares strings. Both branches use the (mysql_copied_at, timestamp)
        # index; strings sort before dates, so the oldest-first sort pages through them first.
        # shortcut: the string branch is a lexicographic compare, exact for ISO strings, upgrade to $toDate if
        # other formats appear.
        query: dict[str, Any] = {
            "mysql_copied_at": {"$exists": False},
            "$or": [
                {"timestamp": {"$lt": cutoff}},
                {"timestamp": {"$type": "string", "$lt": cutoff.isoformat()}},
            ],
        }
        if self._skip:
            query["_id"] = {"$nin": list(self._skip)}
        documents = await (
            mongodb.db[self.collection]
            .find(query, max_time_ms=_MAX_TIME_MS)
            .sort("timestamp", 1)
            .limit(RECOPY_BATCH)
            .to_list(length=RECOPY_BATCH)
        )
        self._last_read = len(documents)
        convert = self._converter()
        items: list[tuple[Any, Any]] = []
        for document in documents:
            try:
                items.append((document["_id"], convert(_parse_timestamp(document))))
            except Exception as exc:
                self._reject(document["_id"], "invalid_document", exc)
        return await self._copy(items) if items else 0

    async def start(self) -> None:
        self.running = True
        try:
            await mongo_index(self.db_manager, self.collection)
        except Exception as exc:  # never stop the job for a missing helper index
            logger.error("index %s on %s: %s", RECOPY_INDEX_NAME, self.collection, exc)
        while self.running:
            if self._is_leader():
                try:
                    await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    metrics.MYSQL_PERSIST_FAILURES.labels(
                        collection=self.collection
                    ).inc()
                    logger.error(
                        "%s recopy failed: %s: %s",
                        self.collection,
                        type(exc).__name__,
                        exc,
                    )
            await asyncio.sleep(
                RECOPY_BACKLOG_PAUSE_SECONDS
                if self._last_read >= RECOPY_BATCH
                else RECOPY_INTERVAL_SECONDS
            )

    async def stop(self) -> None:
        self.running = False


async def mongo_index(db_manager: Any, collection: str) -> None:
    await db_manager.mongodb_adapter.db[collection].create_index(
        RECOPY_INDEX_KEYS, name=RECOPY_INDEX_NAME, background=True
    )
