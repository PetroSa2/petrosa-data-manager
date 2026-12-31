"""
Analytics endpoints for computed metrics.
"""

import asyncio
import contextvars
import json
import logging
import math
import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from time import monotonic, perf_counter
from typing import Any

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017

from fastapi import APIRouter, HTTPException, Query
from prometheus_client import Counter, Gauge, Histogram
from pydantic import BaseModel
from pymongo.errors import NetworkTimeout, PyMongoError

import constants
import data_manager.api.app as api_module
from data_manager.services import performance_snapshots, strategy_stats_source
from data_manager.services.fill_dedupe import drop_order_level_fills
from data_manager.services.report_precompute import record_report_stage
from data_manager.services.strategy_stats_snapshot_store import (
    StrategyStatsSnapshotStore,
)

logger = logging.getLogger(__name__)

# One worker by default: CPU-bound jobs hold the GIL, so more threads starve the event loop (#1006).


def _analytics_workers() -> int:
    raw = os.getenv("ANALYTICS_EXECUTOR_WORKERS", "1")
    try:
        return max(1, int(raw))
    except ValueError:
        logger.warning("ANALYTICS_EXECUTOR_WORKERS=%r is not an integer, using 1", raw)
        return 1


_ANALYTICS_EXECUTOR_WORKERS = _analytics_workers()
_ANALYTICS_EXECUTOR = ThreadPoolExecutor(
    max_workers=_ANALYTICS_EXECUTOR_WORKERS, thread_name_prefix="data-manager-analytics"
)


async def _run_heavy(func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _ANALYTICS_EXECUTOR, partial(func, *args, **kwargs)
    )


