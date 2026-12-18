"""Per-strategy realized performance report."""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query

import constants
import data_manager.api.app as api_module
from data_manager.models.execution_event import KNOWN_EVENT_TYPES
from data_manager.services import strategy_stats_source
from data_manager.services.strategy_performance import (
    build_strategy_performance,
    closed_rounds_of,
    count_closed_rounds,
)
from data_manager.services.strategy_stats_exchange import (
    WindowNotServed,
    strategy_pnl_report,
)
from data_manager.services.strategy_stats_snapshot_store import (
    StrategyStatsSnapshotStore,
    is_stale,
)

router = APIRouter()
logger = logging.getLogger(__name__)
# The snapshot document carries episodes_compact (#967), so its read is slower than 1 s while the event loop lags
# (EVENT_LOOP_LAG 0.5-10 s in the pod logs): ~35 timeouts per 2 h on both pods (#993).
_SNAPSHOT_READ_TIMEOUT_SECONDS = 3.0
# The snapshot is rewritten every 15 min, so a read at most this often per pod is enough.
_SNAPSHOT_CACHE_SECONDS = 30.0
# Last snapshot read OK, served when a read fails. shortcut: per-process, one entry.
_last_snapshot: dict[str, Any] | None = None
_last_snapshot_read_at: float | None = None


async def _window_fills(
    mongodb: Any, mysql: Any, start: datetime, end: datetime, budget: float
) -> list[dict[str, Any]]:
    """The window's fills read the way ``compute_closed_rounds`` reads them: the MySQL copy of [start, end] plus
    the Mongo documents not copied yet, at most ``_ROUND_MAX_FILLS`` (#820). Bounded by the window and the cap."""
    from data_manager.api.routes.analysis import (
        _ROUND_MAX_FILLS,
        ROUND_BOOK_PROJECTION,
        _analytics_database,
        _merge_round_fills,
        _read_round_fills_mysql,
        _run_bounded_heavy,
        _shape_round_fills,
    )
    from data_manager.services.round_book import FILL_EVENT_TYPES

    events = sorted(FILL_EVENT_TYPES)
    query: dict[str, Any] = {
        "event_type": {"$in": events},
        "timestamp": {"$gte": start, "$lte": end},
    }
    async with asyncio.timeout(budget):
        if mysql is None:
            collection = _analytics_database(mongodb)["execution_events"]
            found: list[dict[str, Any]] = await (
                collection.find(query, projection=ROUND_BOOK_PROJECTION)
                .sort("timestamp", 1)
                .to_list(length=_ROUND_MAX_FILLS)
            )
            return found
        raw = await asyncio.to_thread(
            _read_round_fills_mysql, mysql, events, start, end, None, _ROUND_MAX_FILLS
        )
        rows: list[dict[str, Any]] = await _run_bounded_heavy(
            _shape_round_fills, raw, timeout_seconds=budget
        )
        if mongodb is None:
            return rows
        collection = _analytics_database(mongodb)["execution_events"]
        uncopied = await (
            collection.find(
                {**query, "mysql_copied_at": {"$exists": False}},
                projection=ROUND_BOOK_PROJECTION,
            )
            .sort("timestamp", 1)
            .to_list(length=_ROUND_MAX_FILLS)
        )
        return _merge_round_fills(rows, uncopied, _ROUND_MAX_FILLS)


async def _round_counts(
    mongodb: Any,
    start: datetime,
    end: datetime,
    *,
    budget: float | None = None,
) -> dict[str, tuple[int, int]]:
    """Closed rounds per strategy in [start, end) from the round book CIO reads (#820).

    Same inputs as ``compute_closed_rounds``: the fills and, when MySQL is there, the exchange history for the
    synthetic exits (a failed history read is logged and skipped, as CIO does). The replay sees only the fills
    inside the window, as CIO's does, and runs on the analytics worker. Without ``budget`` the fills come from
    the shared cached reader under the analytics timeout; with it (the background count of the ground-truth
    path) from a read of the window only, and every step gets ``budget`` seconds.
    """
    from data_manager.api.routes.analysis import (
        _load_execution_events,
        _run_bounded_heavy,
    )
    from data_manager.services.historic_analytics import get_mysql_adapter

    mysql = get_mysql_adapter(api_module.db_manager)
    if budget is None:
        fills, _ = await _load_execution_events(mongodb)
    else:
        fills = await _window_fills(mongodb, mysql, start, end, budget)
    history: dict[str, Any] | None = None
    history_failed = False
    if mysql is not None and mongodb is not None:
        from data_manager.db.repositories.ledger_repository import LedgerRepository

        try:
            _, history = await _run_bounded_heavy(
                LedgerRepository(mysql, mongodb).round_exchange_history_with_version,
                timeout_seconds=budget,
            )
        except Exception as exc:
            history_failed = True
            logger.warning(
                "strategy performance: exchange history unavailable: %s", exc
            )
    rounds = await _run_bounded_heavy(
        functools.partial(closed_rounds_of, start=start, end=end),
        fills,
        history,
        timeout_seconds=budget,
    )
    return count_closed_rounds(rounds, start=start, end=end)


