"""Leader-only MySQL re-copy of Mongo ``trades_*`` and the unstamped-past-TTL metric (petrosa-data-manager#893).

The Mongo TTL of ``trades_*`` and ``execution_events`` only covers documents that carry ``mysql_copied_at``,
and nothing stamped ``trades_*`` documents, so they never expired. This job copies every ``trades_*``
document without the stamp (older than a grace period, oldest ``timestamp`` first; trades carry no
``received_at``) to MySQL insert-only on ``(symbol, trade_id)`` and stamps it only after MySQL reports no failed rows.
An unstamped document is never deleted: a MySQL outage keeps rows in Mongo, it cannot lose them.

It also reports, per collection, how many documents are past their TTL window yet unstamped, for
``trades_*`` and ``execution_events`` (the latter is copied by ``ExecutionEventsRecopy``).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import constants
from data_manager.api.middleware import metrics
from data_manager.consumer.execution_events_consumer import MySqlRejectedRows
from data_manager.maintenance.copy_historic_trading_history import (
    NATURAL_KEYS,
    _model,
)
from data_manager.maintenance.mysql_archive_recopy import (
    RECOPY_BACKLOG_PAUSE_SECONDS,
    RECOPY_BATCH,
    RECOPY_INTERVAL_SECONDS,
    MysqlArchiveRecopy,
    mongo_index,
)

logger = logging.getLogger(__name__)

_MAX_TIME_MS = 10_000
UNSTAMPED = {"mysql_copied_at": {"$exists": False}}


def is_trades_collection(name: str) -> bool:
    return name.startswith("trades_")


class TradesCollectionRecopy(MysqlArchiveRecopy):
    """The archive re-copy for one ``trades_<symbol>`` collection (all write to the MySQL ``trades`` table)."""

    def __init__(
        self, db_manager: Any, collection: str, leader_election: Any = None
    ) -> None:
        if not is_trades_collection(collection):
            raise ValueError(f"no trades re-copy for {collection}")
        self.db_manager = db_manager
        self.collection = collection
        self.leader_election = leader_election
        self.running = False
        self._skip: set[Any] = set()
        self._last_read = 0
        self._models: dict[Any, Any] = {}

    async def _copy(self, items: list[tuple[Any, Any]]) -> int:
        self._models = {doc_id: model for doc_id, model in items}
        return await super()._copy(items)

    async def _stamp(self, ids: list[Any]) -> None:
        """Stamp only rows whose ``(symbol, trade_id)`` MySQL stores; ``trades`` is unique on ``(symbol, trade_id)``;
        until migration 021 runs, another symbol's row can make this one a "duplicate" that was never inserted."""
        models = [self._models[doc_id] for doc_id in ids]
        stored = await asyncio.to_thread(
            self.db_manager.mysql_adapter.existing_trade_keys,
            [m.trade_id for m in models],
        )
        confirmed = []
        for doc_id, model in zip(ids, models, strict=True):
            if (model.symbol, model.trade_id) in stored:
                confirmed.append(doc_id)
            else:
                self._reject(
                    doc_id,
                    "trade_id_conflict",
                    RuntimeError(
                        f"MySQL trades holds trade_id {model.trade_id} for another symbol, not {model.symbol}"
                    ),
                )
        if confirmed:
            await super()._stamp(confirmed)

    def _converter(self) -> Any:
        return lambda document: _model("trades", dict(document))

    def _write(self, models: list[Any]) -> None:
        result = self.db_manager.mysql_adapter.write_batch(
            models,
            "trades",
            len(models),
            insert_only=True,
            natural_key=NATURAL_KEYS["trades"],
        )
        if getattr(result, "failed", 0):
            raise MySqlRejectedRows(f"MySQL write failed for {result.failed} rows")


class TradesRecopy:
    """Runs one ``TradesCollectionRecopy`` per ``trades_*`` collection while this pod leads."""

    def __init__(self, db_manager: Any, leader_election: Any = None) -> None:
        self.db_manager = db_manager
        self.leader_election = leader_election
        self.running = False
        self._jobs: dict[str, TradesCollectionRecopy] = {}
        self._indexed: set[str] = set()

    def _is_leader(self) -> bool:
        if not self.leader_election:
            return True
        return bool(getattr(self.leader_election, "is_leader", False))

    async def _names(self) -> list[str]:
        names = await self.db_manager.mongodb_adapter.db.list_collection_names()
        return sorted(name for name in names if is_trades_collection(name))

    async def _report_unstamped(self, names: list[str], now: datetime) -> None:
        """Set the unstamped-past-TTL gauge; a failed count leaves the previous value."""
        db = self.db_manager.mongodb_adapter.db
        targets = [(name, constants.TRADES_TTL_SECONDS) for name in names]
        targets.append(("execution_events", constants.EXECUTION_EVENTS_TTL_SECONDS))
        for name, ttl_seconds in targets:
            try:
                count = await db[name].count_documents(
                    {
                        **UNSTAMPED,
                        "timestamp": {"$lt": now - timedelta(seconds=ttl_seconds)},
                    },
                    maxTimeMS=_MAX_TIME_MS,
                )
            except Exception as exc:
                logger.error("unstamped count on %s failed: %s", name, exc)
                continue
            metrics.MYSQL_UNSTAMPED_PAST_TTL_DOCS.labels(collection=name).set(count)

    async def run_once(self, now: datetime | None = None) -> int:
        mongodb = self.db_manager.mongodb_adapter
        if (
            self.db_manager.mysql_adapter is None
            or getattr(mongodb, "db", None) is None
        ):
            return 0
        now = now or datetime.now(UTC)
        names = await self._names()
        copied = 0
        for name in names:
            job = self._jobs.get(name)
            if job is None:
                job = self._jobs[name] = TradesCollectionRecopy(
                    self.db_manager, name, self.leader_election
                )
            if name not in self._indexed:
                try:
                    await mongo_index(self.db_manager, name)
                    self._indexed.add(name)
                except (
                    Exception
                ) as exc:  # never stop the job for a missing helper index
                    logger.error("recopy index on %s: %s", name, exc)
            copied += await job.run_once(now)
        await self._report_unstamped(names, now)
        return copied

    def _backlog(self) -> bool:
        return any(job._last_read >= RECOPY_BATCH for job in self._jobs.values())

    async def start(self) -> None:
        self.running = True
        while self.running:
            if self._is_leader():
                try:
                    await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    metrics.MYSQL_PERSIST_FAILURES.labels(collection="trades").inc()
                    logger.error(
                        "trades recopy failed: %s: %s", type(exc).__name__, exc
                    )
            await asyncio.sleep(
                RECOPY_BACKLOG_PAUSE_SECONDS
                if self._backlog()
                else RECOPY_INTERVAL_SECONDS
            )

    async def stop(self) -> None:
        self.running = False
