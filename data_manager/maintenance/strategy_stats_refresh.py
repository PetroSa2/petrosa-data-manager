"""Leader-only refresh of the exchange-truth strategy stats (petrosa-data-manager#842).

Every ``REFRESH_INTERVAL_SECONDS`` (15 min) the leader pod recomputes the 30-day exchange ground truth
(:func:`compute_ground_truth`, petrosa-data-manager#844), turns it into per-strategy stats with rule A
(:func:`build_strategy_stats`) and stores one snapshot. The API serves the latest snapshot; nothing here changes
what CIO sees until the ``strategy_stats_source`` switch says ``ground_truth``.

Exchange weight: the reads go through tradeengine's history routes, which admit them under their own guard of
10 % of the account's per-minute weight (PetroSa2/petrosa-tradeengine#833), so trading's 90 % is never used by
this job. The client paces the reads below that guard (petrosa-data-manager#1116): with 10 symbols a run makes
about 100 calls and takes about 2.5 min, inside ``RUN_BUDGET_SECONDS``.

Leadership follows the candle warm-up pattern (petrosa-data-manager#848/#849): the loop never exits on
leadership; a follower waits and re-checks every lease heartbeat, and ``on_active`` reports the state to the
``startup_component_up`` gauge. A cancel always propagates.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from prometheus_client import Counter, Gauge

import constants
from data_manager.observability_metrics import STRATEGY_PNL
from data_manager.services.strategy_stats_exchange import (
    RULE,
    allocate_strategy_funding,
    allocate_unrealized,
    build_strategy_stats,
    compact_episodes,
)
from data_manager.services.strategy_stats_snapshot_store import (
    REFRESH_INTERVAL_SECONDS,
    StrategyStatsSnapshotStore,
)

logger = logging.getLogger(__name__)

WINDOW_DAYS = 30.0
#: How often a follower re-checks leadership when the election manager gives no heartbeat interval.
LEADER_POLL_FALLBACK_SECONDS = 30.0
#: Labelled fallback: delay after startup before the first run, so warm-up finishes first.
INITIAL_DELAY_SECONDS = float(
    os.getenv("STRATEGY_STATS_REFRESH_INITIAL_DELAY_SECONDS", "120")
)
#: Labelled fallback: wait after a failed run before trying again.
ERROR_BACKOFF_SECONDS = float(
    os.getenv("STRATEGY_STATS_REFRESH_ERROR_BACKOFF_SECONDS", "300")
)
#: Policy ceiling for one run (the ground-truth route's time budget for 30 days is ~218 s).
RUN_BUDGET_SECONDS = float(
    os.getenv("STRATEGY_STATS_REFRESH_RUN_BUDGET_SECONDS", "600")
)

#: Labelled fallback: the ledger read is one small grouped query over at most 31 days.
INCOME_READ_TIMEOUT_SECONDS = 30.0

strategy_stats_refresh_total = Counter(
    "data_manager_strategy_stats_refresh_total",
    "Exchange-truth strategy stats refresh runs by result",
    ["result"],
)
strategy_stats_refresh_last_success = Gauge(
    "data_manager_strategy_stats_refresh_last_success_timestamp_seconds",
    "Unix time of the last stored exchange-truth stats snapshot",
)
strategy_stats_refresh_seconds = Gauge(
    "data_manager_strategy_stats_refresh_last_seconds",
    "Duration of the last exchange-truth stats refresh run in seconds",
)


def _enabled() -> bool:
    return os.getenv("ENABLE_STRATEGY_STATS_REFRESH", "true").strip().lower() in {
        "1",
        "true",
        "yes",
    }


async def _read_income_daily(
    db_manager: Any, window: Any
) -> dict[str, dict[str, Any]] | None:
    """Exchange income per UTC day from the stored MySQL ledger, for the snapshot window (#967).

    Runs in the refresh job, never in a request. It reads the ledger rows the income-history job already
    stored, so it adds no exchange call. None when the ledger is unreadable: the report then says so.
    """
    from data_manager.db.repositories.ledger_repository import LedgerRepository
    from data_manager.services.strategy_stats_exchange import _as_utc

    start, end = (
        _as_utc((window or {}).get("start")),
        _as_utc((window or {}).get("end")),
    )
    mysql = getattr(db_manager, "mysql_adapter", None)
    if start is None or end is None or mysql is None:
        return None
    try:
        days = await asyncio.wait_for(
            asyncio.to_thread(
                LedgerRepository(mysql, None).income_by_day, start.date(), end.date()
            ),
            INCOME_READ_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # the ledger check is additive: never fail the refresh
        logger.warning(
            "strategy_stats_refresh: income ledger read failed: %s", type(exc).__name__
        )
        return None
    return days if isinstance(days, dict) else None


async def _read_ledger(db_manager: Any, method: str, *args: Any) -> Any | None:
    """One bounded read of an already stored ledger table (#994); None when unreadable, never fails the run."""
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    mysql = getattr(db_manager, "mysql_adapter", None)
    if mysql is None:
        return None
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(getattr(LedgerRepository(mysql, None), method), *args),
            INCOME_READ_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning(
            "strategy_stats_refresh: ledger read %s failed: %s",
            method,
            type(exc).__name__,
        )
        return None


async def _funding_and_unrealized(
    db_manager: Any, ground_truth: dict[str, Any], window: Any
) -> tuple[dict[str, Any] | None, list[str], dict[str, Any] | None]:
    """Per-strategy funding by UTC day, the days the ledger has, and the per-strategy unrealized P&L (#994)."""
    from data_manager.services.strategy_stats_exchange import _as_utc

    start, end = (
        _as_utc((window or {}).get("start")),
        _as_utc((window or {}).get("end")),
    )
    funding_daily = None
    days: list[str] = []
    if start is not None and end is not None:
        read = await _read_ledger(
            db_manager, "funding_by_symbol_day", start.date(), end.date()
        )
        if read is not None:
            try:
                funding_daily = allocate_strategy_funding(ground_truth, read[0])
                days = sorted(d.isoformat() for d in read[1])
            except Exception as exc:  # additive values: never fail the refresh
                logger.warning(
                    "strategy_stats_refresh: funding allocation failed: %s",
                    type(exc).__name__,
                )
    positions = await _read_ledger(db_manager, "latest_positions_unrealized")
    try:
        unrealized = allocate_unrealized(
            ground_truth, positions, now_ms=time.time() * 1000.0
        )
    except Exception as exc:
        unrealized = None
        logger.warning(
            "strategy_stats_refresh: unrealized allocation failed: %s",
            type(exc).__name__,
        )
    return funding_daily, days, unrealized


class StrategyStatsRefresh:
    def __init__(
        self,
        db_manager: Any,
        leader_election: Any = None,
        on_active: Callable[[bool], None] | None = None,
        compute: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        store: StrategyStatsSnapshotStore | None = None,
    ) -> None:
        self.db_manager = db_manager
        self.leader_election = leader_election
        self.on_active = on_active
        self._compute = compute
        self._store = store
        self.running = False
        self.active = False

    # -- leadership (the candle warm-up pattern) ---------------------------------------------------
    def _is_leader(self) -> bool:
        if not constants.ENABLE_LEADER_ELECTION:
            return True
        if not self.leader_election:
            return False  # fail-closed: election enabled but unavailable
        return bool(self.leader_election.is_leader)

    def _leader_poll_seconds(self) -> float:
        interval = getattr(self.leader_election, "heartbeat_interval", None)
        if isinstance(interval, int | float) and interval > 0:
            return float(interval)
        return LEADER_POLL_FALLBACK_SECONDS

    def _report_active(self, active: bool) -> None:
        if self.on_active is not None:
            try:
                self.on_active(active)
            except Exception as exc:  # a gauge callback must never stop the loop
                logger.error("strategy_stats_refresh: on_active failed: %s", exc)

    def _set_active(self, active: bool) -> None:
        if active == self.active:
            return
        self.active = active
        logger.info(
            "strategy_stats_refresh: %s",
            "leader; refreshing"
            if active
            else "not the leader; waiting for leadership",
        )
        self._report_active(active)

    async def _sleep_while_leader(self, seconds: float, poll: float) -> bool:
        remaining = seconds
        while self.running and remaining > 0:
            chunk = min(remaining, poll)
            try:
                await asyncio.sleep(chunk)
            except asyncio.CancelledError:
                self._set_active(False)
                raise
            remaining -= chunk
            if not self._is_leader():
                self._set_active(False)
                return self.running
        return self.running

    # -- one run -----------------------------------------------------------------------------------
    async def run_once(self) -> dict[str, Any]:
        """Compute, transform and store one snapshot; returns it."""
        from data_manager.services.exchange_ground_truth_inputs import (
            compute_ground_truth,
        )

        compute = self._compute or compute_ground_truth
        store = self._store or StrategyStatsSnapshotStore(
            self.db_manager.mongodb_adapter
        )
        started = time.monotonic()
        async with asyncio.timeout(RUN_BUDGET_SECONDS):
            ground_truth = await compute(self.db_manager, WINDOW_DAYS)
        metadata = ground_truth.get("metadata") or {}
        funding_daily, funding_days, unrealized = await _funding_and_unrealized(
            self.db_manager, ground_truth, metadata.get("window")
        )
        strategies = build_strategy_stats(
            ground_truth,
            window_days=WINDOW_DAYS,
            funding_daily=funding_daily,
            unrealized=unrealized,
        )
        duration = time.monotonic() - started
        income_daily = await _read_income_daily(self.db_manager, metadata.get("window"))
        snapshot = {
            "computed_at": datetime.now(UTC),
            "window_days": WINDOW_DAYS,
            "window": metadata.get("window"),
            "rule": RULE,
            "strategies": strategies,
            "reconciliation": ground_truth.get("reconciliation"),
            "unmatched_headline": ground_truth.get("unmatched_headline"),
            "episodes_compact": compact_episodes(ground_truth),
            "income_daily": income_daily,
            "funding_daily": funding_daily,
            "funding_days": funding_days,
            "unrealized": unrealized,
            "source": metadata.get("source"),
            # Additive (#962): "last_good" means the position rows are a retained copy that is this old.
            "position_rows_source": metadata.get("position_rows_source", "fresh"),
            "position_rows_age_seconds": metadata.get("position_rows_age_seconds", 0.0),
            "duration_seconds": duration,
        }
        await store.save(snapshot)
        for strategy, entry in strategies.items():
            value = (entry.get("performance") or {}).get("net_pnl")
            if value is not None:
                STRATEGY_PNL.set(float(value), {"strategy_id": strategy})
        strategy_stats_refresh_seconds.set(duration)
        strategy_stats_refresh_last_success.set(time.time())
        logger.info(
            "strategy_stats_refresh: stored %d strategies in %.1f s (episodes=%s, gap=%s)",
            len(strategies),
            duration,
            (ground_truth.get("unmatched_headline") or {}).get("episodes"),
            (ground_truth.get("reconciliation") or {}).get("gap"),
        )
        return snapshot

    # -- the loop ----------------------------------------------------------------------------------
    async def start(self) -> None:
        if not _enabled():
            logger.info(
                "strategy_stats_refresh: disabled (ENABLE_STRATEGY_STATS_REFRESH=false)"
            )
            return
        poll = self._leader_poll_seconds()
        self.running = True
        self._report_active(False)  # a follower reads 0, not "no series"
        try:
            await asyncio.sleep(INITIAL_DELAY_SECONDS)
            while self.running:
                if not self._is_leader():
                    self._set_active(False)
                    await asyncio.sleep(poll)
                    continue
                self._set_active(True)
                try:
                    await self.run_once()
                    strategy_stats_refresh_total.labels(result="success").inc()
                    sleep_for = REFRESH_INTERVAL_SECONDS
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    strategy_stats_refresh_total.labels(result="failure").inc()
                    logger.error(
                        "strategy_stats_refresh: run failed: %s: %s",
                        type(exc).__name__,
                        exc,
                    )
                    sleep_for = ERROR_BACKOFF_SECONDS
                if not await self._sleep_while_leader(sleep_for, poll):
                    break
        finally:
            self.running = False
            self._set_active(False)
            logger.info("strategy_stats_refresh: stopped")

    async def stop(self) -> None:
        self.running = False