# The windowed replay (read 10-40 s live) is far slower than the snapshot read this route needs to stay under 2 s.
# The route waits this long for it; the replay keeps running in the background and fills the cache.
_COUNTS_BUDGET_SECONDS = (
    60.0  # the whole background replay: read, history and replay together
)
_COUNTS_WAIT_SECONDS = 0.5
_COUNTS_FRESH_SECONDS = 300.0
# At most this many background replays at once, whatever windows callers ask for: the replay CPU all goes to the
# one-worker analytics executor and each replay holds up to 50k fills in memory (#1006). A new window past the
# cap starts nothing and is answered stale or ``episodes_fallback``.
_COUNTS_MAX_RUNNING = 1
# After a failed replay (MySQL down, budget spent) no new one starts for this long.
_COUNTS_FAILURE_BACKOFF_SECONDS = 45.0
# While no fresh result exists, a result whose window start and end are each within this many minutes of the
# request (and that is at most this old) is served as ``round_replay_window_stale``.
_COUNTS_STALE_MINUTES = 15
_COUNTS_STALE_SECONDS = 900.0
_COUNTS_CACHE_SIZE = 16
# shortcut: per process; key = window start and end in whole minutes. Upgrade to a refresh-job precompute when
# CIO polls for windows whose ends differ by more than the stale limit.
_counts_cache: dict[tuple[int, int], tuple[float, dict[str, tuple[int, int]]]] = {}
_counts_tasks: dict[tuple[int, int], asyncio.Task[None]] = {}
_counts_failed_at: float | None = None


async def _fill_counts(
    key: tuple[int, int], mongodb: Any, start: datetime, end: datetime
) -> None:
    global _counts_failed_at
    try:
        # One deadline for the whole replay. shortcut: a step already in a worker thread runs on after the
        # deadline (threads cannot be stopped); the cap frees, so at most one such leftover can overlap a new run.
        async with asyncio.timeout(_COUNTS_BUDGET_SECONDS):
            counts = await _round_counts(
                mongodb, start, end, budget=_COUNTS_BUDGET_SECONDS
            )
        _counts_cache[key] = (time.monotonic(), counts)
        for old in sorted(_counts_cache, key=lambda k: _counts_cache[k][0])[
            :-_COUNTS_CACHE_SIZE
        ]:
            del _counts_cache[old]
    except Exception as exc:
        _counts_failed_at = time.monotonic()
        logger.warning(
            "strategy performance: round replay failed: %s", type(exc).__name__
        )
    finally:
        _counts_tasks.pop(key, None)


def _may_start(key: tuple[int, int]) -> bool:
    if key in _counts_tasks or len(_counts_tasks) >= _COUNTS_MAX_RUNNING:
        return False
    return (
        _counts_failed_at is None
        or time.monotonic() - _counts_failed_at >= _COUNTS_FAILURE_BACKOFF_SECONDS
    )


