"""Leader-only cache for the CIO reports used on the decision path."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from prometheus_client import Gauge, Histogram
from pymongo.errors import DuplicateKeyError

import constants

logger = logging.getLogger(__name__)
REPORT_CACHE = "report_cache"
# A complete rounds report up to this old is not replaced by an incomplete one. The CIO drops a report at 6 h
# (cio/core/report_freshness.py, DEFAULT_MAX_AGE_SECONDS) and keeps each fetched one for 1 h before it asks again
# (cio/core/context_builder.py, _commit_report): 4 h + 15 min refresh + 1 h cache = 5 h 15 min, below 6 h.
_COMPLETE_ROUNDS_MAX_AGE_SECONDS = 4 * 3600.0
report_age_seconds = Gauge(
    "data_manager_report_age_seconds",
    "Age of the latest precomputed report",
    ["report"],
)
report_stage_seconds = Histogram(
    "data_manager_report_stage_seconds",
    "Report refresh stage duration",
    ["report", "stage", "source"],
)


def record_report_stage(
    report: str,
    stage: str,
    duration: float,
    *,
    source: str = "on_demand",
    scope: str = "global",
) -> None:
    """Record one report pipeline stage."""
    if scope != "global":
        stage = f"{stage}:{scope}"
    report_stage_seconds.labels(report=report, stage=stage, source=source).observe(
        max(0.0, duration)
    )


def _rounds_incomplete(body: dict[str, Any]) -> bool:
    """A read behind the report failed: ``missing`` is a failed historic overlay read, which leaves no status."""
    return body.get("status") == "partial" or body.get("orphan_overlay") == "missing"


def cache_key(report: str, **params: Any) -> str:
    suffix = ":".join(f"{key}={params[key]}" for key in sorted(params))
    return report if not suffix else f"{report}:{suffix}"


class ReportPrecomputer:
    """Refreshes reports in MongoDB and serves their last good values."""

    def __init__(self, db_manager: Any, leader_election: Any = None) -> None:
        self.db_manager = db_manager
        self.leader_election = leader_election
        self.task: asyncio.Task[None] | None = None
        self.running = False
        self._cold_locks: dict[str, asyncio.Lock] = {}

    @property
    def collection(self) -> Any:
        return self.db_manager.mongodb_adapter.db[REPORT_CACHE]

    async def start(self) -> None:
        if not constants.ENABLE_REPORT_PRECOMPUTE or self.task:
            return
        await self.collection.create_index(
            "computed_at", expireAfterSeconds=constants.REPORT_CACHE_TTL_SECONDS
        )
        self.running = True
        self.task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self.running = False
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def get(self, report: str, **params: Any) -> dict[str, Any] | None:
        row = await self.collection.find_one({"_id": cache_key(report, **params)})
        if not row:
            return None
        body = dict(row.get("body", {}))
        computed_at = row.get("computed_at")
        if isinstance(computed_at, datetime):
            if computed_at.tzinfo is None:
                computed_at = computed_at.replace(tzinfo=UTC)
            else:
                computed_at = computed_at.astimezone(UTC)
            age = max(0.0, (datetime.now(UTC) - computed_at).total_seconds())
            report_age_seconds.labels(report=report).set(age)
            metadata = body.setdefault("metadata", {})
            metadata["calculated_at"] = computed_at.isoformat()
            metadata["computed_at"] = computed_at.isoformat()
            metadata["age_seconds"] = age
            metadata["stale"] = age > self._interval(report) * 3
        else:
            # An unknown age must not read as fresh: the body still says age 0 / not stale from when it was put.
            metadata = body.setdefault("metadata", {})
            metadata["age_seconds"] = None
            metadata["stale"] = True
        return body

    async def get_or_compute(
        self, report: str, callback: Any, **params: Any
    ) -> dict[str, Any] | None:
        """Serve a cache row or compute one cold row behind a local single-flight lock."""
        cached = await self.get(report, **params)
        if cached is not None:
            return cached

        key = cache_key(report, **params)
        lock = self._cold_locks.setdefault(key, asyncio.Lock())
        if lock.locked():
            return None
        async with lock:
            cached = await self.get(report, **params)
            if cached is not None:
                return cached
            body = await callback()
            await self._put(report, body, **params)
            return await self.get(report, **params)

    async def _put(
        self,
        report: str,
        body: dict[str, Any],
        *,
        source: str = "on_demand",
        **params: Any,
    ) -> None:
        from data_manager.db.mongodb_adapter import MongoDBAdapter

        computed_at = datetime.now(UTC)
        body = dict(body)
        metadata = body.setdefault("metadata", {})
        metadata.update(
            calculated_at=computed_at.isoformat(),
            computed_at=computed_at.isoformat(),
            age_seconds=0.0,
            stale=False,
        )
        if report == "risk_inputs":
            body["as_of"] = computed_at.isoformat()
        serialize_started = monotonic()
        prepared_body = MongoDBAdapter._prepare_for_bson(body)
        record_report_stage(
            report, "serialize", monotonic() - serialize_started, source=source
        )
        key = cache_key(report, **params)
        query: dict[str, Any] = {"_id": key}
        if report == "rounds" and _rounds_incomplete(body):
            # One atomic write, for every caller and pod: a recent complete row does not match, so the upsert tries
            # to insert a second row with its _id and the server refuses it.
            oldest_kept = computed_at - timedelta(
                seconds=_COMPLETE_ROUNDS_MAX_AGE_SECONDS
            )
            query["$or"] = [
                {"body.status": "partial"},
                {"body.orphan_overlay": "missing"},
                {"computed_at": {"$lt": oldest_kept}},
            ]
        try:
            await self.collection.replace_one(
                query,
                {"_id": key, "body": prepared_body, "computed_at": computed_at},
                upsert=True,
            )
        except DuplicateKeyError:
            logger.warning(
                "incomplete report not stored, keeping the stored one: report=%s",
                report,
            )
            await self.get(report, **params)  # sets the age gauge to its true age
            return
        report_age_seconds.labels(report=report).set(0)

    def _interval(self, report: str) -> int:
        return {
            "risk_inputs": constants.REPORT_RISK_INTERVAL_SECONDS,
            "calibration": constants.REPORT_CALIBRATION_INTERVAL_SECONDS,
        }.get(report, constants.REPORT_SLIPPAGE_INTERVAL_SECONDS)

    async def _refresh(self, report: str, callback: Any, **params: Any) -> None:
        try:
            body = await callback()
            source = params.pop("source", "refresh")
            if not params and report != "calibration":
                params = {"window_days": 30}
            await self._put(report, body, source=source, **params)
        except Exception:
            logger.exception("report refresh failed: report=%s", report)

    async def _run(self) -> None:
        from data_manager.api.routes.analysis import (
            compute_calibration_confidence,
            compute_closed_rounds,
            compute_slippage_by_regime,
        )
        from data_manager.api.routes.risk import compute_risk_inputs

        next_slippage = 0.0
        next_risk = 0.0
        next_calibration = 0.0
        calibration_task: asyncio.Task[None] | None = None
        try:
            while self.running:
                if (
                    self.leader_election is not None
                    and not self.leader_election.is_leader
                ):
                    await asyncio.sleep(1)
                    continue
                now = monotonic()
                if now >= next_slippage:
                    await self._refresh(
                        "slippage_by_regime",
                        lambda: compute_slippage_by_regime(
                            self.db_manager, 30, source="refresh"
                        ),
                    )
                    await self._refresh(
                        "rounds",
                        lambda: compute_closed_rounds(
                            self.db_manager, None, 30, source="refresh"
                        ),
                    )
                    next_slippage = now + constants.REPORT_SLIPPAGE_INTERVAL_SECONDS
                if now >= next_risk:
                    await self._refresh(
                        "risk_inputs",
                        lambda: compute_risk_inputs(
                            self.db_manager, window_days=30, source="refresh"
                        ),
                    )
                    next_risk = now + constants.REPORT_RISK_INTERVAL_SECONDS
                if now >= next_calibration:
                    if calibration_task is None or calibration_task.done():
                        calibration_task = asyncio.create_task(
                            self._refresh(
                                "calibration",
                                lambda: compute_calibration_confidence(
                                    self.db_manager,
                                    source="refresh",
                                    strict_history=True,
                                ),
                            )
                        )
                    next_calibration = (
                        now + constants.REPORT_CALIBRATION_INTERVAL_SECONDS
                    )
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            return
        finally:
            if calibration_task is not None and not calibration_task.done():
                calibration_task.cancel()
                await asyncio.gather(calibration_task, return_exceptions=True)