def _chronological_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy and reverse database results outside the event-loop thread."""
    return list(reversed(rows))


def _analytics_database(mongodb: Any) -> Any:
    analytics_db = mongodb.__dict__.get("analytics_db")
    return analytics_db if analytics_db is not None else mongodb.db


_SLIPPAGE_MAX_FILLS = 50_000
#: Pause before the one retry of a slippage read that hit the 5 s socket timeout.
_SLIPPAGE_RETRY_DELAY_SECONDS = 0.5


async def _read_retry_timeout(read: Any) -> Any:
    """Run an idempotent read; retry once after a socket timeout (a cold pool or a slow node right after a deploy)."""
    from pymongo.errors import NetworkTimeout

    try:
        return await read()
    except NetworkTimeout as exc:
        logger.warning("slippage-by-regime: read timed out, retrying once: %s", exc)
        await asyncio.sleep(_SLIPPAGE_RETRY_DELAY_SECONDS)
        return await read()


#: Documents per getMore on the slippage reads: one 16 MB default batch can outlast the 5 s socket timeout.
_SLIPPAGE_BATCH_SIZE = 400
_REGIME_MAX_DOCS = 20_000
_ROUND_MAX_FILLS = 50_000
ROUND_BOOK_PROJECTION: dict[str, int] = {
    "event_type": 1,
    "strategy_id": 1,
    "symbol": 1,
    "timestamp": 1,
    "fill_time": 1,
    "decision_id": 1,
    "fill_qty": 1,
    "fill_quantity": 1,
    "qty": 1,
    "fill_price": 1,
    "price": 1,
    "closed_quantity": 1,
    "exit_price": 1,
    "side": 1,
    "position_side": 1,
    "ps": 1,
    "order_id": 1,
    "position_id": 1,
    "reason": 1,
    "close_reason": 1,
    "position_status": 1,
    "reduce_only": 1,
    "fee": 1,
    "fees": 1,
    "fee_asset": 1,
    "fee_status": 1,
    "pnl": 1,
    "realized_pnl": 1,
    "synthetic": 1,
    "payload": 1,
}
_PERFORMANCE_HISTORY_CACHE_TTL_SECONDS = float(
    os.getenv("DATA_MANAGER_PERFORMANCE_HISTORY_CACHE_TTL_SECONDS", "5")
)
# The exchange history snapshots change rarely; one read fills the cache for a minute (#1074).
_EXCHANGE_HISTORY_CACHE_TTL_SECONDS = float(
    os.getenv("DATA_MANAGER_EXCHANGE_HISTORY_CACHE_TTL_SECONDS", "60")
)
# A stale copy serves only this long after it was read. Past it the dependency timeout is raised, so a read that keeps
# failing cannot feed hours-old history into the orphan marking.
_EXCHANGE_HISTORY_STALE_MAX_SECONDS = 600.0
_EXCHANGE_HISTORY_STALE_WARNED_AT = (
    0.0  # the cache time of the copy already warned about
)
_PERFORMANCE_EXECUTION_EVENTS_TIMEOUT_SECONDS = 1.0
_PERFORMANCE_OVERLAY_TIMEOUT_SECONDS = float(
    os.getenv("DATA_MANAGER_PERFORMANCE_OVERLAY_TIMEOUT_SECONDS", "0.01")
)
# shortcut: the live closed ids read has no measured p95 yet: the stage histogram had no series in production on
# 2026-12-05 (scripts/prom-query.sh, report="rounds"). The read is the one that times out: its failure logs a bare
# TimeoutError (asyncio.wait_for on this budget), where the MySQL and Mongo reads raise errors with a message. 3.0 s is
# the FALLBACK budget of the request wait (2h pod logs 2026-12-06: the live read unfinished at 1.09 to 2.67 s, the MySQL read up to 2.31 s); the read itself now runs on and is timed as the stage
# live_closed_entry_order_ids_read, so set DATA_MANAGER_LIVE_CLOSED_IDS_P95_SECONDS from that p95 once it has data.
_LIVE_CLOSED_IDS_P95_SECONDS = float(
    os.getenv("DATA_MANAGER_LIVE_CLOSED_IDS_P95_SECONDS", "3.0")
)
_LIVE_CLOSED_IDS_TIMEOUT_SECONDS = float(
    os.getenv(
        "DATA_MANAGER_LIVE_CLOSED_IDS_TIMEOUT_SECONDS",
        str(_LIVE_CLOSED_IDS_P95_SECONDS),
    )
)
# The background refresh waits longer (#1157): no caller waits on it, and a slow link can push the read past the
# request budget. The read runs on after a timeout either way, so this holds no connection
# longer; it can only delay the next report of the refresh loop (300 s and 900 s intervals) by these seconds.
_LIVE_CLOSED_IDS_REFRESH_TIMEOUT_SECONDS = max(10.0, _LIVE_CLOSED_IDS_TIMEOUT_SECONDS)
# The last live closed-entry ids read in full (#955). A refresh that times out is finished in the background and a
# failed one falls back to this copy while it is younger than the max age (a lot closed since then looks orphaned for
# at most that long, and the response says so: overlay_source and overlay_age_seconds), so one slow Atlas read no longer drops the
# overlay (status partial). shortcut: process-local, so each pod warms its own copy; upgrade to a shared cache if
# pods multiply.
# The age bound is the rounds refresh interval plus 300 s (#1159): a pass reads again only after the interval plus the
# time of its other reports, so a shorter bound expires the copy before one missed read can be covered. The cost: a lot
# closed since the copy was read looks orphaned for up to that long.
_LIVE_CLOSED_IDS_MAX_AGE_SECONDS = constants.REPORT_SLIPPAGE_INTERVAL_SECONDS + 300.0
_live_closed_last_good: tuple[float, set[str]] | None = None
# A copy younger than this is served without a new read (#999): the 3201-id read ran on every request and lost its 3 s
# budget to event-loop lag about 3 times an hour per pod. Older copies are refreshed on the request as before.
_LIVE_CLOSED_IDS_CACHE_TTL_SECONDS = float(
    os.getenv("DATA_MANAGER_LIVE_CLOSED_IDS_CACHE_TTL_SECONDS", "30")
)
# One read at a time per pod: requests that arrive while it runs wait on it instead of starting another.
_live_closed_in_flight: "asyncio.Task[set[str]] | None" = None


def _remember_live_closed(task: "asyncio.Task[set[str]]", started: float) -> None:
    global _live_closed_last_good
    if task.cancelled() or task.exception() is not None:
        return
    now = monotonic()
    # The read's own duration, finished or not within the request budget: the p95 to size that budget from.
    record_report_stage("rounds", "live_closed_entry_order_ids_read", now - started)
    # The histogram has no Prometheus series in production, so the duration is also logged: the p95 source (#968).
    logger.info(
        "rounds: live closed ids read finished in %.2fs (request budget %.2fs)",
        now - started,
        _LIVE_CLOSED_IDS_TIMEOUT_SECONDS,
    )
    _live_closed_last_good = (now, task.result())


def _execution_events_timeout() -> float:
    """The execution-events read deadline: short on a request, the full budget in the background refresh."""
    if performance_snapshots.snapshot_refresh_active.get():
        return float(constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS)
    return _PERFORMANCE_EXECUTION_EVENTS_TIMEOUT_SECONDS


def _execution_events_mysql_timeout() -> float:
    """The MySQL fills read deadline. The refresh gets the seed budget: the read (JSON payload per fill) takes
    longer than one dependency timeout (dm#1100: about 7 s live against 5 s), so a 5 s cap failed every pass."""
    if performance_snapshots.snapshot_refresh_active.get():
        return performance_snapshots.compute_cap_seconds()
    return min(
        constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS, _execution_events_timeout()
    )


ROUND_BOOK_ORPHANED_LOTS = Gauge(
    "data_manager_round_book_orphaned_lots", "Orphaned round-book lots", ["strategy_id"]
)
ROUND_BOOK_SNAPSHOT_AGE = Gauge(
    "data_manager_round_book_exchange_snapshot_age_seconds",
    "Age of the exchange snapshot used by the round-book overlay",
)
ROUND_BOOK_ORPHAN_OVERLAY_UNMATCHED_QUANTITY = Gauge(
    "data_manager_round_book_orphan_overlay_unmatched_quantity",
    "Cached orphan quantity without a matching live lot",
    ["strategy_id"],
)
ROUND_BOOK_REPLAY_DURATION = Histogram(
    "data_manager_round_book_replay_duration_seconds",
    "Duration of the leg-aware round-book replay",
)
STRATEGY_PERFORMANCE_DURATION = Histogram(
    "data_manager_strategy_performance_duration_seconds",
    "Strategy performance response duration",
)

EXCHANGE_HISTORY_READS = Counter(
    "data_manager_exchange_history_reads_total",
    "Completed shared exchange history reads by outcome",
    ["outcome"],
)
EXCHANGE_HISTORY_READ_SECONDS = Histogram(
    "data_manager_exchange_history_read_seconds",
    "Elapsed time of the shared exchange history read",
)


def _record_shared_read(
    finished: asyncio.Task[Any], source_id: int, started: float
) -> None:
    """Log and count one finished shared read. Never raises (it runs in a done-callback)."""
    try:
        elapsed = monotonic() - started
        snapshots = 0
        error_type = "none"
        if finished.cancelled():
            outcome = "cancelled"
        else:
            failure = finished.exception()  # also marks it retrieved
            if failure is None:
                outcome = "ok"
                snapshots = len(finished.result()[1].get("snapshots", []))
            else:
                outcome = "error"
                error_type = type(failure).__name__
        EXCHANGE_HISTORY_READS.labels(outcome=outcome).inc()
        EXCHANGE_HISTORY_READ_SECONDS.observe(elapsed)
        log = logger.warning if outcome == "error" else logger.info
        log(
            "exchange_history shared read done outcome=%s elapsed_ms=%d "
            "source=%s snapshots=%d error_type=%s",
            outcome,
            int(elapsed * 1000),
            source_id,
            snapshots,
            error_type,
        )
    except Exception:  # noqa: BLE001 - instrumentation must not break the loop
        pass


_REPLAY_BUDGET_ENV = "DATA_MANAGER_CIO_CONTEXT_FETCH_TIMEOUT_S"
_REPLAY_BUDGET_FRACTION = 0.8
_REPLAY_BUDGET_FALLBACK_SECONDS = 10.0

_SYNTHETIC_EXITS_CACHE: (
    tuple[tuple[int | None, str | None, int], list[dict[str, Any]], int | None] | None
) = None
_SYNTHETIC_EXITS_IN_FLIGHT: dict[
    tuple[int | None, str | None, int], asyncio.Task[list[dict[str, Any]]]
] = {}
# When the synthetic-exits cache was stored, and the build counter that keeps an older build from
# overwriting a newer result. A timed-out waiter may serve the cache for up to the max age (same cut_over).
_SYNTHETIC_EXITS_CACHE_AT = 0.0
_SYNTHETIC_EXITS_CACHE_SEQ = 0
_SYNTHETIC_EXITS_BUILD_SEQ = 0
_SYNTHETIC_EXITS_STALE_MAX_SECONDS = 600.0  # counted from when the build finished
# A build still in flight after this long is marked expired and logged once. Its executor thread cannot be
# stopped, so it stays in flight and no new build starts until it is done: two heavy builds never run at once.
_SYNTHETIC_EXITS_BUILD_MAX_SECONDS = 120.0
_SYNTHETIC_EXITS_STARTED: dict[Any, float] = {}
_SYNTHETIC_EXITS_EXPIRED: set[Any] = set()
# The (snapshot, fill id) the served synthetic exits were BUILT at, so the leg replay key follows the rows the
# request really used (stale or fresh) as well as the current fill id.
_SYNTHETIC_SERVED_VERSION: contextvars.ContextVar[
    tuple[int | None, str | None] | None
] = contextvars.ContextVar("synthetic_served_version", default=None)
_EXECUTION_EVENTS_CACHE: (
    tuple[int, str | None, str | None, list[dict[str, Any]]] | None
) = None
_EXECUTION_EVENTS_CACHE_AT = 0.0
_EXECUTION_EVENTS_IN_FLIGHT: dict[
    tuple[int, str | None], asyncio.Task[tuple[list[dict[str, Any]], str | None]]
] = {}
# The 50k-row MySQL read thread of _load_execution_events_once, one per (source, strategy). A timed-out wait cannot stop the
# thread, so without this map each timeout started another 50k-row read while the first still held the GIL (#1006).
_EXECUTION_EVENTS_MYSQL_READS: dict[tuple[int, str | None], asyncio.Future[Any]] = {}


def _mysql_read_once(
    key: tuple[int, str | None], make_read: Any
) -> "asyncio.Future[Any]":
    """The running MySQL read for ``key``, started with ``make_read()`` only when none is running."""
    read = _EXECUTION_EVENTS_MYSQL_READS.get(key)
    if read is None:
        read = asyncio.ensure_future(make_read())
        _EXECUTION_EVENTS_MYSQL_READS[key] = read

        def _done(finished: "asyncio.Future[Any]") -> None:
            if _EXECUTION_EVENTS_MYSQL_READS.get(key) is finished:
                del _EXECUTION_EVENTS_MYSQL_READS[key]
            if not finished.cancelled():
                finished.exception()  # mark retrieved: a read nobody waits for any more must not log

        read.add_done_callback(_done)
    return read


_EXCHANGE_HISTORY_CACHE: (
    tuple[int, tuple[int | None, int | None, int], dict[str, Any]] | None
) = None
_EXCHANGE_HISTORY_CACHE_AT = 0.0
_EXCHANGE_HISTORY_IN_FLIGHT: dict[
    int, asyncio.Task[tuple[tuple[int | None, int | None, int], dict[str, Any]]]
] = {}
_LEG_REPLAY_CACHE: dict[
    tuple[
        str,
        tuple[tuple[int | None, str | None] | None, str | None, int] | None,
        str,
    ],
    dict[str, Any],
] = {}
_BASE_PERFORMANCE_CACHE: tuple[int, str | None, str, dict[str, Any]] | None = None
_BASE_PERFORMANCE_IN_FLIGHT: dict[
    tuple[int, str | None, str], asyncio.Task[dict[str, Any]]
] = {}
_LAST_GOOD_PERFORMANCE: dict[str, tuple[int, dict[str, Any]]] = {}

_EXECUTION_EVENT_PROJECTION = {
    "timestamp": 1,
    "decision_id": 1,
    "order_id": 1,
    "strategy_id": 1,
    "event_type": 1,
    "symbol": 1,
    "side": 1,
    "position_side": 1,
    "position_id": 1,
    "qty": 1,
    "fill_qty": 1,
    "fill_quantity": 1,
    "closed_quantity": 1,
    "price": 1,
    "fill_price": 1,
    "exit_price": 1,
    "fill_time": 1,
    "reason": 1,
    "close_reason": 1,
    "position_status": 1,
    "reduce_only": 1,
    "payload": 1,
}


class _AnalyticsDependencyTimeout(TimeoutError):
    """A bounded optional analytics dependency did not complete in time."""

    stage = "exchange_history"


async def _run_bounded_heavy(
    func, *args, timeout_seconds: float | None = None, **kwargs
):
    try:
        return await asyncio.wait_for(
            _run_heavy(func, *args, **kwargs),
            timeout=(
                constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS
                if timeout_seconds is None
                else timeout_seconds
            ),
        )
    except TimeoutError as exc:
        raise _AnalyticsDependencyTimeout from exc


def _evict_when_failed(
    cache: dict[Any, Any], key: Any, task: asyncio.Task[Any]
) -> None:
    """Drop ``task`` from an in-flight cache as soon as it ends cancelled or with an error.

    A shared task left under its version key after a cancel or failure is awaited by every later caller
    of that version (#738: it killed the snapshot refresh loop).
    """

    def _done(finished: asyncio.Task[Any]) -> None:
        failed = finished.cancelled() or finished.exception() is not None
        if failed and cache.get(key) is finished:
            cache.pop(key, None)

    task.add_done_callback(_done)


def _start_synthetic_exits_build(
    version: tuple[int | None, str | None, int],
    cut_over_ms: int | None,
    all_fills: list[dict[str, Any]],
    history: dict[str, Any],
) -> asyncio.Task[list[dict[str, Any]]]:
    """Start the one synthetic-exits build. Its done-callback always clears the in-flight entry and,
    on success, stores the result for later callers, so a waiter that gave up still fills the cache."""
    global _SYNTHETIC_EXITS_BUILD_SEQ
    from data_manager.services.round_book import build_synthetic_exits

    _SYNTHETIC_EXITS_BUILD_SEQ += 1
    seq = _SYNTHETIC_EXITS_BUILD_SEQ
    task = asyncio.create_task(_run_heavy(build_synthetic_exits, all_fills, history))
    _SYNTHETIC_EXITS_IN_FLIGHT[version] = task
    _SYNTHETIC_EXITS_STARTED[version] = monotonic()

    def _done(finished: asyncio.Task[list[dict[str, Any]]]) -> None:
        global _SYNTHETIC_EXITS_CACHE, _SYNTHETIC_EXITS_CACHE_AT
        global _SYNTHETIC_EXITS_CACHE_SEQ
        if _SYNTHETIC_EXITS_IN_FLIGHT.get(version) is finished:
            _SYNTHETIC_EXITS_IN_FLIGHT.pop(version, None)
            _SYNTHETIC_EXITS_STARTED.pop(version, None)
            _SYNTHETIC_EXITS_EXPIRED.discard(version)
        if finished.cancelled() or finished.exception() is not None:
            return
        if seq > _SYNTHETIC_EXITS_CACHE_SEQ:
            _SYNTHETIC_EXITS_CACHE = (version, finished.result(), cut_over_ms)
            _SYNTHETIC_EXITS_CACHE_AT = monotonic()
            _SYNTHETIC_EXITS_CACHE_SEQ = seq

    task.add_done_callback(_done)
    return task


def _filter_strategy_rows(
    rows: list[dict[str, Any]], strategy_id: str, *, stringify: bool = False
) -> list[dict[str, Any]]:
    if stringify:
        return [row for row in rows if str(row.get("strategy_id")) == strategy_id]
    return [row for row in rows if row.get("strategy_id") == strategy_id]


def _replay_budget_seconds() -> tuple[float, str]:
    """Return the CIO-matching request budget and how it was resolved."""
    configured = os.getenv(_REPLAY_BUDGET_ENV)
    if configured is None:
        return _REPLAY_BUDGET_FALLBACK_SECONDS, "default_fallback"
    try:
        value = float(configured)
    except ValueError:
        logger.warning(
            "performance: invalid %s=%r; using %.1fs budget_source=invalid_fallback",
            _REPLAY_BUDGET_ENV,
            configured,
            _REPLAY_BUDGET_FALLBACK_SECONDS,
        )
        return _REPLAY_BUDGET_FALLBACK_SECONDS, "invalid_fallback"
    if value <= 0:
        logger.warning(
            "performance: %s must be positive; using %.1fs budget_source=invalid_fallback",
            _REPLAY_BUDGET_ENV,
            _REPLAY_BUDGET_FALLBACK_SECONDS,
        )
        return _REPLAY_BUDGET_FALLBACK_SECONDS, "invalid_fallback"
    return value, "configured"


#: Fields ``slippage_report.build_report`` reads from an ``execution_events`` fill: the event type, symbol and
#: times, and the telemetry (``role``, ``reduce_only``, ``slippage_bp``, ``intended_price``, ``regime_at_fill``)
#: that may sit on the event or inside its ``payload``. The golden test applies this projection to
#: production-shaped documents and requires an identical report.
SLIPPAGE_FILL_PROJECTION: dict[str, int] = {
    "event_type": 1,
    "symbol": 1,
    "timestamp": 1,
    "fill_time": 1,
    "role": 1,
    "reduce_only": 1,
    "slippage_bp": 1,
    "intended_price": 1,
    "regime_at_fill": 1,
    "payload.role": 1,
    "payload.reduce_only": 1,
    "payload.slippage_bp": 1,
    "payload.intended_price": 1,
    "payload.regime_at_fill": 1,
    # fill_dedupe books each fill once (#1034).
    "order_id": 1,
    "reason": 1,
    "fill_qty": 1,
    "fill_quantity": 1,
    "qty": 1,
    "payload.trade_id": 1,
}
#: Fields ``slippage_report.regime_time`` and ``RegimeTimeline`` read from an ``analytics_<pair>_regime`` doc.
REGIME_DOC_PROJECTION: dict[str, int] = {
    "regime": 1,
    "computed_at": 1,
    "metadata.computed_at": 1,
    "timestamp": 1,
}
# The round book (``compute_closed_rounds``) and the risk-inputs fills and candles are read WITHOUT a
# projection on purpose: the round book reads many event and payload fields (fees, position ids, sides,
# reasons) and a projection there would need its own golden test first.

router = APIRouter()
calibration_router = APIRouter()


async def compute_calibration_confidence(
    db_manager: Any,
    since: datetime | None = None,
    strategy_id: str | None = None,
    source: str = "on_demand",
    strict_history: bool = False,
) -> dict[str, Any]:
    """Compute the confidence calibration report without route or cache concerns.

    ``strict_history``: a report that will be cached raises when the MySQL decision history cannot be read,
    instead of returning one with decisions missing (which would replace the last good cached report).
    """
    from data_manager.services.calibration_service import get_calibration_records

    if not db_manager or not getattr(db_manager, "mongodb_adapter", None):
        raise HTTPException(status_code=503, detail="Database not available")
    return await get_calibration_records(
        db_manager.mongodb_adapter,
        since=since,
        strategy_id=strategy_id,
        source=source,
        mysql_adapter=getattr(db_manager, "mysql_adapter", None),
        strict_history=strict_history,
    )


@router.get("/calibration/confidence")
async def get_calibration_confidence(
    since: datetime | None = None,
    strategy_id: str | None = None,
) -> dict[str, Any]:
    """Return closed, CIO-executed outcomes paired with point-in-time confidence."""
    if not api_module.db_manager or not getattr(
        api_module.db_manager, "mongodb_adapter", None
    ):
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        precomputer = getattr(api_module, "report_precomputer", None)
        if precomputer is not None and since is None and strategy_id is None:
            cached = await precomputer.get_or_compute(
                "calibration",
                lambda: compute_calibration_confidence(
                    api_module.db_manager, strict_history=True
                ),
            )
            if cached is not None:
                return cached
            raise HTTPException(
                status_code=503,
                detail="report_warming",
                headers={"Retry-After": "15"},
            )
        return await compute_calibration_confidence(
            api_module.db_manager, since=since, strategy_id=strategy_id
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("confidence calibration failed: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=503, detail="Calibration data unavailable"
        ) from exc


@calibration_router.get("/calibration/latest")
async def get_latest_calibration_report(
    since: datetime | None = Query(None),
    strategy_id: str | None = Query(None),
) -> dict[str, Any]:
    """Return the calibration report used by production callers and its freshness."""
    if not api_module.db_manager or not getattr(
        api_module.db_manager, "mongodb_adapter", None
    ):
        raise HTTPException(status_code=503, detail="Database not available")
    from data_manager.services.calibration_service import get_latest_calibration

    try:
        return await get_latest_calibration(
            api_module.db_manager.mongodb_adapter,
            since=since,
            strategy_id=strategy_id,
            mysql_adapter=getattr(api_module.db_manager, "mysql_adapter", None),
        )
    except Exception as exc:
        logger.error("latest confidence calibration failed: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=503, detail="Calibration data unavailable"
        ) from exc


class MetricResponse(BaseModel):
    """Generic metric response."""

    pair: str
    period: str
    metric: str
    method: str
    window: str
    values: list[dict]
    metadata: dict


@router.get("/volatility")
async def get_volatility(
    pair: str = Query(..., description="Trading pair symbol"),
    period: str = Query(..., description="Data period (e.g., '1h', '1d')"),
    method: str = Query("rolling_stddev", description="Volatility calculation method"),
    window: str = Query("30d", description="Time window for calculation"),
) -> MetricResponse:
    """
    Get volatility metrics for a trading pair.

    Supported methods: rolling_stddev, annualized, parkinson, garman_klass
    """
    if not api_module.db_manager or not api_module.db_manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        # Query from MongoDB analytics collection
        collection = f"analytics_{pair}_volatility"
        results = await api_module.db_manager.mongodb_adapter.query_latest(
            collection, symbol=pair, limit=10
        )

        # Format as time series
        values = [
            {
                "timestamp": (
                    r.get("metadata", {})
                    .get("computed_at", datetime.now(UTC))
                    .isoformat()
                    if isinstance(r.get("metadata", {}).get("computed_at"), datetime)
                    else str(r.get("metadata", {}).get("computed_at", ""))
                ),
                "rolling_stddev": str(r.get("rolling_stddev", "0")),
                "annualized": str(r.get("annualized_volatility", "0")),
                "parkinson": str(r.get("parkinson")) if r.get("parkinson") else None,
                "garman_klass": str(r.get("garman_klass"))
                if r.get("garman_klass")
                else None,
                "vov": (
                    str(r.get("volatility_of_volatility"))
                    if r.get("volatility_of_volatility")
                    else None
                ),
            }
            for r in results
        ]

        return MetricResponse(
            pair=pair,
            period=period,
            metric="volatility",
            method=method,
            window=window,
            values=values,
            metadata={
                "data_completeness": 100.0,
                "last_updated": datetime.now(UTC).isoformat(),
                "collection": collection,
                "records_returned": len(values),
            },
        )

    except Exception as e:
        logger.error(f"Error fetching volatility metrics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


def _unavailable_exposure(status: str) -> dict[str, Any]:
    return {"status": status, "entries": None}


def _normalise_overlay_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("overlay timestamp is not a datetime or ISO string")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


async def _orphaned_lots_from_the_cache(strategy_id: str) -> dict[str, Any]:
    """The orphaned lots of a strategy per the round-book overlay (#577), from the precomputed rounds report.

    The cache only says WHICH lots are orphaned (symbol, leg, order id, time, quantity); the amounts are
    valued from the live replay of the route's own fills (``_leg_aware_pnl``), so cache lag cannot double count
    a lot sold since or miss one opened since. CACHE READ ONLY: it never computes the report (a cold compute
    reads every fill and would run inline on the CIO's decision path): a miss is ``warming``, no precompute is
    ``unavailable``. A cached report older than the exchange snapshot allows, or of unknown age, is
    ``disabled_stale``: the overlay was decided when the report was computed, and
    ``ROUND_ORPHAN_MAX_SNAPSHOT_AGE_SECONDS`` bounds the age of the snapshot plus the age of the cache. In every
    such case (and for a malformed body) nothing is excluded.
    """
    from data_manager.services.round_book import ROUND_ORPHAN_MAX_SNAPSHOT_AGE_SECONDS

    precomputer = getattr(api_module, "report_precomputer", None)
    if precomputer is None:
        return _unavailable_exposure("unavailable")
    try:
        report = await precomputer.get("rounds", window_days=30)
    except Exception as exc:
        logger.warning("performance: rounds cache unreadable: %s", exc)
        return _unavailable_exposure("unavailable")
    if report is None:
        return _unavailable_exposure("warming")
    try:
        status = report.get("orphan_overlay")
        if status != "enabled":
            return _unavailable_exposure(str(status or "unavailable"))
        metadata = report.get("metadata") or {}
        if metadata.get("stale") is not False:  # stale, or unknown
            return _unavailable_exposure("disabled_stale")
        cache_age = float(metadata["age_seconds"])
        snapshot_age = float(report["exchange_snapshot_age_seconds"])
        if cache_age + snapshot_age > ROUND_ORPHAN_MAX_SNAPSHOT_AGE_SECONDS:
            return _unavailable_exposure("disabled_stale")
        strategies = report.get("strategies") or {}
        if strategies.get(strategy_id) is None:
            # the report predates this strategy's first fill: nothing is known about its lots
            return _unavailable_exposure("unavailable")
        entries = [
            (
                str(symbol),
                str(leg),
                _normalise_overlay_timestamp(lot["opened_at"]),
                lot["order_id"],
                float(lot["quantity"]),
                kind,
            )
            for symbol, by_leg in (strategies[strategy_id].get("legs") or {}).items()
            for leg, data in by_leg.items()
            for kind in ("orphaned", "ledger_closed")
            for lot in (
                data["orphaned"]
                if kind == "orphaned"
                else data.get("ledger_closed", [])
            )
        ]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        logger.warning("performance: rounds report not usable: %s", exc)
        return _unavailable_exposure("unavailable")
    return {"status": "enabled", "entries": entries}


async def _load_synthetic_exits(
    strategy_id: str,
    *,
    execution_events: list[dict[str, Any]] | None = None,
    latest_fill_id: str | None = None,
) -> tuple[list[dict[str, Any]], int | None]:
    """Return one strategy's rows from a shared replay of the cut-over-to-latest window.

    The exchange quantity is the aggregate over all strategies, so the exits are computed on every fill and then
    the strategy's own are returned. Fills before the first snapshot seed the replay book. Empty when MySQL is
    unavailable.
    """
    from data_manager.db.repositories.ledger_repository import LedgerRepository
    from data_manager.services.round_book import FILL_EVENT_TYPES, build_synthetic_exits

    mysql = getattr(api_module.db_manager, "mysql_adapter", None)
    if mysql is None:
        return [], None
    mongodb = getattr(api_module.db_manager, "mongodb_adapter", None)
    if mongodb is None:
        return [], None
    repo = LedgerRepository(mysql, mongodb)
    history_started = monotonic()
    mysql_source_id = id(mysql)
    global _EXCHANGE_HISTORY_CACHE, _EXCHANGE_HISTORY_IN_FLIGHT
    global _EXCHANGE_HISTORY_STALE_WARNED_AT
    history_task = _EXCHANGE_HISTORY_IN_FLIGHT.get(mysql_source_id)
    fresh = _EXCHANGE_HISTORY_CACHE
    if (
        fresh is not None
        and fresh[0] == mysql_source_id
        and monotonic() - _EXCHANGE_HISTORY_CACHE_AT
        < _EXCHANGE_HISTORY_CACHE_TTL_SECONDS
    ):
        history_task = None
    else:
        fresh = None
    if history_task is None and fresh is None:

        async def read_history() -> tuple[
            tuple[int | None, int | None, int], dict[str, Any]
        ]:
            global _EXCHANGE_HISTORY_CACHE, _EXCHANGE_HISTORY_CACHE_AT
            cached = _EXCHANGE_HISTORY_CACHE
            if (
                cached is not None
                and cached[0] == mysql_source_id
                and monotonic() - _EXCHANGE_HISTORY_CACHE_AT
                < _EXCHANGE_HISTORY_CACHE_TTL_SECONDS
            ):
                return cached[1], cached[2]
            version_reader = getattr(repo, "round_exchange_history_version", None)
            combined_reader = getattr(repo, "round_exchange_history_with_version", None)
            if combined_reader is not None:
                history_version, history = await _run_bounded_heavy(combined_reader)
            elif version_reader is None:
                history = await _run_bounded_heavy(
                    repo.round_exchange_history,
                )
                history_version = (
                    history.get("cut_over_ms"),
                    max(
                        (
                            snapshot.get("as_of_ms")
                            for snapshot in history.get("snapshots", [])
                        ),
                        default=None,
                    ),
                    len(history.get("snapshots", [])),
                )
            else:
                history_version = await _run_bounded_heavy(
                    version_reader,
                )
                cached = _EXCHANGE_HISTORY_CACHE
                if cached is not None and cached[:2] == (
                    mysql_source_id,
                    history_version,
                ):
                    return history_version, cached[2]
                history = await _run_bounded_heavy(
                    repo.round_exchange_history,
                )
            _EXCHANGE_HISTORY_CACHE = (mysql_source_id, history_version, history)
            _EXCHANGE_HISTORY_CACHE_AT = monotonic()
            return history_version, history

        history_task = asyncio.create_task(read_history())
        _EXCHANGE_HISTORY_IN_FLIGHT[mysql_source_id] = history_task
        read_started = monotonic()

        def _forget(finished: asyncio.Task[Any]) -> None:
            # The task runs on under its own 5 s budget after a request gave up waiting: it leaves the map
            # only when it ends, so the next request joins it and its result fills the cache (#1074).
            if _EXCHANGE_HISTORY_IN_FLIGHT.get(mysql_source_id) is finished:
                del _EXCHANGE_HISTORY_IN_FLIGHT[mysql_source_id]
            _record_shared_read(finished, mysql_source_id, read_started)

        history_task.add_done_callback(_forget)
    if fresh is not None:
        history = fresh[2]
    elif history_task is not None:
        try:
            _history_version, history = await asyncio.wait_for(
                asyncio.shield(history_task), _PERFORMANCE_OVERLAY_TIMEOUT_SECONDS
            )
        except TimeoutError as exc:
            stale = _EXCHANGE_HISTORY_CACHE
            stale_age = monotonic() - _EXCHANGE_HISTORY_CACHE_AT
            if (
                stale is None
                or stale[0] != mysql_source_id
                or stale_age >= _EXCHANGE_HISTORY_STALE_MAX_SECONDS
            ):
                raise _AnalyticsDependencyTimeout from exc
            history = stale[2]  # the last copy serves while the refresh runs
            if _EXCHANGE_HISTORY_STALE_WARNED_AT != _EXCHANGE_HISTORY_CACHE_AT:
                _EXCHANGE_HISTORY_STALE_WARNED_AT = _EXCHANGE_HISTORY_CACHE_AT
                logger.warning(
                    "performance: stage=exchange_history serving a stale copy age=%.1fs max=%.0fs",
                    stale_age,
                    _EXCHANGE_HISTORY_STALE_MAX_SECONDS,
                )
    record_report_stage(
        "performance", "exchange_history", monotonic() - history_started
    )
    logger.info(
        "performance: stage=exchange_history snapshots=%d duration=%.3fs",
        len(history.get("snapshots", [])),
        monotonic() - history_started,
    )
    cut_over_ms = history.get("cut_over_ms")
    if not history.get("snapshots"):
        return [], cut_over_ms
    if execution_events is None:
        all_fills, latest_fill_id = await _load_execution_events(mongodb)
    else:
        all_fills = execution_events
    logger.info(
        "performance: stage=mongo_reads execution_events=%d duration=versioned",
        len(all_fills),
    )
    latest_snapshot = max(
        (
            snapshot.get("as_of_ms")
            for snapshot in history["snapshots"]
            if snapshot.get("as_of_ms") is not None
        ),
        default=None,
    )
    version = (
        latest_snapshot,
        latest_fill_id,
        id(_analytics_database(mongodb)["execution_events"]),
    )
    exits_cache = _SYNTHETIC_EXITS_CACHE
    if exits_cache is not None and exits_cache[0] == version:
        synthetic = exits_cache[1]
        _SYNTHETIC_SERVED_VERSION.set((version[0], version[1]))
    else:
        synthetic_started = monotonic()
        for key in list(_SYNTHETIC_EXITS_IN_FLIGHT):
            age = monotonic() - _SYNTHETIC_EXITS_STARTED.get(key, 0.0)
            if (
                age > _SYNTHETIC_EXITS_BUILD_MAX_SECONDS
                and key not in _SYNTHETIC_EXITS_EXPIRED
            ):
                _SYNTHETIC_EXITS_EXPIRED.add(key)
                logger.warning(
                    "performance: stage=synthetic_exits build stuck age=%.1fs; "
                    "no new build until it ends",
                    age,
                )
        task = _SYNTHETIC_EXITS_IN_FLIGHT.get(version)
        if task is None and not _SYNTHETIC_EXITS_IN_FLIGHT:
            task = _start_synthetic_exits_build(
                version, cut_over_ms, all_fills, history
            )
        try:
            if task is None:
                # A build for another version is still running: never start a second one.
                raise TimeoutError
            # Shielded: this waiter's deadline must not cancel the shared build.
            synthetic = await asyncio.wait_for(
                asyncio.shield(task), _PERFORMANCE_OVERLAY_TIMEOUT_SECONDS
            )
            _SYNTHETIC_SERVED_VERSION.set((version[0], version[1]))
        except TimeoutError as exc:
            last_good = _SYNTHETIC_EXITS_CACHE
            if (
                last_good is not None
                and last_good[0][2] == version[2]
                and last_good[2] == cut_over_ms
                and monotonic() - _SYNTHETIC_EXITS_CACHE_AT
                < _SYNTHETIC_EXITS_STALE_MAX_SECONDS
            ):
                logger.info(
                    "performance: stage=synthetic_exits serving the last build rows=%d",
                    len(last_good[1]),
                )
                synthetic = last_good[1]
                _SYNTHETIC_SERVED_VERSION.set((last_good[0][0], last_good[0][1]))
            else:
                timeout = _AnalyticsDependencyTimeout()
                timeout.stage = "synthetic_exits"
                raise timeout from exc
        record_report_stage(
            "performance", "synthetic_exits", monotonic() - synthetic_started
        )
        logger.info(
            "performance: stage=synthetic_exits rows=%d duration=%.3fs",
            len(synthetic),
            monotonic() - synthetic_started,
        )
    strategy_rows = await _run_heavy(
        _filter_strategy_rows,
        synthetic,
        strategy_id,
        stringify=True,
    )
    return strategy_rows, cut_over_ms


async def _load_execution_events_once(
    mongodb: Any,
    strategy_id: str | None = None,
    *,
    force_mongodb: bool = False,
) -> tuple[list[dict[str, Any]], str | None]:
    """Read fills once per newest fill-event version and filter them per caller."""
    from data_manager.services.historic_analytics import get_mysql_adapter
    from data_manager.services.round_book import FILL_EVENT_TYPES

    mysql = None if force_mongodb else get_mysql_adapter(api_module.db_manager)
    if mysql is not None:
        global _EXECUTION_EVENTS_CACHE, _EXECUTION_EVENTS_CACHE_AT
        source_wide = (
            strategy_id is None
            and getattr(api_module.db_manager, "mongodb_adapter", None) is not None
        )
        cache_strategy_id = None if source_wide else strategy_id
        cached = _EXECUTION_EVENTS_CACHE
        if (
            cached is not None
            and cached[0] == id(mysql)
            and cached[2] == cache_strategy_id
            and monotonic() - _EXECUTION_EVENTS_CACHE_AT
            < _PERFORMANCE_HISTORY_CACHE_TTL_SECONDS
        ):
            rows = cached[3]
            return (
                rows
                if strategy_id is None or not source_wide
                else _filter_strategy_rows(rows, strategy_id)
            ), cached[1]
        from data_manager.services.historic_analytics import (
            read_execution_events_incremental,
        )

        read_started = monotonic()
        read_budget = _execution_events_mysql_timeout()
        try:
            rows, latest_fill_id = await asyncio.wait_for(
                asyncio.shield(
                    _mysql_read_once(
                        (id(mysql), cache_strategy_id),
                        lambda: asyncio.to_thread(
                            read_execution_events_incremental,
                            mysql,
                            strategy_id=cache_strategy_id,
                            limit=_ROUND_MAX_FILLS,
                        ),
                    )
                ),
                read_budget,
            )
        except TimeoutError as exc:
            logger.warning(
                "performance: stage=mysql_fills_read outcome=timeout duration=%.3fs budget=%.1fs",
                monotonic() - read_started,
                read_budget,
            )
            raise _AnalyticsDependencyTimeout(
                "execution_events MySQL read timed out"
            ) from exc
        read_seconds = monotonic() - read_started
        record_report_stage(
            "performance",
            "mysql_fills_read",
            read_seconds,
            source="refresh"
            if performance_snapshots.snapshot_refresh_active.get()
            else "on_demand",
        )
        if read_seconds > read_budget / 2:
            # dm#1100: LOG_LEVEL is WARNING in production, so a read using over half its budget is the visible signal.
            logger.warning(
                "performance: stage=mysql_fills_read outcome=slow rows=%d duration=%.3fs budget=%.1fs",
                len(rows),
                read_seconds,
                read_budget,
            )
        _EXECUTION_EVENTS_CACHE = (id(mysql), latest_fill_id, cache_strategy_id, rows)
        _EXECUTION_EVENTS_CACHE_AT = monotonic()
        return (
            rows
            if strategy_id is None or not source_wide
            else _filter_strategy_rows(rows, strategy_id)
        ), latest_fill_id

    read_started = monotonic()
    fill_filter = {"event_type": {"$in": sorted(FILL_EVENT_TYPES)}}
    if strategy_id is not None:
        fill_filter["strategy_id"] = strategy_id
    collection = _analytics_database(mongodb)["execution_events"]
    try:
        fills_descending = await asyncio.wait_for(
            collection.find(fill_filter, projection=_EXECUTION_EVENT_PROJECTION)
            .sort("timestamp", -1)
            .to_list(length=_ROUND_MAX_FILLS),
            min(
                constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS,
                _execution_events_timeout(),
            ),
        )
    except TimeoutError as exc:
        duration = monotonic() - read_started
        logger.warning(
            "performance: stage=execution_events_read outcome=timeout "
            "operation=find_sort_to_list duration=%.3fs limit=%d timeout=%.3fs",
            duration,
            _ROUND_MAX_FILLS,
            constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS,
        )
        raise _AnalyticsDependencyTimeout("execution_events read timed out") from exc
    all_fills = await _run_bounded_heavy(_chronological_rows, fills_descending)
    newest_fill = fills_descending[:1]
    latest_fill_id = (
        str(newest_fill[0].get("_id"))
        if newest_fill and newest_fill[0].get("_id") is not None
        else str(newest_fill[0].get("timestamp"))
        if newest_fill
        else None
    )
    source_id = id(collection)
    if _EXECUTION_EVENTS_CACHE is not None and _EXECUTION_EVENTS_CACHE[:3] == (
        source_id,
        latest_fill_id,
        strategy_id,
    ):
        return _EXECUTION_EVENTS_CACHE[3], latest_fill_id
    record_report_stage("performance", "mongo_reads", monotonic() - read_started)
    logger.info(
        "performance: stage=execution_events_read outcome=success "
        "operation=find_sort_to_list execution_events=%d duration=%.3fs "
        "limit=%d order=chronological",
        len(all_fills),
        monotonic() - read_started,
        _ROUND_MAX_FILLS,
    )
    _EXECUTION_EVENTS_CACHE = (source_id, latest_fill_id, strategy_id, all_fills)
    _EXECUTION_EVENTS_CACHE_AT = monotonic()
    return all_fills, latest_fill_id


def _log_execution_events_failure(task: asyncio.Future[Any]) -> None:
    """Retrieve the shared fills-read exception so a cancelled waiter never leaves it unretrieved."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("execution_events read failed: %s: %s", type(exc).__name__, exc)


async def _load_execution_events(
    mongodb: Any,
    strategy_id: str | None = None,
    *,
    force_mongodb: bool = False,
) -> tuple[list[dict[str, Any]], str | None]:
    from data_manager.services.historic_analytics import get_mysql_adapter

    mysql = None if force_mongodb else get_mysql_adapter(api_module.db_manager)
    source = (
        mysql if mysql is not None else _analytics_database(mongodb)["execution_events"]
    )
    source_wide = (
        mysql is not None
        and strategy_id is None
        and getattr(api_module.db_manager, "mongodb_adapter", None) is not None
    )
    cache_strategy_id = None if source_wide else strategy_id
    key = (id(source), cache_strategy_id, force_mongodb)
    task = _EXECUTION_EVENTS_IN_FLIGHT.get(key)
    if task is None:

        async def load_and_clear() -> tuple[list[dict[str, Any]], str | None]:
            try:
                return await _load_execution_events_once(
                    mongodb, cache_strategy_id, force_mongodb=force_mongodb
                )
            finally:
                if _EXECUTION_EVENTS_IN_FLIGHT.get(key) is asyncio.current_task():
                    _EXECUTION_EVENTS_IN_FLIGHT.pop(key, None)

        task = asyncio.create_task(load_and_clear())
        task.add_done_callback(_log_execution_events_failure)
        _EXECUTION_EVENTS_IN_FLIGHT[key] = task
    rows, latest_fill_id = await asyncio.shield(task)
    if source_wide and strategy_id is not None:
        rows = _filter_strategy_rows(rows, strategy_id)
    return rows, latest_fill_id


def _cached_execution_events_after_timeout(
    mongodb: Any,
    mysql: Any,
    strategy_id: str,
) -> tuple[list[dict[str, Any]], str | None] | None:
    """Return a recent, source-compatible snapshot when a history read times out."""
    cached = _EXECUTION_EVENTS_CACHE
    if (
        cached is None
        or monotonic() - _EXECUTION_EVENTS_CACHE_AT
        >= _PERFORMANCE_HISTORY_CACHE_TTL_SECONDS
    ):
        return None
    source = (
        mysql
        if mysql is not None
        else (
            _analytics_database(mongodb)["execution_events"]
            if mongodb is not None
            else None
        )
    )
    if source is None or cached[0] != id(source):
        return None
    rows = cached[3]
    if cached[2] is None:
        rows = _filter_strategy_rows(rows, strategy_id)
    elif cached[2] != strategy_id:
        return None
    return rows, cached[1]


def _leg_aware_pnl(
    rows: list[dict[str, Any]],
    overlay_lots: list[tuple[str, str, str, Any, float, str]] | None,
    strategy_id: str,
    *,
    synthetic_rows: list[dict[str, Any]] | None = None,
    cut_over_ms: int | None = None,
) -> dict[str, Any]:
    """Realized and unrealized P&L of one strategy from ONE leg-aware replay of its own fills (#581).

    The replay is the round book's: hedge legs stay apart, so realized and unrealized describe the same lots at
    the same time (``PnlCalculator`` nets BUY against SELL on a symbol whatever the position side). The cached
    overlay list is matched to the still-open lots by identity (symbol, leg, order id, opened at); a lot closed
    since the cache was computed is simply not open here, and a lot opened since is held by default. Returns
    ``complete`` False (and no unrealized figures) when there is no overlay list or an open lot has no mark price
    (nothing is guessed). The closed-round ``outcomes`` and ``realized`` never need the overlay: they are in every
    result. ``synthetic_rows`` are the strategy's synthetic exits (petrosa-data-manager#603) replayed with it.
    """
    from data_manager.services.round_book import (
        FILL_EVENT_TYPES,
        ROUND_ORPHAN_QUANTITY_TOLERANCE,
        RoundBook,
        _number,
        _when,
    )

    book = RoundBook()
    if cut_over_ms is not None:
        book.set_cut_over(cut_over_ms)
    marks: dict[str, float] = {}
    fills = drop_order_level_fills(
        [row for row in rows if row.get("event_type") in FILL_EVENT_TYPES]
    )
    merged = fills + list(synthetic_rows or [])
    for row in sorted(
        merged, key=lambda r: _when(r) or datetime.min.replace(tzinfo=UTC)
    ):
        book.apply(row)
        symbol = row.get("symbol")
        price = _number(row.get("fill_price") or row.get("price"))
        quantity = _number(
            row.get("fill_qty") or row.get("fill_quantity") or row.get("qty")
        )
        if symbol and price and price > 0 and quantity and quantity > 0:
            marks[str(symbol)] = (
                price  # the latest fill price, in the price the lots are valued at
            )
    # One outcome per closed round (a round the leg-aware book closed), in the order the rounds closed, a win or a
    # loss on NET P&L (realized minus the round's fees), as the calibration does. A break-even round is neither.
    closed_rounds = sorted(
        (c for c in book.closed if c.strategy_id == strategy_id),
        key=lambda c: c.closed_at,
    )
    net = [c.realized_dec - c.fees for c in closed_rounds]
    outcomes = [value > 0 for value in net if value != 0]
    realized_total = book.realized_total(strategy_id)
    if overlay_lots is None:
        return {"outcomes": outcomes, "realized": realized_total, "complete": False}
    excluded: dict[tuple[str, str, Any, str], dict[str, float]] = {}
    for symbol, leg, opened_at, order_id, quantity, kind in overlay_lots:
        key = (symbol, leg, order_id, opened_at)
        by_kind = excluded.setdefault(key, {})
        by_kind[kind] = by_kind.get(kind, 0.0) + quantity
    held_pnl = 0.0
    orphaned_pnl = 0.0
    orphaned_lots = 0
    ledger_closed_pnl = 0.0
    ledger_closed_lots = 0
    for symbol, leg, lot in book.open_lots(strategy_id):
        mark = marks.get(symbol)
        if mark is None:
            return {"outcomes": outcomes, "realized": realized_total, "complete": False}
        key = (symbol, leg, lot.order_id, _normalise_overlay_timestamp(lot.opened_at))
        by_kind = excluded.get(key, {})
        orphaned_taken = min(lot.qty, by_kind.get("orphaned", 0.0))
        remaining = lot.qty - orphaned_taken
        ledger_closed_taken = min(remaining, by_kind.get("ledger_closed", 0.0))
        remaining -= ledger_closed_taken
        if "orphaned" in by_kind:
            by_kind["orphaned"] -= orphaned_taken
        if "ledger_closed" in by_kind:
            by_kind["ledger_closed"] -= ledger_closed_taken
        sign = 1.0 if leg == "LONG" else -1.0
        per_unit = sign * (mark - lot.price)
        held_pnl += per_unit * remaining
        orphaned_pnl += per_unit * orphaned_taken
        ledger_closed_pnl += per_unit * ledger_closed_taken
        if orphaned_taken > ROUND_ORPHAN_QUANTITY_TOLERANCE * max(1.0, lot.qty):
            orphaned_lots += 1
        if ledger_closed_taken > ROUND_ORPHAN_QUANTITY_TOLERANCE * max(1.0, lot.qty):
            ledger_closed_lots += 1
    unmatched_quantity = sum(
        quantity
        for by_kind in excluded.values()
        for kind, quantity in by_kind.items()
        if kind == "orphaned" and quantity > ROUND_ORPHAN_QUANTITY_TOLERANCE
    )
    unmatched_lots = sum(
        quantity > ROUND_ORPHAN_QUANTITY_TOLERANCE
        for by_kind in excluded.values()
        for kind, quantity in by_kind.items()
        if kind == "orphaned"
    )
    return {
        "complete": True,
        "outcomes": outcomes,
        "realized": realized_total,
        "held_unrealized": held_pnl,
        "orphaned_unrealized": orphaned_pnl,
        "orphaned_lots": orphaned_lots,
        "ledger_closed_unrealized": ledger_closed_pnl,
        "ledger_closed_lots": ledger_closed_lots,
        "unmatched_quantity": unmatched_quantity,
        "unmatched_lots": unmatched_lots,
    }


async def _timed_leg_replay(
    rows: list[dict[str, Any]],
    overlay_lots: list[tuple[str, str, str, Any, float, str]] | None,
    strategy_id: str,
    *,
    synthetic_rows: list[dict[str, Any]] | None = None,
    cut_over_ms: int | None = None,
) -> dict[str, Any]:
    """``_leg_aware_pnl`` off the event loop, its duration measured against the replay budget."""
    budget_seconds, budget_source = _replay_budget_seconds()
    replay_started = perf_counter()
    try:
        try:
            return await asyncio.wait_for(
                _run_heavy(
                    _leg_aware_pnl,
                    rows,
                    overlay_lots,
                    strategy_id,
                    synthetic_rows=synthetic_rows,
                    cut_over_ms=cut_over_ms,
                ),
                constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise _AnalyticsDependencyTimeout from exc
    finally:
        replay_duration = perf_counter() - replay_started
        ROUND_BOOK_REPLAY_DURATION.observe(replay_duration)
        if replay_duration > budget_seconds * _REPLAY_BUDGET_FRACTION:
            logger.warning(
                "performance: replay duration %.3fs exceeds %.0f%% of "
                "%.3fs budget_source=%s",
                replay_duration,
                _REPLAY_BUDGET_FRACTION * 100,
                budget_seconds,
                budget_source,
            )
        record_report_stage("performance", "leg_replay", replay_duration)


def outcome_stats(outcomes: list[bool], *, known_book: bool = False) -> dict[str, Any]:
    """Wins, losses, win rate, win-rate delta and the trailing loss streak of ``outcomes`` (oldest first).

    ``known_book`` says the outcomes come from a complete replay (the leg-aware book): no closed round then means
    a streak of 0, where the netting calculator's empty list means unknown (``None``).
    """
    wins = sum(outcomes)
    losses = len(outcomes) - wins
    delta, window, standard_error = win_rate_delta_with_noise_floor(outcomes)
    consecutive_losses = None
    if outcomes or known_book:
        consecutive_losses = 0
        for won in reversed(outcomes):
            if won:
                break
            consecutive_losses += 1
    return {
        "wins": wins,
        "losses": losses,
        "win_rate": (wins / len(outcomes)) if outcomes else None,
        "win_rate_delta": delta,
        "win_rate_delta_window": window,
        "win_rate_delta_se": standard_error,
        "consecutive_losses": consecutive_losses,
    }


def _unavailable_performance(strategy_id: str) -> dict[str, Any]:
    """Return the stable performance contract when history cannot be read."""
    return {
        "stats": {
            "win_rate": None,
            "win_rate_delta": None,
            "win_rate_delta_window": None,
            "win_rate_delta_se": None,
            "wins": None,
            "losses": None,
            "consecutive_losses": None,
            "recent_pnl_trend": "neutral",
            "realized_pnl": None,
            "unrealized_pnl": None,
        },
        "metadata": {
            "strategy_id": strategy_id,
            "calculated_at": datetime.now(UTC).isoformat(),
            "source": "data-manager-analysis-no-db",
            "fills_replayed": 0,
            "history_status": "unavailable",
        },
    }


def _degraded_performance(strategy_id: str, exc: BaseException) -> dict[str, Any]:
    """Return an explicit non-success response when execution history cannot be read."""
    error = {
        "type": type(exc).__name__,
        "message": str(exc) or repr(exc),
    }
    stats = _unavailable_performance(strategy_id)["stats"]
    return {
        "degraded": True,
        "error": error,
        "stats": stats,
        "metadata": {
            "strategy_id": strategy_id,
            "calculated_at": datetime.now(UTC).isoformat(),
            "source": "data-manager-analysis-execution-events-unavailable",
            "fills_replayed": 0,
            "history_status": "unavailable",
            "degraded": True,
            "error": error,
        },
    }


def _stale_performance(
    strategy_id: str, source: Any, exc: BaseException
) -> dict[str, Any] | None:
    cached = _LAST_GOOD_PERFORMANCE.get(strategy_id)
    if cached is None or cached[0] != id(source):
        return None
    response = deepcopy(cached[1])
    error = {
        "type": type(exc).__name__,
        "message": str(exc) or repr(exc),
    }
    response["degraded"] = True
    response["stale"] = True
    response["error"] = error
    response["metadata"].update(
        {
            "source": "data-manager-analysis-last-known-good",
            "degraded": True,
            "stale": True,
            "error": error,
        }
    )
    return response


def _calculate_base_performance(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Replay fills once and return the strategy-scoped values used by requests."""
    rows_by_strategy: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("strategy_id"):
            rows_by_strategy[str(row["strategy_id"])].append(row)
    result = {
        strategy_id: _calculate_strategy_performance(strategy_rows)
        for strategy_id, strategy_rows in rows_by_strategy.items()
    }
    result["__legacy_exit_side_mapped__"] = sum(
        values["legacy_exit_side_mapped"]
        for values in result.values()
        if isinstance(values, dict)
    )
    return {
        "__legacy_exit_side_mapped__": result["__legacy_exit_side_mapped__"],
        **{
            strategy_id: {
                "outcome": values["outcome"],
                "breakdown": values["breakdown"],
            }
            for strategy_id, values in result.items()
            if isinstance(values, dict)
        },
    }


def _calculate_strategy_performance(rows: list[dict[str, Any]]) -> dict[str, Any]:
    from data_manager.services.pnl_calculator import PnlCalculator

    calculator = PnlCalculator()
    outcomes: list[bool] = []
    for row in drop_order_level_fills(rows):
        impact = calculator.apply_fill(row)
        if impact is not None and impact.realized_pnl != 0:
            outcomes.append(impact.realized_pnl > 0)
    return {
        "outcome": outcome_stats(outcomes),
        "breakdown": calculator.strategy_pnl(str(rows[0]["strategy_id"])),
        "legacy_exit_side_mapped": calculator.legacy_exit_side_mapped,
    }


async def _base_performance(
    mongodb: Any,
    rows: list[dict[str, Any]],
    latest_fill_id: str | None,
    strategy_id: str,
) -> dict[str, Any]:
    """Return version-stable base values without replaying fills on the event loop."""
    global _BASE_PERFORMANCE_CACHE
    from data_manager.services.historic_analytics import get_mysql_adapter

    mysql = get_mysql_adapter(api_module.db_manager)
    source = (
        mysql
        if mysql is not None
        else mongodb.db["execution_events"]
        if mongodb is not None
        else getattr(api_module.db_manager, "__dict__", {}).get("mysql_adapter")
    )
    version = (id(source), latest_fill_id, strategy_id)
    if _BASE_PERFORMANCE_CACHE is not None and _BASE_PERFORMANCE_CACHE[:3] == version:
        return _BASE_PERFORMANCE_CACHE[3]
    task = _BASE_PERFORMANCE_IN_FLIGHT.get(version)
    if task is None or task.cancelled():
        task = asyncio.create_task(_run_heavy(_calculate_base_performance, rows))
        _BASE_PERFORMANCE_IN_FLIGHT[version] = task
        _evict_when_failed(_BASE_PERFORMANCE_IN_FLIGHT, version, task)
    try:
        # Shielded: a cancelled waiter (request disconnect, refresh cap) must not cancel the
        # shared task, or every later waiter of this version gets CancelledError (#738).
        result = await asyncio.shield(task)
    except BaseException:
        if task.done() and _BASE_PERFORMANCE_IN_FLIGHT.get(version) is task:
            _BASE_PERFORMANCE_IN_FLIGHT.pop(version, None)
        raise
    if _BASE_PERFORMANCE_IN_FLIGHT.get(version) is task:
        _BASE_PERFORMANCE_IN_FLIGHT.pop(version, None)
    _BASE_PERFORMANCE_CACHE = (version[0], version[1], version[2], result)
    return result


def win_rate_delta_with_noise_floor(
    outcomes: list[bool],
) -> tuple[float | None, int | None, float | None]:
    """The win rate of the latest window minus the one before it, only when it is distinguishable from noise.

    The two windows hold ``w = n // 2`` outcomes each, ``a`` wins in the earlier and ``b`` in the later one.
    With the pooled win rate ``p = (a + b) / 2w`` the standard error of the difference is
    ``SE = sqrt(p (1 - p) 2 / w)``, and the delta ``(b - a) / w`` is returned only when ``|delta| > 2 SE``
    (about 95 %), else ``None`` (unknown to the CIO). The test is exact, in integers, so a tie is never decided
    by rounding: ``|delta| > 2 SE`` is ``(b - a)^2 w > 2 (a + b) (2w - a - b)``. A pooled ``p`` of 0 or 1 has no
    variance (and no delta), so ``SE`` is reported from the Laplace estimate ``(a + b + 1) / (2 w + 2)``
    there. No fixed sample size is assumed: with three outcomes each window is one trade, the delta can only be
    -1, 0 or +1 and is never above 2 SE (petrosa-data-manager#579). Returns ``(delta, w, SE)``;
    ``(None, None, None)`` below two outcomes.
    """
    window = len(outcomes) // 2
    if not window:
        return None, None, None
    earlier = sum(outcomes[-2 * window : -window])
    later = sum(outcomes[-window:])
    wins = earlier + later
    if wins in (0, 2 * window):
        pooled = (wins + 1) / (2 * window + 2)
        return None, window, math.sqrt(pooled * (1 - pooled) * 2 / window)
    standard_error = math.sqrt(wins * (2 * window - wins) / (2 * window**3))
    significant = (later - earlier) ** 2 * window > 2 * wins * (2 * window - wins)
    return ((later - earlier) / window if significant else None), window, standard_error


# petrosa-data-manager#842: the latest exchange-truth snapshot, read at most once a minute per pod and
# within a short time bound, so the request path never waits on MongoDB. A failed read keeps the last one
# (whose staleness is still judged by the serving rule).
_GROUND_TRUTH_SNAPSHOT_CACHE_SECONDS = 60.0
_GROUND_TRUTH_SNAPSHOT_READ_TIMEOUT_SECONDS = 2.0
# After a failed read the cache is dated so the next read comes in about this many seconds (#1006).
_GROUND_TRUTH_SNAPSHOT_RETRY_SECONDS = 10.0
_ground_truth_snapshot_cache: tuple[float, dict[str, Any] | None] | None = None
# Single flight: one read at a time; waiters re-check the cache once it is released (#1006).
_ground_truth_snapshot_lock = asyncio.Lock()


def _fresh_ground_truth_snapshot(now: float) -> tuple[bool, dict[str, Any] | None]:
    cached = _ground_truth_snapshot_cache
    if cached is not None and now - cached[0] < _GROUND_TRUTH_SNAPSHOT_CACHE_SECONDS:
        return True, cached[1]
    return False, None


async def _ground_truth_snapshot() -> dict[str, Any] | None:
    fresh, snapshot = _fresh_ground_truth_snapshot(monotonic())
    if fresh:
        return snapshot
    async with _ground_truth_snapshot_lock:
        return await _read_ground_truth_snapshot()


async def _read_ground_truth_snapshot() -> dict[str, Any] | None:
    global _ground_truth_snapshot_cache
    now = monotonic()
    fresh, snapshot = _fresh_ground_truth_snapshot(now)
    if fresh:
        return snapshot
    cached = _ground_truth_snapshot_cache
    adapter = getattr(api_module.db_manager, "mongodb_adapter", None)
    snapshot = cached[1] if cached else None
    cached_at = now
    if adapter is not None:
        try:
            async with asyncio.timeout(_GROUND_TRUTH_SNAPSHOT_READ_TIMEOUT_SECONDS):
                snapshot = await StrategyStatsSnapshotStore(adapter).latest()
        except Exception as exc:
            logger.warning(
                "ground-truth stats snapshot read failed: type=%s elapsed_ms=%d",
                type(exc).__name__,
                (monotonic() - now) * 1000,
            )
            cached_at = now - (
                _GROUND_TRUTH_SNAPSHOT_CACHE_SECONDS
                - _GROUND_TRUTH_SNAPSHOT_RETRY_SECONDS
            )
    _ground_truth_snapshot_cache = (cached_at, snapshot)
    return snapshot


@router.get("/performance/{strategy_id}")
async def get_strategy_performance(strategy_id: str):
    """Serve the strategy's background-refreshed snapshot; never read a database on the request path.

    The snapshot is refreshed off the request path (``performance_snapshots``): the strategy registry is
    seeded every pass and any strategy asked for joins it. Until a strategy's first snapshot exists the route
    answers at once with an explicit ``warming`` result (``degraded=true``) instead of a slow inline read. A
    snapshot past its freshness horizon is served with ``snapshot_status="stale"`` and its age; past its expiry
    the answer is degraded (``snapshot_status="expired"``), never hours-old stats presented as current.
    """
    if await strategy_stats_source.get_source(api_module.db_manager) == (
        strategy_stats_source.GROUND_TRUTH
    ):
        # petrosa-data-manager#842: the exchange-truth stats, when the switch says so
        return strategy_stats_source.performance_from_snapshot(
            await _ground_truth_snapshot(), strategy_id
        )
    store = performance_snapshots.store
    store.note_request(strategy_id)
    served = store.get(strategy_id)
    if served is None:
        return await _snapshot_miss(strategy_id)
    if served["metadata"].get("snapshot_status") == "expired":
        return _expired_performance(strategy_id, served["metadata"])
    return served


async def _snapshot_miss(strategy_id: str) -> dict[str, Any]:
    """Answer a request that found no snapshot: warming, with no database read."""
    return _warming_performance(strategy_id)


def _expired_performance(
    strategy_id: str, snapshot_metadata: dict[str, Any]
) -> dict[str, Any]:
    """The answer when the last good snapshot is past its expiry: degraded, with its age, no stats."""
    error = {
        "type": "PerformanceSnapshotExpired",
        "message": "the last performance snapshot is too old to use; refreshes are failing",
    }
    response = _unavailable_performance(strategy_id)
    response["degraded"] = True
    response["error"] = error
    response["metadata"].update(
        source="data-manager-performance-snapshot",
        degraded=True,
        error=error,
        snapshot_refresh_seconds=performance_snapshots.store.cadence,
        **snapshot_metadata,
    )
    return response


def _warming_performance(strategy_id: str) -> dict[str, Any]:
    """The answer before a strategy's first background snapshot exists: explicit, immediate, no DB read."""
    error = {
        "type": "PerformanceSnapshotWarming",
        "message": "no performance snapshot yet; the background refresh computes it",
    }
    response = _unavailable_performance(strategy_id)
    response["degraded"] = True
    response["error"] = error
    response["metadata"].update(
        source="data-manager-performance-snapshot",
        degraded=True,
        error=error,
        snapshot_status="warming",
        snapshot_refresh_seconds=performance_snapshots.store.cadence,
    )
    return response


async def compute_strategy_performance(strategy_id: str):
    """
    Returns historical performance metrics for a specific strategy.

    Computes a real win-rate + recent-P&L trend by replaying the
    persisted `execution_events` fills through the FIFO P&L calculator
    (P4.1, #601). When the database is unavailable or no fills exist,
    the response degrades to a "no-data" payload rather than failing
    the request.
    """
    request_started = monotonic()
    stage = "initialization"
    try:
        import data_manager.api.app as api_module
        from data_manager.services.historic_analytics import get_mysql_adapter

        mysql = get_mysql_adapter(api_module.db_manager)
        mongodb = getattr(api_module.db_manager, "mongodb_adapter", None)
        if not api_module.db_manager or (mysql is None and mongodb is None):
            return _unavailable_performance(strategy_id)

        source = mysql if mysql is not None else mongodb
        used_mongodb_fallback = False
        used_cached_fallback = False
        orphan_mode = _round_overlay_mode()
        stage = "execution_events_read"
        try:
            rows, latest_fill_id = await _load_execution_events(
                mongodb,
                strategy_id,
            )
        except asyncio.CancelledError:
            raise
        except _AnalyticsDependencyTimeout as exc:
            cached = _cached_execution_events_after_timeout(mongodb, mysql, strategy_id)
            if cached is not None:
                rows, latest_fill_id = cached
                used_cached_fallback = True
                logger.warning(
                    "performance: execution_events read timeout; "
                    "using recent cached snapshot strategy=%s",
                    strategy_id,
                )
            if not used_cached_fallback and mysql is not None and mongodb is not None:
                try:
                    rows, latest_fill_id = await _load_execution_events(
                        mongodb,
                        strategy_id,
                        force_mongodb=True,
                    )
                except Exception:
                    pass
                else:
                    used_mongodb_fallback = True
                    logger.warning(
                        "performance: execution_events MySQL timeout; "
                        "using MongoDB fallback strategy=%s",
                        strategy_id,
                    )
            if not used_mongodb_fallback and not used_cached_fallback:
                logger.warning(
                    "performance: stage=execution_events_read outcome=timeout "
                    "strategy=%s duration=%.3fs error_type=%s error=%r",
                    strategy_id,
                    monotonic() - request_started,
                    type(exc).__name__,
                    str(exc),
                )
                return _stale_performance(
                    strategy_id, source, exc
                ) or _degraded_performance(strategy_id, exc)
        except Exception as exc:
            logger.exception(
                "performance: stage=execution_events_read outcome=error "
                "strategy=%s duration=%.3fs exception=%s message=%r",
                strategy_id,
                monotonic() - request_started,
                type(exc).__name__,
                str(exc),
            )
            return _stale_performance(
                strategy_id, source, exc
            ) or _degraded_performance(strategy_id, exc)

        stage = "analytics_compute"
        from data_manager.services.pnl_calculator import PnlBreakdown

        base = await _base_performance(mongodb, rows, latest_fill_id, strategy_id)
        values = base.get(strategy_id, {})
        outcome = values.get("outcome")
        if outcome is None:
            outcome = outcome_stats([], known_book=True)
        if not rows:
            outcome.update(
                win_rate=0.0,
                wins=0,
                losses=0,
                consecutive_losses=0,
            )
        breakdown = values.get("breakdown", PnlBreakdown(realized=0.0, unrealized=0.0))
        # The orphan overlay of #577. off = unchanged. report = the orphaned amounts only (PnlCalculator figures
        # stay). apply = realized and unrealized both come from ONE leg-aware replay of these fills with the
        # orphaned lots left out of unrealized, so the trend total describes one book at one time.
        exposure = None
        leg_pnl = None
        leg_book = None
        overlay_timeout = False
        if orphan_mode != "off" and mongodb is not None:
            exposure = await _orphaned_lots_from_the_cache(strategy_id)
        overlay = exposure["entries"] if exposure is not None else None
        # Under apply the replay always runs: the outcomes (and realized) do not need the orphan cache, only the
        # orphan/unrealized split does, so a warming or stale cache must not bring the netting artifacts back.
        if overlay is not None or orphan_mode == "apply":
            overlay_started = monotonic()
            synthetic_rows: list[dict[str, Any]] = []
            cut_over_ms: int | None = None
            _SYNTHETIC_SERVED_VERSION.set(None)
            try:
                synthetic_rows, cut_over_ms = await _load_synthetic_exits(
                    strategy_id,
                    execution_events=rows,
                    latest_fill_id=latest_fill_id,
                )
            except _AnalyticsDependencyTimeout as exc:
                logger.warning(
                    "performance: bounded dependency timeout stage=%s "
                    "strategy=%s timeout=%.3fs",
                    getattr(exc, "stage", "exchange_history"),
                    strategy_id,
                    _PERFORMANCE_OVERLAY_TIMEOUT_SECONDS,
                )
                exposure = _unavailable_exposure("timeout")
                overlay = None
                overlay_timeout = True
            except Exception as exc:
                logger.exception(
                    "performance: execution_events read failed during synthetic exits "
                    "for %s exception=%s message=%r",
                    strategy_id,
                    type(exc).__name__,
                    exc,
                )
                exposure = _unavailable_exposure("unavailable")
                overlay = None
            if not overlay_timeout:
                source_id = id(_analytics_database(mongodb)["execution_events"])
                # The key holds the version the served exits were built at AND the current fill id: a stale
                # serve never reuses a book of older fills, and a fresh build never reuses a stale-serve book.
                synthetic_version = (
                    _SYNTHETIC_SERVED_VERSION.get(),
                    latest_fill_id,
                    source_id,
                )
                replay_key = (strategy_id, synthetic_version, repr(overlay))
                leg_book = _LEG_REPLAY_CACHE.get(replay_key)
                if leg_book is None:
                    for key in list(_LEG_REPLAY_CACHE):
                        if key[0] == strategy_id and key != replay_key:
                            _LEG_REPLAY_CACHE.pop(key, None)
                    try:
                        leg_book = await _timed_leg_replay(
                            rows,
                            overlay,
                            strategy_id,
                            synthetic_rows=synthetic_rows,
                            cut_over_ms=cut_over_ms,
                        )
                    except _AnalyticsDependencyTimeout:
                        logger.warning(
                            "performance: bounded dependency timeout stage=leg_replay "
                            "strategy=%s timeout=%.3fs",
                            strategy_id,
                            constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS,
                        )
                        exposure = _unavailable_exposure("timeout")
                        overlay = None
                        overlay_timeout = True
                    else:
                        _LEG_REPLAY_CACHE[replay_key] = leg_book
                record_report_stage(
                    "performance", "overlay", monotonic() - overlay_started
                )
        if overlay is not None:
            assert leg_book is not None
            leg_pnl = leg_book if leg_book["complete"] else None
            if leg_pnl is None:
                exposure = _unavailable_exposure("unavailable")
        ROUND_BOOK_ORPHAN_OVERLAY_UNMATCHED_QUANTITY.labels(
            strategy_id=strategy_id
        ).set(leg_pnl["unmatched_quantity"] if leg_pnl is not None else float("nan"))
        realized_pnl = breakdown.realized
        unrealized_pnl = breakdown.unrealized
        if orphan_mode == "apply" and leg_pnl is not None:
            realized_pnl = leg_pnl["realized"]
            unrealized_pnl = leg_pnl["held_unrealized"]
        if orphan_mode == "apply" and leg_book is not None:
            # The leg-aware book decides the outcomes, whatever the state of the orphan cache: the netting
            # calculator pairs a hedge strategy's LONG entry with its SHORT entry and reports losses of rounds that
            # never closed (dm#599).
            outcome = outcome_stats(leg_book["outcomes"], known_book=True)
        total_pnl = realized_pnl + unrealized_pnl
        history_status = (
            "zero_sample"
            if not rows
            else (
                "computed"
                if outcome.get("win_rate") is not None
                and outcome.get("consecutive_losses") is not None
                and (
                    outcome.get("win_rate_delta") is not None
                    or outcome.get("win_rate_delta_window") is not None
                )
                else "insufficient_history"
            )
        )
        overlay_status = exposure.get("status") if exposure is not None else "disabled"
        recent_trend = (
            "positive"
            if total_pnl > 0
            else "negative"
            if total_pnl < 0
            # "neutral" (not "flat") — matches petrosa-cio's PnlTrend enum vocabulary
            # (positive|negative|neutral). See PetroSa2/petrosa-data-manager#306.
            else "neutral"
        )

        stage = "response_build"
        response_started = monotonic()
        response = {
            "stats": {
                "win_rate": outcome["win_rate"],
                "win_rate_delta": outcome["win_rate_delta"],
                # The windows and the standard error behind the delta (and why it may be null)
                "win_rate_delta_window": outcome["win_rate_delta_window"],
                "win_rate_delta_se": outcome["win_rate_delta_se"],
                # The closed rounds behind the win rate: the posterior of the CIO net-EV gate needs them
                "wins": outcome["wins"],
                "losses": outcome["losses"],
                "consecutive_losses": outcome["consecutive_losses"],
                "recent_pnl_trend": recent_trend,
                "realized_pnl": realized_pnl,
                "unrealized_pnl": unrealized_pnl,
                **(
                    {
                        "orphaned_unrealized_pnl": (
                            leg_pnl["orphaned_unrealized"] if leg_pnl else None
                        ),
                        "orphaned_lots": leg_pnl["orphaned_lots"] if leg_pnl else None,
                        "ledger_closed_unrealized_pnl": (
                            leg_pnl["ledger_closed_unrealized"] if leg_pnl else None
                        ),
                        "ledger_closed_lots": (
                            leg_pnl["ledger_closed_lots"] if leg_pnl else None
                        ),
                    }
                    if exposure is not None
                    else {}
                ),
            },
            "metadata": {
                "strategy_id": strategy_id,
                "calculated_at": datetime.now(UTC).isoformat(),
                "source": "data-manager-pnl-calculator",
                "history_source": (
                    "execution_events_mongodb_fallback"
                    if used_mongodb_fallback
                    else "execution_events_cached_fallback"
                    if used_cached_fallback
                    else "execution_events_mysql"
                    if mysql is not None
                    else "execution_events"
                ),
                "history_as_of": latest_fill_id,
                "fills_replayed": len(rows),
                "sample_status": "zero_sample" if not rows else "sampled",
                "history_status": history_status,
                "overlay_status": overlay_status,
                "legacy_exit_side_mapped": base.get("__legacy_exit_side_mapped__", 0),
                **(
                    {
                        "orphan_overlay": exposure["status"],
                        "orphan_marking": orphan_mode,
                        # which book the realized/unrealized/trend figures come from
                        "pnl_source": (
                            "round-book-legs"
                            if orphan_mode == "apply" and leg_pnl is not None
                            else "pnl-calculator"
                        ),
                        # which book wins, losses, win rate and the streak come from
                        **(
                            {
                                "outcome_source": (
                                    "round-book-legs"
                                    if leg_book is not None
                                    else "pnl-calculator"
                                )
                            }
                            if orphan_mode == "apply"
                            else {}
                        ),
                        "orphan_overlay_unmatched_quantity": (
                            leg_pnl["unmatched_quantity"] if leg_pnl else None
                        ),
                        "orphan_overlay_unmatched_lots": (
                            leg_pnl["unmatched_lots"] if leg_pnl else None
                        ),
                    }
                    if exposure is not None
                    else {}
                ),
            },
        }
        response_duration = monotonic() - response_started
        record_report_stage("performance", "response_build", response_duration)
        logger.info(
            "performance: stage=response_build strategy=%s duration=%.3fs",
            strategy_id,
            response_duration,
        )
        logger.info(
            "performance: stage=total strategy=%s fills=%d duration=%.3fs",
            strategy_id,
            len(rows),
            monotonic() - request_started,
        )
        stats = response["stats"]
        if stats["win_rate"] is not None and stats["consecutive_losses"] is not None:
            _LAST_GOOD_PERFORMANCE[strategy_id] = (id(source), deepcopy(response))
            if len(_LAST_GOOD_PERFORMANCE) > 64:
                _LAST_GOOD_PERFORMANCE.pop(next(iter(_LAST_GOOD_PERFORMANCE)))
        return response
    except Exception as e:
        if isinstance(e, _AnalyticsDependencyTimeout):
            source = locals().get("source")
            if source is not None:
                stale = _stale_performance(strategy_id, source, e)
                if stale is not None:
                    return stale
        logger.error(
            "performance: stage=%s outcome=error strategy=%s duration=%.3fs "
            "exception=%s message=%r",
            stage,
            strategy_id,
            monotonic() - request_started,
            type(e).__name__,
            str(e),
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        duration = monotonic() - request_started
        STRATEGY_PERFORMANCE_DURATION.observe(duration)
        logger.info(
            "performance: request strategy=%s duration=%.3fs endpoint_budget=%.3fs",
            strategy_id,
            duration,
            constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS,
        )


async def compute_slippage_by_regime(
    db_manager: Any,
    window_days: float = 30.0,
    symbol: str | None = None,
    role: str | None = None,
    source: str = "on_demand",
) -> dict[str, Any]:
    """Slippage per market regime from the per-fill cost telemetry (petrosa-data-manager#535).

    Joins each fill's slippage with the regime in force for its symbol at fill time and reports the count, mean,
    median and p90 in basis points per regime and per (regime, symbol), with the ratio to the overall median.
    Read-only; fills without recorded slippage are counted and left out, fills before the first regime are
    grouped under ``no_regime``.
    """
    from data_manager.services.slippage_report import FILL_EVENT_TYPES, build_report

    if not db_manager or not getattr(db_manager, "mongodb_adapter", None):
        raise HTTPException(status_code=503, detail="MongoDB is unavailable")
    since = datetime.now(UTC) - timedelta(days=window_days)
    query: dict[str, Any] = {
        "event_type": {"$in": sorted(FILL_EVENT_TYPES)},
        "timestamp": {"$gte": since},
    }
    if symbol:
        query["symbol"] = symbol
    mongodb = db_manager.mongodb_adapter
    read_started = monotonic()
    try:
        fills = await _read_retry_timeout(
            lambda: _analytics_database(mongodb)["execution_events"]
            .find(query, SLIPPAGE_FILL_PROJECTION)
            .sort("timestamp", 1)
            .batch_size(_SLIPPAGE_BATCH_SIZE)
            .to_list(length=_SLIPPAGE_MAX_FILLS)
        )
        regimes: dict[str, list[dict[str, Any]]] = {}
        from data_manager.services.slippage_report import _when

        unstamped_oldest: dict[str, datetime] = {}
        for row in fills:
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            if payload.get("regime_at_fill") or row.get("regime_at_fill"):
                continue
            pair = str(row.get("symbol") or "")
            fill_when = _when(row.get("fill_time") or row.get("timestamp"))
            if pair and fill_when is not None:
                previous = unstamped_oldest.get(pair)
                if previous is None or fill_when < previous:
                    unstamped_oldest[pair] = fill_when

        for pair in sorted(unstamped_oldest):
            regime_since = unstamped_oldest[pair] - timedelta(
                seconds=constants.ANALYTICS_INTERVAL
            )
            collection = mongodb.db[f"analytics_{pair}_regime"]
            anchor = await _read_retry_timeout(
                lambda c=collection, s=regime_since: c.find(
                    {"timestamp": {"$lt": s}}, REGIME_DOC_PROJECTION
                )
                .sort("timestamp", -1)
                .to_list(length=1)
            )
            bounded = await _read_retry_timeout(
                lambda c=collection, s=regime_since: c.find(
                    {"timestamp": {"$gte": s}}, REGIME_DOC_PROJECTION
                )
                .batch_size(_SLIPPAGE_BATCH_SIZE)
                .to_list(length=_REGIME_MAX_DOCS)
            )
            regimes[pair] = anchor + bounded
        record_report_stage(
            "slippage_by_regime",
            "read+decode",
            monotonic() - read_started,
            source=source,
        )
        fills = list(fills)
        regimes = {pair: list(rows) for pair, rows in regimes.items()}
    except Exception as exc:
        logger.error(
            "slippage-by-regime: read failed: %s: %s",
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    compute_started = monotonic()
    report = await _run_heavy(build_report, fills, regimes, role=role)
    record_report_stage(
        "slippage_by_regime", "compute", monotonic() - compute_started, source=source
    )
    report["metadata"] = {
        "calculated_at": datetime.now(UTC).isoformat(),
        "window_days": window_days,
        "fills_read": len(fills),
        "truncated": len(fills) >= _SLIPPAGE_MAX_FILLS,
        "source": "data-manager-slippage-by-regime",
    }
    return report


@router.get("/slippage-by-regime")
async def get_slippage_by_regime(
    window_days: float = Query(
        30.0, gt=0, le=365, description="Trailing window of fills"
    ),
    symbol: str | None = Query(None, description="One symbol; all when omitted"),
    role: str | None = Query(
        None, pattern="^(entry|exit)$", description="entry or exit fills only"
    ),
):
    precomputer = getattr(api_module, "report_precomputer", None)
    if (
        precomputer is not None
        and symbol is None
        and role is None
        and window_days == 30
    ):
        cached = await precomputer.get_or_compute(
            "slippage_by_regime",
            lambda: compute_slippage_by_regime(api_module.db_manager, 30),
            window_days=30,
        )
        if cached is not None:
            return cached
        raise HTTPException(
            status_code=503,
            detail="report_warming",
            headers={"Retry-After": "15"},
        )
    return await compute_slippage_by_regime(
        api_module.db_manager, window_days, symbol, role
    )


# petrosa-data-manager#823: labelled bounds for the MySQL-first round read (env-overridable).
_ROUND_MYSQL_MAX_EXECUTION_MS = int(os.getenv("ROUND_MYSQL_MAX_EXECUTION_MS", "8000"))
# Dual-writes stamp mysql_copied_at within seconds; only this recent span can hold an uncopied fill.
_ROUND_UNCOPIED_LOOKBACK_SECONDS = float(
    os.getenv("ROUND_UNCOPIED_LOOKBACK_SECONDS", str(3 * 86400))
)
_ROUND_MYSQL_COLUMNS = (
    "event_key",
    "decision_id",
    "strategy_id",
    "order_id",
    "event_type",
    "timestamp",
    "reason",
    "symbol",
    "side",
    "qty",
    "fill_qty",
    "fill_quantity",
    "price",
    "fill_price",
    "fill_time",
    "fee",
    "fee_asset",
    "pnl",
    "payload",
)


def _mysql_round_row(row: Any) -> dict[str, Any]:
    """A MySQL ``execution_events`` row in the shape of the Mongo document the round book reads."""
    doc: dict[str, Any] = {}
    for key in _ROUND_MYSQL_COLUMNS:
        value = row.get(key)
        if isinstance(value, Decimal):
            value = float(value)
        elif isinstance(value, datetime) and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        doc[key] = value
    payload = doc.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    doc["payload"] = payload if isinstance(payload, dict) else {}
    return doc


def _read_round_fills_mysql(
    mysql: Any,
    event_types: list[str],
    start: datetime,
    end: datetime,
    strategy_id: str | None,
    cap: int,
) -> list[dict[str, Any]]:
    """The window's fills from the MySQL historic copy (petrosa-data-manager#823).

    Every execution event is dual-written to MySQL as it arrives; reading the window there avoids pulling up
    to 50k documents through the Atlas link, which timed out on every 30/90-day replay.
    """
    from sqlalchemy import bindparam, text

    engine = mysql._ensure_connected()
    strategy_clause = "AND strategy_id = :strategy_id " if strategy_id else ""
    statement = text(
        f"SELECT /*+ MAX_EXECUTION_TIME({_ROUND_MYSQL_MAX_EXECUTION_MS}) */ "
        f"{', '.join(_ROUND_MYSQL_COLUMNS)} FROM execution_events "
        "WHERE timestamp >= :start AND timestamp <= :end "
        "AND event_type IN :events "
        f"{strategy_clause}"
        "ORDER BY timestamp LIMIT :cap"
    ).bindparams(bindparam("events", expanding=True))
    params: dict[str, Any] = {
        "events": event_types,
        "start": start.astimezone(UTC).replace(tzinfo=None),
        "end": end.astimezone(UTC).replace(tzinfo=None),
        "cap": cap,
    }
    if strategy_id:
        params["strategy_id"] = strategy_id
    with engine.begin() as connection:
        rows = connection.execute(statement, params).mappings().all()
    return list(rows)


def _shape_round_fills(rows: list[Any]) -> list[dict[str, Any]]:
    """Convert raw MySQL rows to fill documents: CPU work, so it runs on the analytics worker."""
    return [_mysql_round_row(row) for row in rows]


def _round_event_key(row: dict[str, Any]) -> str:
    return f"{row.get('order_id')}:{row.get('event_type')}"


def _merge_round_fills(
    mysql_rows: list[dict[str, Any]], mongo_rows: list[dict[str, Any]], cap: int
) -> list[dict[str, Any]]:
    """MySQL rows plus the Mongo documents not copied yet, once each, in time order, at most ``cap``."""
    merged: dict[str, dict[str, Any]] = {}
    for row in mysql_rows:
        merged[_round_event_key(row)] = row
    for row in mongo_rows:
        merged.setdefault(_round_event_key(row), row)

    def when(row: dict[str, Any]) -> datetime:
        value = row.get("timestamp")
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=UTC)
        return datetime.min.replace(tzinfo=UTC)

    return sorted(merged.values(), key=when)[:cap]


def _round_overlay_mode() -> str:
    mode = os.getenv("ROUND_ORPHAN_MARKING", "report").lower()
    return mode if mode in {"off", "report", "apply"} else "report"


def _slice_round_report(report: dict[str, Any], strategy_id: str) -> dict[str, Any]:
    """One strategy's part of a full replay, with the totals and the check of that strategy alone."""
    strategy = report["strategies"].get(strategy_id)
    report["strategies"] = {strategy_id: strategy} if strategy else {}
    fills = strategy["fills"] if strategy else 0
    report["unattributed"] = {}
    report["totals"] = {
        "fills": fills,
        "attributed_to_a_strategy": fills,
        "unattributed": 0,
        "position_side_unknown": strategy["position_side_unknown"] if strategy else 0,
        "legacy_exit_side_mapped": strategy["legacy_exit_side_mapped"]
        if strategy
        else 0,
    }
    report["accounted"] = strategy is None or strategy["fills"] == strategy[
        "fills_in_closed_rounds"
    ] + strategy["fills_in_open_rounds"] + strategy.get(
        "fills_in_orphaned_rounds", 0
    ) + strategy.get("fills_in_excluded_pre_history_rounds", 0)
    return report


async def _flag_round_rows(report: dict[str, Any]) -> None:
    """Add the loss-vs-plan flag to each round row (petrosa-data-manager#987). Read-only.

    The stop comes from the round's position row, else its decision. When the stop reads fail, every row
    says ``planned_stop_unknown`` rather than failing the report.
    """
    from data_manager.services.scorecard import plan_fields, resolve_stop

    inputs = report.pop("round_plan_inputs", None)
    rows = report.get("round_rows")
    if not rows or inputs is None:
        return
    stops: dict[str, Decimal] = {}
    decisions: dict[str, dict[str, Any]] = {}
    try:
        from data_manager.api.routes import strategy_net_r

        stops = await strategy_net_r._load_stops(
            sorted({p for i in inputs for p in i["position_ids"]})
        )
        decisions = await strategy_net_r._load_decisions(
            sorted({d for i in inputs for d in i["decision_ids"]})
        )
    except Exception as exc:
        logger.warning("rounds: planned-stop read failed: %s", exc)
    for row, i in zip(rows, inputs, strict=True):
        stop = resolve_stop(i["position_ids"], i["decision_ids"], stops, decisions)
        row.update(plan_fields(i["net"], i["entry_notional"], stop))


async def compute_closed_rounds(
    db_manager: Any,
    strategy_id: str | None = None,
    window_days: float = 30.0,
    source: str = "on_demand",
) -> dict[str, Any]:
    """Per-strategy fills, closed and open rounds, closed-round rate and median holding time.

    Every fill is accounted for: in a closed round, in the open round of its strategy, or unattributed with a
    reason (petrosa-data-manager#537). ``n`` is the number of closed rounds behind the rate and the holding
    time, so a consumer can tell when a figure is too thin to use.

    The orphan overlay (petrosa-data-manager#576) allocates the exchange quantity across ALL strategies, so it
    is built from the replay of every fill. A call for one strategy takes its figures from that replay when it
    is complete; when the read of all fills is cut at the cap, the strategy's figures come from a read of its own
    fills (never from the cut data) and the overlay is reported ``disabled_truncated``.
    """
    from data_manager.services.round_book import FILL_EVENT_TYPES, build_report

    total_started = monotonic()
    scope = "strategy" if strategy_id else "global"
    if not db_manager or not getattr(db_manager, "mongodb_adapter", None):
        raise HTTPException(status_code=503, detail="MongoDB is unavailable")
    mode = _round_overlay_mode()
    mongodb = db_manager.mongodb_adapter
    window_end = datetime.now(UTC)
    window_start = window_end - timedelta(days=window_days)
    base_query: dict[str, Any] = {
        "event_type": {"$in": sorted(FILL_EVENT_TYPES)},
        "timestamp": {"$gte": window_start, "$lte": window_end},
    }

    mysql_history = getattr(db_manager, "mysql_adapter", None)
    fills_source = {"source": "mongo", "uncopied_read": "not_needed"}

    async def read(query: dict[str, Any]) -> list[dict[str, Any]]:
        read_started = monotonic()
        fills_source.update(source="mongo", uncopied_read="not_needed")
        collection = _analytics_database(mongodb)["execution_events"]
        rows: list[dict[str, Any]] | None = None
        if mysql_history is not None:
            # petrosa-data-manager#823: the MySQL historic copy, plus the few Mongo documents not copied yet.
            mysql_started = monotonic()
            try:
                # Raw fetch off the loop on the default executor (I/O); the row conversion stays on the
                # single analytics worker so the GIL-holding part is bounded by the one-worker limit.
                raw_rows = await asyncio.to_thread(
                    _read_round_fills_mysql,
                    mysql_history,
                    sorted(FILL_EVENT_TYPES),
                    window_start,
                    window_end,
                    query.get("strategy_id"),
                    _ROUND_MAX_FILLS,
                )
                mysql_rows = await _run_heavy(_shape_round_fills, raw_rows)
            except Exception as exc:
                logger.warning(
                    "rounds: MySQL execution_events read failed, reading Mongo: %s", exc
                )
            else:
                fills_source["source"] = "mysql"
                # Only the recent span: older documents were stamped by the dual-write, or copied
                # by the historic backfill (which never stamps them) and are in MySQL already.
                uncopied_since = max(
                    window_start,
                    window_end - timedelta(seconds=_ROUND_UNCOPIED_LOOKBACK_SECONDS),
                )
                uncopied_query = {
                    **query,
                    "timestamp": {"$gte": uncopied_since, "$lte": window_end},
                    "mysql_copied_at": {"$exists": False},
                }
                try:
                    uncopied = await (
                        collection.find(
                            uncopied_query,
                            projection=ROUND_BOOK_PROJECTION,
                        )
                        .sort("timestamp", 1)
                        .to_list(length=_ROUND_MAX_FILLS)
                    )
                    fills_source["uncopied_read"] = "ok"
                except PyMongoError as exc:
                    # The fills not yet in MySQL are missing: say so instead of returning nothing.
                    logger.warning(
                        "rounds: uncopied execution_events read failed: %s", exc
                    )
                    uncopied = []
                    fills_source["uncopied_read"] = "failed"
                rows = _merge_round_fills(mysql_rows, uncopied, _ROUND_MAX_FILLS)
            finally:
                record_report_stage(
                    "rounds",
                    "mysql_fills_read",
                    monotonic() - mysql_started,
                    source=source,
                    scope=scope,
                )
        if rows is None:
            cursor = collection.find(query, projection=ROUND_BOOK_PROJECTION).sort(
                "timestamp", 1
            )
            rows = await cursor.to_list(length=_ROUND_MAX_FILLS)
        record_report_stage(
            "rounds",
            "read+decode",
            monotonic() - read_started,
            source=source,
            scope=scope,
        )
        return rows

    own_query = {**base_query, "strategy_id": strategy_id} if strategy_id else None
    try:
        rows = await read(own_query if own_query and mode == "off" else base_query)
        truncated = len(rows) >= _ROUND_MAX_FILLS
        overlay_cut = False
        if own_query and mode != "off" and truncated:
            # The read of all fills is cut: this strategy's figures must not come from it.
            overlay_cut = True
            rows = await read(own_query)
            truncated = len(rows) >= _ROUND_MAX_FILLS
    except NetworkTimeout as exc:
        logger.warning("rounds: execution_events read timed out: %s", exc)
        report = await _run_heavy(
            build_report,
            [],
            window_days=window_days,
            exchange=None,
            closed_entry_orders=None,
            apply_overlay=False,
            exchange_history=None,
        )
        report["status"] = "partial"
        record_report_stage(
            "rounds",
            "total",
            monotonic() - total_started,
            source=source,
            scope=scope,
        )
        report["metadata"] = {
            "calculated_at": datetime.now(UTC).isoformat(),
            "fills_read": 0,
            "truncated": True,
            "source": "data-manager-round-book",
            "covered_window": {
                "start": window_start.isoformat(),
                "end": window_end.isoformat(),
            },
        }
        return report
    except Exception as exc:
        logger.error("rounds: execution_events read failed: %s", exc, exc_info=True)
        record_report_stage(
            "rounds",
            "total",
            monotonic() - total_started,
            source=source,
            scope=scope,
        )
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    overlay_possible = mode != "off" and not overlay_cut and not truncated
    exchange = None
    closed_entry_orders: set[str] | None = None
    exchange_history: dict[str, Any] | None = None
    exchange_history_failed = False
    overlay_inputs_partial = False
    overlay_inputs_missing = False
    overlay_last_good_age: float | None = None
    live_read = None
    mysql = getattr(db_manager, "mysql_adapter", None)
    global_read = not (own_query and mode == "off") and not overlay_cut
    if mysql is not None:
        from data_manager.db.repositories.ledger_repository import LedgerRepository

        repo = LedgerRepository(mysql, mongodb)
        if global_read and not truncated:
            history_started = monotonic()
            try:
                # Synthetic exits: the exchange snapshot series after the cut-over (petrosa-data-manager#603).
                exchange_history = await asyncio.to_thread(repo.round_exchange_history)
            except Exception as exc:
                logger.warning("rounds: exchange history unavailable: %s", exc)
                exchange_history_failed = True
            finally:
                record_report_stage(
                    "rounds",
                    "round_exchange_history",
                    monotonic() - history_started,
                    source=source,
                    scope=scope,
                )
        if overlay_possible:
            overlay_started = monotonic()
            live_started = monotonic()
            read_seconds: dict[str, float] = {}
            failed_reads: list[str] = []

            async def _timed(name, read):
                started = monotonic()
                try:
                    return await read
                except BaseException:
                    failed_reads.append(name)
                    raise
                finally:
                    read_seconds[name] = monotonic() - started

            global _live_closed_in_flight
            cached_live = _live_closed_last_good
            if (
                cached_live is not None
                and monotonic() - cached_live[0] <= _LIVE_CLOSED_IDS_CACHE_TTL_SECONDS
            ):
                live_read, live_task = cached_live[1], None
            elif (
                _live_closed_in_flight is not None and not _live_closed_in_flight.done()
            ):
                live_read, live_task = None, _live_closed_in_flight
            else:
                live_read = repo.live_closed_entry_order_ids()
                if not asyncio.iscoroutine(live_read):
                    live_task = None
                else:
                    live_task = _live_closed_in_flight = asyncio.create_task(
                        _timed("live_closed_entry_order_ids", live_read)
                    )
                    live_task.add_done_callback(
                        partial(_remember_live_closed, started=live_started)
                    )
            historic_read = False
            historic_closed_entry_orders: set[str] = set()
            try:
                exchange, historic_closed_entry_orders = await asyncio.gather(
                    _timed(
                        "round_overlay_snapshot",
                        asyncio.to_thread(repo.round_overlay_snapshot),
                    ),
                    _timed(
                        "closed_entry_order_ids",
                        asyncio.to_thread(repo.closed_entry_order_ids),
                    ),
                )
                historic_read = True
                if live_task is None:
                    live_closed_entry_orders = live_read
                else:
                    live_budget = (
                        _LIVE_CLOSED_IDS_REFRESH_TIMEOUT_SECONDS
                        if source == "refresh"
                        else _LIVE_CLOSED_IDS_TIMEOUT_SECONDS
                    )
                    # One budget from the start of the live read, which runs beside the historic reads.
                    # shield: a timeout leaves the read running so it still refreshes the last-good copy.
                    try:
                        live_closed_entry_orders = await asyncio.wait_for(
                            asyncio.shield(live_task),
                            timeout=max(
                                0.0,
                                live_budget - (monotonic() - live_started),
                            ),
                        )
                    except TimeoutError:
                        failed_reads.append("live_closed_entry_order_ids")
                        raise
                    except asyncio.CancelledError:
                        # The shared task ended cancelled but this request was not: a failed read, not a cancel.
                        me = asyncio.current_task()
                        if not live_task.cancelled() or (me and me.cancelling()):
                            raise
                        failed_reads.append("live_closed_entry_order_ids")
                        raise RuntimeError("shared live closed ids read was cancelled")
                closed_entry_orders = (
                    historic_closed_entry_orders | live_closed_entry_orders
                )
            except Exception as exc:
                read_timings = " ".join(
                    f"{name}={read_seconds[name]:.2f}s"
                    if name in read_seconds
                    else f"{name}=unfinished>{monotonic() - live_started:.2f}s"
                    for name in (
                        "round_overlay_snapshot",
                        "closed_entry_order_ids",
                        "live_closed_entry_order_ids",
                    )
                )
                failed_read = ",".join(dict.fromkeys(failed_reads)) or "unknown"
                last_good = _live_closed_last_good
                if (
                    historic_read
                    and last_good is not None
                    and monotonic() - last_good[0] <= _LIVE_CLOSED_IDS_MAX_AGE_SECONDS
                ):
                    logger.warning(
                        "rounds: live closed ids refresh failed (%s: %s), serving the last good copy; "
                        "failed read=%s; %s",
                        type(exc).__name__,
                        exc,
                        failed_read,
                        read_timings,
                    )
                    closed_entry_orders = historic_closed_entry_orders | last_good[1]
                    overlay_last_good_age = monotonic() - last_good[0]
                else:
                    logger.warning(
                        "rounds: orphan overlay inputs unavailable: %s: %s; failed read=%s; %s",
                        type(exc).__name__,
                        exc,
                        failed_read,
                        read_timings,
                    )
                    # Without the live closures a lot closed only in the live store would look orphaned against a flat
                    # exchange, so no overlay input is kept: build_report skips the overlay (a 200, not a 500).
                    exchange, closed_entry_orders = None, None
                    overlay_inputs_partial = historic_read
                    overlay_inputs_missing = not historic_read
            finally:
                if live_task is not None:
                    # Never cancelled here (#999): other requests may wait on this shared read, and a cancelled
                    # owner must not cancel them. It is bounded by the store read and refreshes the last-good copy.
                    if live_task.done() and not live_task.cancelled():
                        live_task.exception()  # mark a failure retrieved when the gather raised first
                record_report_stage(
                    "rounds",
                    "live_closed_entry_order_ids",
                    monotonic() - live_started,
                    source=source,
                    scope=scope,
                )
                record_report_stage(
                    "rounds",
                    "round_overlay_snapshot",
                    monotonic() - overlay_started,
                    source=source,
                    scope=scope,
                )
    if overlay_possible and exchange is None and not overlay_inputs_partial:
        exchange, closed_entry_orders = {"as_of_ms": None, "rows": []}, set()
    try:
        compute_started = monotonic()
        report = await _run_heavy(
            build_report,
            rows,
            window_days=window_days,
            exchange=exchange,
            closed_entry_orders=closed_entry_orders,
            apply_overlay=mode == "apply",
            exchange_history=exchange_history,
            round_rows_for=strategy_id,
            with_plan_inputs=True,
        )
        await _flag_round_rows(report)
        record_report_stage(
            "rounds",
            "fifo_round_build",
            monotonic() - compute_started,
            source=source,
            scope=scope,
        )
    finally:
        record_report_stage(
            "rounds",
            "total",
            monotonic() - total_started,
            source=source,
            scope=scope,
        )
    if overlay_inputs_partial or exchange_history_failed:
        # Without the history the synthetic exits are missing, so closed rounds count as open again.
        report["status"] = "partial"
    if overlay_last_good_age is not None:
        # Additive: absent means the live read was fresh.
        report["overlay_source"] = "last_good"
        report["overlay_age_seconds"] = round(overlay_last_good_age, 1)
    if mode == "off":
        report["orphan_overlay"] = "off"
    elif overlay_cut or truncated:
        report["orphan_overlay"] = "disabled_truncated"
    elif overlay_inputs_missing:
        report["orphan_overlay"] = "missing"
    elif overlay_inputs_partial:
        report["orphan_overlay"] = "partial"
    if strategy_id and not (mode == "off" or overlay_cut):
        report = _slice_round_report(report, strategy_id)
    for owner, strategy in report["strategies"].items():
        ROUND_BOOK_ORPHANED_LOTS.labels(strategy_id=owner).set(
            strategy.get("orphaned_lots", 0)
        )
    if strategy_id and strategy_id not in report["strategies"]:
        ROUND_BOOK_ORPHANED_LOTS.labels(strategy_id=strategy_id).set(0)
    ROUND_BOOK_SNAPSHOT_AGE.set(report.get("exchange_snapshot_age_seconds", -1))
    report["metadata"] = {
        "calculated_at": datetime.now(UTC).isoformat(),
        "fills_read": len(rows),
        "truncated": truncated,
        "source": "data-manager-round-book",
        "fills_source": fills_source["source"],
        "uncopied_read": fills_source["uncopied_read"],
    }
    if fills_source["uncopied_read"] == "failed":
        report["status"] = "partial"
    return report


@router.get("/rounds")
async def get_closed_rounds(
    strategy_id: str | None = Query(None, description="One strategy; all when omitted"),
    window_days: float = Query(
        30.0, gt=0, le=365, description="Window of the rate and holding time"
    ),
):
    if window_days == 30 and await strategy_stats_source.get_source(
        api_module.db_manager
    ) == (strategy_stats_source.GROUND_TRUTH):
        # petrosa-data-manager#842: the exchange-truth rounds, when the switch says so
        body = strategy_stats_source.rounds_from_snapshot(
            await _ground_truth_snapshot()
        )
        if strategy_id is not None:
            body["strategies"] = {
                k: v for k, v in body["strategies"].items() if k == strategy_id
            }
        return body
    precomputer = getattr(api_module, "report_precomputer", None)
    if precomputer is not None and strategy_id is None and window_days == 30:
        cached = await precomputer.get_or_compute(
            "rounds",
            lambda: compute_closed_rounds(api_module.db_manager, None, 30),
            window_days=30,
        )
        if cached is not None:
            return cached
        raise HTTPException(
            status_code=503,
            detail="report_warming",
            headers={"Retry-After": "15"},
        )
    if window_days != _ROUND_DIRECT_DAYS:
        # #955, #985: every window but 30 shares the scoped cache. A 7-day compute reads the same fills as a 90-day
        # one (18-24 s measured); the 30-day read is fast only because it is served from the exchange-truth
        # snapshot or the precomputer above.
        return await _scoped_rounds_cached(
            strategy_id or ROUND_ALL_STRATEGIES, window_days
        )
    return await compute_closed_rounds(api_module.db_manager, strategy_id, window_days)


# petrosa-data-manager#953: a strategy window above 30 days takes about 23 s to compute (fills read, exchange
# history, replay), so a request never waits for it. Each (strategy, window) report is kept in process and served
# at once; an old one is served while one background task replaces it; a cold key waits at most the budget and
# then answers 503 report_warming (the contract of the 30-day global report).
# shortcut: per-process cache (each replica warms its own), bounded by entry count; move to the report
# precomputer's Mongo cache if replicas multiply or the first read after a restart must not warm.
_ROUND_DIRECT_DAYS = 30.0  # served above by the snapshot or the precomputer
ROUND_ALL_STRATEGIES = ""  # cache key of a read without strategy_id (#955)
_ROUND_SCOPED_CACHE_TTL_SECONDS = float(
    os.getenv("DATA_MANAGER_ROUNDS_SCOPED_CACHE_TTL_SECONDS", "300")
)
_ROUND_SCOPED_COLD_WAIT_SECONDS = float(
    os.getenv("DATA_MANAGER_ROUNDS_SCOPED_COLD_WAIT_SECONDS", "1.5")
)
_ROUND_SCOPED_PARTIAL_TTL_SECONDS = 30.0  # a partial report is retried sooner
_ROUND_SCOPED_CACHE_MAX_ENTRIES = 32
# An entry older than this is never served; the read waits like a cold key. Up to here a stale entry is served at
# once (metadata.stale and metadata.age_seconds say so) and one background task replaces it, so a warmed entry that
# nobody read for hours (#964: 1 h made the first read after an idle hour take 17 s and come back partial) never
# computes on the request path. 24 h bounds how old a served report can be.
_ROUND_SCOPED_MAX_AGE_SECONDS = float(
    os.getenv("DATA_MANAGER_ROUNDS_SCOPED_MAX_AGE_SECONDS", "86400")
)
# Computes running at once. A strategy_id or window outside the warmed set cannot fan out more than this many
# 23 s computes: the extra cold key answers 429 and is not computed.
_ROUND_SCOPED_MAX_IN_FLIGHT = 4
_ROUND_SCOPED_WARM_WINDOW_DAYS = 90.0
# Start-up warm-up covers every configured strategy, one compute at a time, in the order given (the sorted
# configured ids). Bound = strategies x per-strategy seconds + margin: the measured 90-day compute is 20.7-25.8 s,
# so 30 s per strategy; 19 strategies -> 19 x 30 + 60 = 630 s. A strategy that does not finish in its 30 s keeps
# computing in the background and the warm-up moves on.
_ROUND_SCOPED_WARM_PER_STRATEGY_SECONDS = 30.0
_ROUND_SCOPED_WARM_MARGIN_SECONDS = 60.0
_ROUND_SCOPED_CACHE: dict[tuple[str, float], tuple[float, dict[str, Any]]] = {}
_ROUND_SCOPED_IN_FLIGHT: dict[tuple[str, float], asyncio.Task[None]] = {}
# Repeated partial refreshes per key (#964): (monotonic time of the last one, how many in a row). A partial
# refresh never replaces a complete entry, and the next try waits a bounded exponential delay (30, 60, 120, 240,
# then 300 s) so an overlay read that keeps timing out is not retried every partial TTL. Cleared on success.
_ROUND_SCOPED_PARTIAL_BACKOFF_CAP_SECONDS = 300.0
_ROUND_SCOPED_PARTIAL_STREAK: dict[tuple[str, float], tuple[float, int]] = {}


def _partial_retry_delay(streak: int) -> float:
    return min(
        _ROUND_SCOPED_PARTIAL_TTL_SECONDS * 2 ** (streak - 1),
        _ROUND_SCOPED_PARTIAL_BACKOFF_CAP_SECONDS,
    )


async def _refresh_scoped_rounds(key: tuple[str, float]) -> str | None:
    """Replace one cache entry; return None on success or "Type: message" on failure."""
    try:
        report = await compute_closed_rounds(
            api_module.db_manager, key[0] or None, key[1]
        )
    except Exception as exc:
        logger.warning(
            "rounds: scoped refresh failed strategy=%s window_days=%s: %s: %s",
            key[0],
            key[1],
            type(exc).__name__,
            exc,
        )
        return f"{type(exc).__name__}: {exc}"
    kept = _ROUND_SCOPED_CACHE.get(key)
    if report.get("status") == "partial":
        streak = _ROUND_SCOPED_PARTIAL_STREAK.get(key, (0.0, 0))[1] + 1
        _ROUND_SCOPED_PARTIAL_STREAK[key] = (monotonic(), streak)
    else:
        _ROUND_SCOPED_PARTIAL_STREAK.pop(key, None)
    if (
        report.get("status") == "partial"
        and kept is not None
        and kept[1].get("status") != "partial"
    ):
        # #964: a partial refresh (an overlay input timed out) never replaces the last complete report.
        logger.warning(
            "rounds: scoped refresh came back partial, keeping the complete entry strategy=%s window_days=%s "
            "entry_age_seconds=%.0f orphan_overlay=%s",
            key[0],
            key[1],
            monotonic() - kept[0],
            report.get("orphan_overlay"),
        )
        return "partial: kept the last complete entry"
    if (
        key not in _ROUND_SCOPED_CACHE
        and len(_ROUND_SCOPED_CACHE) >= _ROUND_SCOPED_CACHE_MAX_ENTRIES
    ):
        _ROUND_SCOPED_CACHE.pop(
            min(_ROUND_SCOPED_CACHE, key=lambda k: _ROUND_SCOPED_CACHE[k][0])
        )
    _ROUND_SCOPED_CACHE[key] = (monotonic(), report)
    return None


def _start_scoped_refresh(key: tuple[str, float]) -> asyncio.Task[None] | None:
    task = _ROUND_SCOPED_IN_FLIGHT.get(key)
    if task is None or task.done():
        if len(_ROUND_SCOPED_IN_FLIGHT) >= _ROUND_SCOPED_MAX_IN_FLIGHT:
            return None
        task = asyncio.create_task(_refresh_scoped_rounds(key))
        _ROUND_SCOPED_IN_FLIGHT[key] = task
        task.add_done_callback(
            lambda done, k=key: _ROUND_SCOPED_IN_FLIGHT.get(k) is done
            and _ROUND_SCOPED_IN_FLIGHT.pop(k, None)
        )
    return task


async def _scoped_rounds_cached(strategy_id: str, window_days: float) -> dict[str, Any]:
    key = (strategy_id, window_days)
    entry = _ROUND_SCOPED_CACHE.get(key)
    if entry is not None and monotonic() - entry[0] > _ROUND_SCOPED_MAX_AGE_SECONDS:
        logger.warning(
            "rounds: scoped entry too old to serve strategy=%s window_days=%s age_seconds=%.0f",
            strategy_id,
            window_days,
            monotonic() - entry[0],
        )
        _ROUND_SCOPED_CACHE.pop(key, None)
        _ROUND_SCOPED_PARTIAL_STREAK.pop(key, None)
        entry = None
    if entry is None:
        task = _start_scoped_refresh(key)
        if task is None:
            raise HTTPException(
                status_code=429,
                detail="rounds_compute_capacity",
                headers={"Retry-After": "30"},
            )
        await asyncio.wait({task}, timeout=_ROUND_SCOPED_COLD_WAIT_SECONDS)
        entry = _ROUND_SCOPED_CACHE.get(key)
        if entry is None:
            raise HTTPException(
                status_code=503,
                detail="report_warming",
                headers={"Retry-After": "15"},
            )
    age = monotonic() - entry[0]
    ttl = (
        _ROUND_SCOPED_PARTIAL_TTL_SECONDS
        if entry[1].get("status") == "partial"
        else _ROUND_SCOPED_CACHE_TTL_SECONDS
    )
    streak = _ROUND_SCOPED_PARTIAL_STREAK.get(key)
    retry_due = streak is None or monotonic() - streak[0] > _partial_retry_delay(
        streak[1]
    )
    if age > ttl and retry_due:
        _start_scoped_refresh(key)
    body = dict(entry[1])
    body["metadata"] = {
        **body.get("metadata", {}),
        "age_seconds": age,
        "stale": age > ttl,
    }
    if streak is not None and entry[1].get("status") != "partial":
        body["metadata"]["last_refresh"] = "partial_dropped"
    return body


async def warm_scoped_rounds(strategy_ids: list[str]) -> int:
    """Start-up warm-up (#953): fill the cache for every given strategy, one compute at a time.

    Returns how many were warmed. It runs as a background task, so readiness never waits for it.
    """
    warmed = 0
    failed: list[str] = []
    started = monotonic()
    total = (
        len(strategy_ids) * _ROUND_SCOPED_WARM_PER_STRATEGY_SECONDS
        + _ROUND_SCOPED_WARM_MARGIN_SECONDS
    )
    for strategy_id in strategy_ids:
        key = (strategy_id, _ROUND_SCOPED_WARM_WINDOW_DAYS)
        left = min(
            _ROUND_SCOPED_WARM_PER_STRATEGY_SECONDS, total - (monotonic() - started)
        )
        task = _start_scoped_refresh(key) if left > 0 else None
        if task is None:
            failed.append(f"{strategy_id} (not started)")
            continue
        done, _ = await asyncio.wait({task}, timeout=left)
        if not done:
            failed.append(f"{strategy_id} (TimeoutError: not done in {left:.0f}s)")
        elif task.cancelled():
            failed.append(f"{strategy_id} (cancelled)")
        elif task.result() is not None:
            failed.append(f"{strategy_id} ({task.result()})")
        else:
            warmed += 1
    logger.info(
        "rounds: scoped warm-up done warmed=%s of %s seconds=%.1f bound=%.0f failed=%s",
        warmed,
        len(strategy_ids),
        monotonic() - started,
        total,
        failed or "none",
    )
    return warmed


@router.get("/rounds/orphaned")
async def get_orphaned_rounds(
    strategy_id: str | None = Query(None),
    window_days: float = Query(30.0, gt=0, le=365),
) -> dict[str, Any]:
    """List read-only orphan and ledger-closed lots from the complete fill replay."""
    report = await compute_closed_rounds(
        api_module.db_manager, strategy_id, window_days
    )
    lots = []
    for owner, strategy in report["strategies"].items():
        for symbol, symbol_legs in strategy.get("legs", {}).items():
            for leg, data in symbol_legs.items():
                for lot in data.get("orphaned", []):
                    lots.append(
                        {"strategy_id": owner, "symbol": symbol, "leg": leg, **lot}
                    )
                for lot in data.get("ledger_closed", []):
                    lots.append(
                        {"strategy_id": owner, "symbol": symbol, "leg": leg, **lot}
                    )
    return {
        "lots": lots,
        "metadata": report.get("metadata", {}),
        "orphan_overlay": report.get("orphan_overlay"),
    }


@router.get("/volume")
async def get_volume(
    pair: str = Query(..., description="Trading pair symbol"),
    period: str = Query(..., description="Data period (e.g., '1h', '1d')"),
    window: str = Query("24h", description="Time window for calculation"),
) -> MetricResponse:
    """
    Get volume metrics for a trading pair.

    Includes total volume, moving averages, delta, and spikes.
    """
    if not api_module.db_manager or not api_module.db_manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        collection = f"analytics_{pair}_volume"
        results = await api_module.db_manager.mongodb_adapter.query_latest(
            collection, symbol=pair, limit=10
        )

        values = [
            {
                "timestamp": (
                    r.get("metadata", {})
                    .get("computed_at", datetime.now(UTC))
                    .isoformat()
                    if isinstance(r.get("metadata", {}).get("computed_at"), datetime)
                    else str(r.get("metadata", {}).get("computed_at", ""))
                ),
                "total_volume": str(r.get("total_volume", "0")),
                "volume_sma": str(r.get("volume_sma", "0")),
                "volume_ema": str(r.get("volume_ema", "0")),
                "volume_delta": str(r.get("volume_delta", "0")),
                "volume_spike_ratio": str(r.get("volume_spike_ratio", "1.0")),
            }
            for r in results
        ]

        return MetricResponse(
            pair=pair,
            period=period,
            metric="volume",
            method="aggregation",
            window=window,
            values=values,
            metadata={
                "data_completeness": 100.0,
                "last_updated": datetime.now(UTC).isoformat(),
                "collection": collection,
                "records_returned": len(values),
            },
        )

    except Exception as e:
        logger.error(f"Error fetching volume metrics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/spread")
async def get_spread(
    pair: str = Query(..., description="Trading pair symbol"),
) -> dict:
    """
    Get spread and liquidity metrics for a trading pair.

    Includes bid-ask spread, market depth, and liquidity ratio.
    """
    if not api_module.db_manager or not api_module.db_manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        collection = f"analytics_{pair}_spread"
        results = await api_module.db_manager.mongodb_adapter.query_latest(
            collection, symbol=pair, limit=1
        )

        if not results:
            return {
                "pair": pair,
                "metric": "spread",
                "data": None,
                "metadata": {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "source": "mongodb",
                    "message": "No spread data available",
                },
            }

        r = results[0]

        return {
            "pair": pair,
            "metric": "spread",
            "data": {
                "bid_ask_spread": str(r.get("bid_ask_spread", "0")),
                "spread_percentage": str(r.get("spread_percentage", "0")),
                "market_depth_bid": str(r.get("market_depth_bid", "0")),
                "market_depth_ask": str(r.get("market_depth_ask", "0")),
                "liquidity_ratio": str(r.get("liquidity_ratio", "0")),
                "slippage_estimate": (
                    str(r.get("slippage_estimate"))
                    if r.get("slippage_estimate")
                    else None
                ),
            },
            "metadata": {
                "timestamp": (
                    r.get("metadata", {})
                    .get("computed_at", datetime.now(UTC))
                    .isoformat()
                    if isinstance(r.get("metadata", {}).get("computed_at"), datetime)
                    else str(r.get("metadata", {}).get("computed_at", ""))
                ),
                "source": "mongodb",
                "collection": collection,
            },
        }

    except Exception as e:
        logger.error(f"Error fetching spread metrics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/trend")
async def get_trend(
    pair: str = Query(..., description="Trading pair symbol"),
    period: str = Query(..., description="Data period (e.g., '1h', '1d')"),
    window: str = Query("20", description="Window size for moving averages"),
) -> MetricResponse:
    """
    Get trend and momentum indicators for a trading pair.

    Includes SMA, EMA, WMA, rate of change, and directional strength.
    """
    if not api_module.db_manager or not api_module.db_manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        collection = f"analytics_{pair}_trend"
        results = await api_module.db_manager.mongodb_adapter.query_latest(
            collection, symbol=pair, limit=10
        )

        values = [
            {
                "timestamp": (
                    r.get("metadata", {})
                    .get("computed_at", datetime.now(UTC))
                    .isoformat()
                    if isinstance(r.get("metadata", {}).get("computed_at"), datetime)
                    else str(r.get("metadata", {}).get("computed_at", ""))
                ),
                "sma": str(r.get("sma", "0")),
                "ema": str(r.get("ema", "0")),
                "wma": str(r.get("wma", "0")),
                "rate_of_change": str(r.get("rate_of_change", "0")),
                "directional_strength": str(r.get("directional_strength", "50")),
                "crossover_signal": r.get("crossover_signal"),
            }
            for r in results
        ]

        return MetricResponse(
            pair=pair,
            period=period,
            metric="trend",
            method="moving_averages",
            window=window,
            values=values,
            metadata={
                "data_completeness": 100.0,
                "last_updated": datetime.now(UTC).isoformat(),
                "collection": collection,
                "records_returned": len(values),
            },
        )

    except Exception as e:
        logger.error(f"Error fetching trend metrics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/correlation")
async def get_correlation(
    pairs: str = Query(..., description="Comma-separated list of trading pairs"),
    period: str = Query(..., description="Data period (e.g., '1h', '1d')"),
    window: str = Query("30d", description="Time window for correlation"),
) -> dict:
    """
    Get correlation matrix for multiple trading pairs.

    Returns pairwise correlation coefficients.
    """
    if not api_module.db_manager or not api_module.db_manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        pair_list = [p.strip() for p in pairs.split(",")]

        # Query correlation matrix
        collection = "analytics_correlation_matrix"
        results = await api_module.db_manager.mongodb_adapter.query_latest(
            collection, limit=1
        )

        if results and results[0].get("matrix"):
            correlation_matrix = results[0].get("matrix")
        else:
            correlation_matrix = {}

        return {
            "pairs": pair_list,
            "period": period,
            "metric": "correlation",
            "method": "pearson",
            "window": window,
            "correlation_matrix": correlation_matrix,
            "metadata": {
                "data_completeness": 100.0,
                "last_updated": datetime.now(UTC).isoformat(),
                "collection": collection,
            },
        }

    except Exception as e:
        logger.error(f"Error fetching correlation: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/deviation")
async def get_deviation(
    pair: str = Query(..., description="Trading pair symbol"),
    period: str = Query(..., description="Data period (e.g., '1h', '1d')"),
) -> dict:
    """
    Get deviation and statistical metrics for a trading pair.

    Includes Bollinger Bands, Z-Score, autocorrelation.
    """
    if not api_module.db_manager or not api_module.db_manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        collection = f"analytics_{pair}_deviation"
        results = await api_module.db_manager.mongodb_adapter.query_latest(
            collection, symbol=pair, limit=1
        )

        if not results:
            raise HTTPException(
                status_code=404, detail=f"No deviation data available for {pair}"
            )

        r = results[0]

        return {
            "pair": pair,
            "metric": "deviation",
            "data": {
                "standard_deviation": str(r.get("standard_deviation", "0")),
                "variance": str(r.get("variance", "0")),
                "z_score": str(r.get("z_score", "0")),
                "bollinger_upper": str(r.get("bollinger_upper", "0")),
                "bollinger_lower": str(r.get("bollinger_lower", "0")),
                "price_range_index": str(r.get("price_range_index", "0")),
                "autocorrelation": (
                    str(r.get("autocorrelation")) if r.get("autocorrelation") else None
                ),
            },
            "metadata": {
                "timestamp": (
                    r.get("metadata", {})
                    .get("computed_at", datetime.now(UTC))
                    .isoformat()
                    if isinstance(r.get("metadata", {}).get("computed_at"), datetime)
                    else str(r.get("metadata", {}).get("computed_at", ""))
                ),
                "collection": collection,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching deviation metrics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/seasonality")
async def get_seasonality(
    pair: str = Query(..., description="Trading pair symbol"),
    period: str = Query(..., description="Data period (e.g., '1h', '1d')"),
) -> dict:
    """
    Get seasonality and cyclical patterns for a trading pair.

    Includes hourly/daily patterns, Fourier analysis, entropy.
    """
    if not api_module.db_manager or not api_module.db_manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        collection = f"analytics_{pair}_seasonality"
        results = await api_module.db_manager.mongodb_adapter.query_latest(
            collection, symbol=pair, limit=1
        )

        if not results:
            raise HTTPException(
                status_code=404, detail=f"No seasonality data available for {pair}"
            )

        r = results[0]

        return {
            "pair": pair,
            "metric": "seasonality",
            "data": {
                "hourly_pattern": {
                    k: str(v) for k, v in r.get("hourly_pattern", {}).items()
                },
                "daily_pattern": {
                    k: str(v) for k, v in r.get("daily_pattern", {}).items()
                },
                "seasonal_deviation": str(r.get("seasonal_deviation", "0")),
                "entropy_index": str(r.get("entropy_index", "0")),
                "dominant_cycle": r.get("dominant_cycle"),
            },
            "metadata": {
                "timestamp": (
                    r.get("metadata", {})
                    .get("computed_at", datetime.now(UTC))
                    .isoformat()
                    if isinstance(r.get("metadata", {}).get("computed_at"), datetime)
                    else str(r.get("metadata", {}).get("computed_at", ""))
                ),
                "collection": collection,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching seasonality metrics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/regime")
async def get_regime(
    pair: str = Query(..., description="Trading pair symbol"),
    period: str = Query("1h", description="Data period (e.g., '1h', '1d')"),
) -> dict:
    """
    Get market regime classification for a trading pair.

    Query params:
      - pair: trading pair symbol (e.g. "BTCUSDT")
      - period: data period hint (e.g. "1h", "1d") — stored in the analytics collection name

    Response shape (200 OK):
      {pair, metric="regime", data: {regime, volatility_level, volume_level,
       trend_direction, confidence, inputs} | null, metadata: {timestamp, collection}}
    ``inputs`` (null for observations stored before it existed): annualized_volatility, volume_spike_ratio,
    rate_of_change, thresholds, clarity {volatility, volume}, confidence_basis, held_observations, held_since.

    When no regime has been computed yet for the pair, `data` is null and the
    status is still 200. Callers must treat null `data` as "regime unknown" —
    NOT as a wiring error. A 404 from this endpoint always means the route
    itself is missing, never that data is absent.

    503 → MongoDB adapter unavailable.
    500 → Unexpected server error.
    """
    if not api_module.db_manager or not api_module.db_manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        collection = f"analytics_{pair}_regime"
        results = await api_module.db_manager.mongodb_adapter.query_latest(
            collection, symbol=pair, limit=1
        )

        if not results:
            return {
                "pair": pair,
                "metric": "regime",
                "data": None,
                "metadata": {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "collection": collection,
                },
            }

        r = results[0]

        return {
            "pair": pair,
            "metric": "regime",
            "data": {
                "regime": r.get("regime", "unknown"),
                "volatility_level": r.get("volatility_level", "unknown"),
                "volume_level": r.get("volume_level", "unknown"),
                "trend_direction": r.get("trend_direction", "neutral"),
                "confidence": str(r.get("confidence", "0.5")),
                # Classifier inputs (petrosa-data-manager#534): raw volatility and volume ratios, thresholds,
                # clarity per input and how long the regime has held. None for observations stored before it.
                "inputs": r.get("inputs"),
            },
            "metadata": {
                "timestamp": (
                    r.get("metadata", {})
                    .get("computed_at", datetime.now(UTC))
                    .isoformat()
                    if isinstance(r.get("metadata", {}).get("computed_at"), datetime)
                    else str(r.get("metadata", {}).get("computed_at", ""))
                ),
                "collection": collection,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching regime: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/market-overview")
async def market_overview(
    pairs: str = Query(
        "BTCUSDT,ETHUSDT", description="Comma-separated list of trading pairs"
    ),
    limit: int = Query(
        10,
        ge=1,
        le=100,
        description="Maximum number of pairs to return (default: 10, max: 100)",
    ),
    offset: int = Query(0, ge=0, description="Pagination offset (default: 0)"),
    sort_by: str = Query(
        "symbol", description="Sort by field (symbol, volatility, volume, trend)"
    ),
    sort_order: str = Query("asc", description="Sort order (asc, desc)"),
) -> dict:
    """
    Get comprehensive market overview for multiple pairs with pagination.

    Returns volatility, volume, trend, and regime for each pair.
    Supports pagination and sorting for efficient data retrieval.
    """
    if not api_module.db_manager or not api_module.db_manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        pair_list = [p.strip() for p in pairs.split(",")]

        # Apply pagination to pair list
        total_pairs = len(pair_list)
        paginated_pair_list = pair_list[offset : offset + limit]

        overview = {}

        for pair in paginated_pair_list:
            try:
                # Get latest metrics for each type
                vol_data = await api_module.db_manager.mongodb_adapter.query_latest(
                    f"analytics_{pair}_volatility", symbol=pair, limit=1
                )
                volume_data = await api_module.db_manager.mongodb_adapter.query_latest(
                    f"analytics_{pair}_volume", symbol=pair, limit=1
                )
                trend_data = await api_module.db_manager.mongodb_adapter.query_latest(
                    f"analytics_{pair}_trend", symbol=pair, limit=1
                )
                regime_data = await api_module.db_manager.mongodb_adapter.query_latest(
                    f"analytics_{pair}_regime", symbol=pair, limit=1
                )

                overview[pair] = {
                    "volatility": {
                        "annualized": (
                            str(vol_data[0].get("annualized_volatility", "0"))
                            if vol_data
                            else "0"
                        ),
                    },
                    "volume": {
                        "spike_ratio": (
                            str(volume_data[0].get("volume_spike_ratio", "1.0"))
                            if volume_data
                            else "1.0"
                        ),
                    },
                    "trend": {
                        "direction": (
                            trend_data[0].get("crossover_signal", "neutral")
                            if trend_data
                            else "neutral"
                        ),
                        "roc": str(trend_data[0].get("rate_of_change", "0"))
                        if trend_data
                        else "0",
                    },
                    "regime": {
                        "classification": (
                            regime_data[0].get("regime", "unknown")
                            if regime_data
                            else "unknown"
                        ),
                        "confidence": (
                            str(regime_data[0].get("confidence", "0"))
                            if regime_data
                            else "0"
                        ),
                    },
                }

            except Exception as e:
                logger.warning(f"Error getting overview for {pair}: {e}")
                overview[pair] = None

        # Apply sorting if requested
        if sort_by != "symbol":
            try:
                # Convert overview dict to list of tuples for sorting
                overview_list = list(overview.items())
                if sort_by == "volatility":
                    overview_list.sort(
                        key=lambda x: (
                            float(x[1]["volatility"]["annualized"]) if x[1] else 0
                        ),
                        reverse=(sort_order == "desc"),
                    )
                elif sort_by == "volume":
                    overview_list.sort(
                        key=lambda x: (
                            float(x[1]["volume"]["spike_ratio"]) if x[1] else 0
                        ),
                        reverse=(sort_order == "desc"),
                    )
                elif sort_by == "trend":
                    overview_list.sort(
                        key=lambda x: float(x[1]["trend"]["roc"]) if x[1] else 0,
                        reverse=(sort_order == "desc"),
                    )
                overview = dict(overview_list)
            except (KeyError, ValueError, TypeError) as e:
                logger.warning(f"Could not sort by {sort_by}: {e}")

        return {
            "overview": overview,
            "pagination": {
                "total": total_pairs,
                "limit": limit,
                "offset": offset,
                "page": (offset // limit) + 1,
                "pages": (total_pairs + limit - 1) // limit if limit > 0 else 0,
                "has_next": offset + limit < total_pairs,
                "has_previous": offset > 0,
            },
            "sort": {
                "by": sort_by,
                "order": sort_order,
            },
            "timestamp": datetime.now(UTC).isoformat(),
            "pairs_requested": len(paginated_pair_list),
            "pairs_available": len([v for v in overview.values() if v is not None]),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating market overview: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