async def _windowed_counts(
    mongodb: Any, start: datetime, end: datetime
) -> tuple[dict[str, tuple[int, int]], str, float, dict[str, int]] | None:
    """``(counts, source, age in seconds, shift)`` for the window, or None when no replay result is there.

    ``shift`` is how many minutes the counted window's start and end differ from the requested ones (counted
    minus requested): 0 and 0 for this window, each at most ``_COUNTS_STALE_MINUTES`` for a stale result.
    """
    key = (int(start.timestamp() // 60), int(end.timestamp() // 60))
    hit = _counts_cache.get(key)
    if hit is not None and time.monotonic() - hit[0] < _COUNTS_FRESH_SECONDS:
        return hit[1], "round_replay_window", time.monotonic() - hit[0], _NO_SHIFT
    if _may_start(key):
        _counts_tasks[key] = asyncio.create_task(_fill_counts(key, mongodb, start, end))
    task = _counts_tasks.get(key)
    if task is not None:
        done, _ = await asyncio.wait({task}, timeout=_COUNTS_WAIT_SECONDS)
        hit = _counts_cache.get(key)
        if done and hit is not None:
            return hit[1], "round_replay_window", time.monotonic() - hit[0], _NO_SHIFT
    stale = [
        (at, counts, k0 - key[0], k1 - key[1])
        for (k0, k1), (at, counts) in _counts_cache.items()
        if abs(k0 - key[0]) <= _COUNTS_STALE_MINUTES
        and abs(k1 - key[1]) <= _COUNTS_STALE_MINUTES
        and time.monotonic() - at <= _COUNTS_STALE_SECONDS
    ]
    if stale:
        at, counts, d0, d1 = max(stale, key=lambda item: item[0])
        return (
            counts,
            "round_replay_window_stale",
            time.monotonic() - at,
            {"from": d0, "to": d1},
        )
    return None


_NO_SHIFT = {"from": 0, "to": 0}


async def _apply_round_counts(
    report: dict[str, Any], mongodb: Any, start: datetime, end: datetime
) -> None:
    """Set each row's ``trade_count`` from the round replay CIO uses, so both agree by construction (#820).

    Only ``trade_count`` changes: P&L, fees, win rate, payoff, expectancy and the ledger tie-out stay those of the
    ground-truth episodes. A snapshot-mode report (no window) is left alone. ``trade_count_source`` says where the
    count came from: the replay of this window, ``round_replay_window_stale`` (a replay of another window whose
    start and end are each up to 15 min away; ``trade_count_window_shift_minutes`` says by how much, counted minus
    requested, and ``trade_count_age_seconds`` how old it is), or ``episodes_fallback`` (the episode count) while
    no replay result is there. shortcut: a strategy CIO counts but the episodes do not know has no row, so it is not added.
    """
    if report.get("window_mode") != "requested":
        return
    served = report.get("window_served") or {}
    start = datetime.fromisoformat(served.get("from") or start.isoformat())
    end = datetime.fromisoformat(served.get("to") or end.isoformat())
    result = await _windowed_counts(mongodb, start, end)
    if result is None:
        report["trade_count_source"] = "episodes_fallback"
        return
    counts, source, age, shift = result
    for row in report.get("strategies") or []:
        row["trade_count"] = counts.get(str(row.get("strategy_id")), (0, 0))[0]
    report["trade_count_source"] = source
    report["trade_count_age_seconds"] = round(age, 1)
    report["trade_count_window_shift_minutes"] = dict(shift)


@router.get("/strategy/performance")
async def get_strategy_performance(
    from_: datetime = Query(
        ..., alias="from", description="Inclusive UTC window start"
    ),
    to: datetime = Query(..., description="Exclusive UTC window end"),
) -> dict[str, Any]:
    if from_ >= to:
        raise HTTPException(status_code=422, detail="from must be before to")
    if (
        await strategy_stats_source.get_source(api_module.db_manager)
        == strategy_stats_source.GROUND_TRUTH
    ):
        adapter = getattr(api_module.db_manager, "mongodb_adapter", None)
        global _last_snapshot, _last_snapshot_read_at
        snapshot = None
        snapshot_read = "ok"
        now = time.monotonic()
        if (
            _last_snapshot is not None
            and _last_snapshot_read_at is not None
            and now - _last_snapshot_read_at < _SNAPSHOT_CACHE_SECONDS
            and not is_stale(_last_snapshot)
        ):
            snapshot, snapshot_read = _last_snapshot, "cached"
        elif adapter is not None:
            try:
                async with asyncio.timeout(_SNAPSHOT_READ_TIMEOUT_SECONDS):
                    snapshot = await StrategyStatsSnapshotStore(adapter).latest()
                if snapshot:
                    _last_snapshot, _last_snapshot_read_at = snapshot, now
            except Exception as exc:
                logger.warning(
                    "strategy pnl snapshot read failed: %s (timeout=%.1fs, took=%.2fs)",
                    type(exc).__name__,
                    _SNAPSHOT_READ_TIMEOUT_SECONDS,
                    time.monotonic() - now,
                )
                if _last_snapshot is not None and not is_stale(_last_snapshot):
                    snapshot, snapshot_read = (
                        _last_snapshot,
                        "last_good_after_read_failure",
                    )
        if snapshot is None:
            raise HTTPException(
                status_code=503, detail="exchange-truth strategy snapshot unavailable"
            )
        try:
            report = strategy_pnl_report(
                snapshot, requested_from=from_, requested_to=to
            )
            await _apply_round_counts(report, adapter, from_, to)
            # No silent fallback: the caller sees when the read failed and an older snapshot was served.
            report["snapshot_read"] = snapshot_read
            report["snapshot_read_failed"] = (
                snapshot_read == "last_good_after_read_failure"
            )
            return report
        except WindowNotServed as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not api_module.db_manager:
        raise HTTPException(status_code=503, detail="Database not available")
    from data_manager.services.historic_analytics import get_mysql_adapter

    mysql = get_mysql_adapter(api_module.db_manager)
    mongodb = getattr(api_module.db_manager, "mongodb_adapter", None)
    if mongodb is None and mysql is None:
        raise HTTPException(status_code=503, detail="MongoDB not available")

    try:
        if mysql is not None:
            from data_manager.services.historic_analytics import read_execution_events

            rows, as_of = await asyncio.wait_for(
                asyncio.to_thread(
                    read_execution_events,
                    mysql,
                    start=from_,
                    end=to,
                    limit=50_000,
                    event_types=set(KNOWN_EVENT_TYPES),
                ),
                constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS,
            )
            strategy_ids = {
                str(row["strategy_id"]).strip()
                for row in rows
                if row.get("strategy_id")
            }
            from data_manager.services.historic_analytics import read_table

            strategy_rows = await asyncio.wait_for(
                asyncio.to_thread(read_table, mysql, "cio_decisions"),
                constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS,
            )
            strategy_ids.update(
                str(row["strategy_id"]).strip()
                for row in strategy_rows
                if row.get("strategy_id")
            )
            source = "execution_events_mysql"
        else:
            query = {
                "event_type": {"$in": sorted(KNOWN_EVENT_TYPES)},
                "timestamp": {"$gte": from_, "$lt": to},
            }
            cursor = mongodb.db["execution_events"].find(query).sort("timestamp", 1)
            rows = await cursor.to_list(length=50_000)
            as_of = None
            strategy_ids = {
                str(row["strategy_id"]).strip()
                for row in rows
                if row.get("strategy_id")
            }
            source = "execution_events"
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "status": "unavailable",
                "reason": "strategy performance source timed out",
                "source_errors": {"execution_events": "timeout"},
            },
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "status": "unavailable",
                "reason": "strategy performance source failed",
                "source_errors": {"execution_events": str(exc)},
            },
        ) from exc

    try:
        closed_rounds = await _round_counts(mongodb, from_, to)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "status": "unavailable",
                "reason": "strategy performance round book failed",
                "source_errors": {"round_book": str(exc) or type(exc).__name__},
            },
        ) from exc
    strategies = build_strategy_performance(
        rows,
        start=from_,
        end=to,
        strategy_ids=strategy_ids,
        closed_rounds=closed_rounds,
    )
    if not strategies:
        return {
            "status": "incomplete",
            "reason": "no usable strategy history or strategy catalog",
            "source_errors": {"execution_events": "no usable rows"},
            "strategies": [],
            "from": from_.isoformat(),
            "to": to.isoformat(),
            "generated_at": datetime.now(UTC).isoformat(),
            "source": source,
            "as_of": as_of,
        }
    for strategy in strategies:
        sample_size = int(strategy["trade_count"])
        strategy["sample_size"] = sample_size
        strategy["sample_status"] = "sampled" if sample_size else "zero_sample"
        strategy["uncertainty"] = {
            "status": "measured" if sample_size >= 2 else "insufficient_sample",
            "win_rate": None,
            "net_r_total": None,
        }
    return {
        "status": "complete",
        "strategies": strategies,
        "from": from_.isoformat(),
        "to": to.isoformat(),
        "generated_at": datetime.now(UTC).isoformat(),
        "source": source,
        "as_of": as_of,
    }
