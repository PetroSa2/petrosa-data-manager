"""
Audit scheduler for periodic data quality checks.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017

from petrosa_otel.evaluators import NatsVerdictPublisher
from prometheus_client import Counter, Gauge, Histogram

import constants
from data_manager.auditor.duplicate_detector import DuplicateDetector
from data_manager.auditor.evaluator import GapDetectorEvaluator
from data_manager.auditor.gap_detector import GapDetector
from data_manager.auditor.health_scorer import HealthScorer
from data_manager.auditor.streaming_gap_detector import StreamingGapDetector
from data_manager.db.database_manager import DatabaseManager
from data_manager.leader_election import LeaderElectionManager
from data_manager.services.backfill_queue import (
    BackfillRequestQueue,
    backfill_queue_flushed_total,
)
from data_manager.utils.time_utils import last_closed_candle_open

logger = logging.getLogger(__name__)

# Prometheus metrics
audit_cycle_duration = Histogram(
    "data_manager_audit_cycle_seconds",
    "Audit cycle duration in seconds",
)
audit_gaps_detected = Counter(
    "data_manager_audit_gaps_detected_total",
    "Gaps found by an audit that the audit before it had not found",
    ["symbol", "timeframe"],
)
audit_duplicates_detected = Counter(
    "data_manager_audit_duplicates_detected_total",
    "Total duplicates detected",
    ["symbol", "timeframe"],
)
audit_health_score = Gauge(
    "data_manager_audit_health_score",
    "Dataset health score (0-100)",
    ["symbol", "timeframe"],
)
audit_leader_status = Gauge(
    "data_manager_audit_leader_status",
    "Leader election status (1=leader, 0=follower)",
)
audit_backfills_triggered = Counter(
    "data_manager_audit_backfills_triggered_total",
    "Auto-triggered backfill jobs",
    ["symbol", "timeframe"],
)
streaming_detector_active = Gauge(
    "data_manager_streaming_detector_active",
    "Streaming gap detector active status (1=active, 0=inactive)",
)


def _new_gaps(gaps: list[Any], known: list[Any]) -> list[Any]:
    """Return the gaps that share no time with a gap of the previous audit.

    A lasting gap is found again by every audit until it leaves the window, and its
    edges move: the window slides, an outage goes on, or a backfill fills a part.
    """
    return [
        gap
        for gap in gaps
        if not any(
            gap.start_time < old.end_time and old.start_time < gap.end_time
            for old in known
        )
    ]


class AuditScheduler:
    """
    Schedules and orchestrates periodic data audits.

    Runs gap detection and health scoring for all symbols and timeframes.
    """

    def __init__(
        self,
        db_manager: DatabaseManager,
        leader_election: LeaderElectionManager | None = None,
        backfill_orchestrator=None,
        nats_client=None,
        backfill_queue: BackfillRequestQueue | None = None,
    ):
        """
        Initialize audit scheduler.

        Args:
            db_manager: Database manager instance
            leader_election: Leader election manager (optional)
            backfill_orchestrator: Backfill orchestrator for auto-backfill (optional)
            nats_client: Underlying nats.aio.client.Client used by the
                P2.1 evaluator framework to publish health verdicts on
                ``evaluator.data-manager.verdict``. When ``None`` the
                evaluator is still instantiated but no verdicts are
                published — useful for tests and local runs without a
                broker.
            backfill_queue: In-memory queue for backfill requests when the
                orchestrator is unavailable (petrosa-data-manager#320).
        """
        self.db_manager = db_manager
        self.backfill_queue = backfill_queue
        self.gap_detector = GapDetector(
            db_manager,
            backfill_orchestrator=backfill_orchestrator,
            backfill_queue=backfill_queue,
        )
        self.duplicate_detector = DuplicateDetector(db_manager)
        self.health_scorer = HealthScorer(db_manager)
        self.leader_election = leader_election
        self.backfill_orchestrator = backfill_orchestrator
        self.running = False
        self._stop_event = asyncio.Event()
        self.last_audit_time: datetime | None = None
        # Gaps of the previous audit by (symbol, timeframe), so that the counter
        # adds a gap once. A new leader starts empty and counts open gaps once.
        self._open_gaps: dict[tuple[str, str], list[Any]] = {}

        # P2.1 consumer (#634): wire the audit cycle into the shared
        # subsystem-evaluator framework. The publisher is optional so the
        # scheduler is still usable without a live NATS connection.
        publisher = (
            NatsVerdictPublisher(nats_client=nats_client)
            if nats_client is not None
            else None
        )
        self.evaluator: GapDetectorEvaluator = GapDetectorEvaluator(publisher=publisher)

        # Streaming gap detector (data-manager#322)
        self.streaming_detector: StreamingGapDetector | None = None
        if constants.ENABLE_STREAMING_GAP_DETECTION:
            self.streaming_detector = StreamingGapDetector(
                candle_repo=self.gap_detector.candle_repo,
                backfill_orchestrator=backfill_orchestrator,
                nats_client=nats_client,
                backfill_queue=backfill_queue,
            )

    async def start(self) -> None:
        """Start the audit scheduler."""
        self.running = True
        self._stop_event.clear()

        # Check if leader election is enabled and required
        if constants.ENABLE_LEADER_ELECTION:
            if not self.leader_election:
                logger.error(
                    "Leader election is enabled but no LeaderElectionManager provided"
                )
                self.running = False
                return

            while self.running and not self.leader_election.is_leader:
                logger.info(
                    f"Pod {self.leader_election.pod_id} is not the leader. "
                    f"Waiting for leadership before starting audit scheduler."
                )
                audit_leader_status.set(0)
                try:
                    # event-wait: wait_for can swallow a cancel that lands as the event is set;
                    # safe because stop() clears self.running before it sets the event,
                    # and the loop guard reads it. Keep that order.
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self.leader_election.heartbeat_interval,
                    )
                except TimeoutError:
                    pass

            if not self.running:
                logger.info("Audit scheduler stopped while waiting for leadership")
                return

            logger.info(
                f"Pod {self.leader_election.pod_id} is the LEADER. "
                f"Starting audit scheduler."
            )
            audit_leader_status.set(1)
        else:
            logger.warning(
                "Leader election is DISABLED. This may cause duplicate work across replicas!"
            )
            audit_leader_status.set(1)  # Assume leader if election disabled

        logger.info(
            f"Audit scheduler starting (delaying {constants.INITIAL_STARTUP_DELAY}s)"
        )

        # Start streaming gap detector if enabled
        if self.streaming_detector:
            streaming_started = await self.streaming_detector.start()
            streaming_detector_active.set(1 if streaming_started else 0)
            if streaming_started:
                logger.info("Streaming gap detector active alongside batch scheduler")
            else:
                logger.warning(
                    "Streaming gap detector failed to start; falling back to "
                    "batch-only gap detection"
                )

        # Give the service time to stabilize and pass health checks before starting cycles
        await asyncio.sleep(constants.INITIAL_STARTUP_DELAY)

        logger.info("Audit scheduler active")

        while self.running:
            if (
                constants.ENABLE_LEADER_ELECTION
                and self.leader_election
                and not self.leader_election.is_leader
            ):
                logger.warning(
                    "Lost leadership! Waiting for leadership before resuming audit scheduler."
                )
                audit_leader_status.set(0)
                while self.running and not self.leader_election.is_leader:
                    try:
                        # event-wait: wait_for can swallow a cancel that lands as the event is set;
                        # safe because stop() clears self.running before it sets the event,
                        # and the loop guard reads it. Keep that order.
                        await asyncio.wait_for(
                            self._stop_event.wait(),
                            timeout=self.leader_election.heartbeat_interval,
                        )
                    except TimeoutError:
                        pass
                if not self.running:
                    break
                logger.info(
                    f"Pod {self.leader_election.pod_id} regained leadership. "
                    "Resuming audit scheduler."
                )
                audit_leader_status.set(1)

            try:
                await self.run_audit_cycle()
                await asyncio.sleep(constants.AUDIT_INTERVAL)
            except Exception as e:
                logger.warning(
                    f"Audit cycle failed: {e}. Will retry in {constants.AUDIT_INTERVAL}s"
                )
                await asyncio.sleep(30)  # Short backoff on error

        logger.info("Audit scheduler stopped")

    async def stop(self) -> None:
        """Stop the audit scheduler."""
        self.running = False
        self._stop_event.set()

        # Stop streaming gap detector
        if self.streaming_detector:
            await self.streaming_detector.stop()
            streaming_detector_active.set(0)

    async def flush_backfill_queue(self) -> int:
        """
        Flush queued backfill requests to the orchestrator.

        Called periodically during audit cycles (default every 60s) so that
        requests queued while the orchestrator was unavailable are delivered
        promptly (petrosa-data-manager#320, AC5: within 60 seconds).

        Returns:
            Number of requests successfully flushed.
        """
        if not self.backfill_queue:
            return 0

        flushed = await self.backfill_queue.flush(self.backfill_orchestrator)
        if flushed:
            logger.info(
                f"Flushed {flushed} queued backfill(s) to orchestrator "
                f"(queue size: {self.backfill_queue.size})"
            )
        return flushed

    async def run_audit_cycle(self) -> None:
        """Run a single audit cycle for all symbols and timeframes."""
        # Flush any queued backfill requests (petrosa-data-manager#320)
        try:
            await self.flush_backfill_queue()
        except Exception as e:
            logger.warning(f"Backfill queue flush failed: {e}")

        logger.info("Starting audit cycle")
        audit_start = datetime.now(UTC)

        symbols_audited = 0
        total_gaps = 0
        total_duplicates = 0
        worst_gap_summary: str | None = None
        worst_gap_duration = -1

        semaphore = asyncio.Semaphore(constants.MAX_CONCURRENT_TASKS)

        async def audit_subset(symbol, timeframe):
            async with semaphore:
                try:
                    end = last_closed_candle_open(datetime.now(UTC), timeframe)
                    start = end - timedelta(hours=24)
                    # Detect gaps
                    gaps = await self.gap_detector.detect_gaps(
                        symbol, timeframe, start, end
                    )
                    gaps_count = len(gaps)
                    key = (symbol, timeframe)
                    new_gaps = _new_gaps(gaps, self._open_gaps.get(key, []))
                    self._open_gaps[key] = gaps
                    # Also adds 0, so that the series exists before its first gap:
                    # Prometheus does not see the first step of a new series.
                    audit_gaps_detected.labels(symbol=symbol, timeframe=timeframe).inc(
                        len(new_gaps)
                    )
                    # Per #634: surface the worst (longest) gap so the
                    # cycle-level evaluator verdict carries the actionable
                    # summary, not just a count.
                    subset_worst_summary: str | None = None
                    subset_worst_duration = -1
                    for gap in gaps:
                        # Production callers return GapInfo objects; some
                        # unit tests pass plain dict stubs. getattr keeps
                        # this loop duck-typed without coupling to either
                        # representation.
                        dur = getattr(gap, "duration_seconds", 0) or 0
                        if dur > subset_worst_duration:
                            subset_worst_duration = dur
                            subset_worst_summary = f"{symbol} {timeframe}, {dur}s"

                    if gaps:
                        logger.warning(
                            f"Found {gaps_count} gaps for {symbol} {timeframe} "
                            f"({len(new_gaps)} new)"
                        )

                    # Detect duplicates
                    duplicates = await self.duplicate_detector.detect_duplicates(
                        symbol, timeframe, start, end
                    )

                    if duplicates > 0:
                        logger.warning(
                            f"Found {duplicates} duplicates for {symbol} {timeframe}"
                        )
                        # Update metrics
                        audit_duplicates_detected.labels(
                            symbol=symbol, timeframe=timeframe
                        ).inc(duplicates)

                    # Calculate health metrics (now includes gaps and duplicates)
                    health = await self.health_scorer.calculate_health(
                        symbol,
                        timeframe,
                        lookback_hours=24,
                        gaps=gaps,
                        duplicates_count=duplicates,
                    )

                    # Update health score metric
                    audit_health_score.labels(symbol=symbol, timeframe=timeframe).set(
                        health.quality_score
                    )

                    logger.debug(
                        f"Health for {symbol} {timeframe}: "
                        f"completeness={health.completeness:.1f}%, "
                        f"quality={health.quality_score:.1f}, "
                        f"gaps={gaps_count}, "
                        f"duplicates={duplicates}"
                    )

                    return (
                        1,
                        gaps_count,
                        duplicates,
                        subset_worst_duration,
                        subset_worst_summary,
                    )

                except Exception as e:
                    logger.warning(f"Error auditing {symbol} {timeframe}: {e}")
                    return 0, 0, 0, -1, None

        # Audit each supported symbol and timeframe in parallel
        tasks = []
        timeframes = constants.SUPPORTED_INTERVALS
        if not isinstance(timeframes, list | tuple):
            timeframes = constants.SUPPORTED_TIMEFRAMES
        for symbol in constants.SUPPORTED_PAIRS:
            for timeframe in timeframes:
                tasks.append(audit_subset(symbol, timeframe))

        results = await asyncio.gather(*tasks)

        # Sum up results
        for audited, gaps, duplicates, subset_dur, subset_summary in results:
            symbols_audited += audited
            total_gaps += gaps
            total_duplicates += duplicates
            if subset_dur > worst_gap_duration and subset_summary is not None:
                worst_gap_duration = subset_dur
                worst_gap_summary = subset_summary

        # Per #634: feed cycle aggregate into the P2.1 evaluator framework.
        # Hysteresis smooths transient blips; the publisher (if wired)
        # writes the post-hysteresis verdict to
        # ``evaluator.data-manager.verdict``.
        sample_verdict, sample_reason = GapDetectorEvaluator.cycle_sample(
            total_gaps=total_gaps,
            worst_gap_summary=worst_gap_summary,
        )
        try:
            await self.evaluator.tick_with_sample(sample_verdict, sample_reason)
        except Exception as exc:
            # The evaluator framework already swallows publish failures
            # internally; this guards against e.g. a hysteresis bug — we
            # never want an evaluator hiccup to break the audit cycle.
            logger.warning(f"Evaluator tick failed: {exc}")

        audit_duration = (datetime.now(UTC) - audit_start).total_seconds()

        # Update cycle duration metric
        audit_cycle_duration.observe(audit_duration)

        # Store last audit time
        self.last_audit_time = datetime.now(UTC)

        logger.info(
            f"Audit cycle complete: "
            f"audited={symbols_audited}, "
            f"gaps={total_gaps}, "
            f"duplicates={total_duplicates}, "
            f"duration={audit_duration:.1f}s"
        )

    def get_status(self) -> dict:
        """
        Get current audit scheduler status.

        Returns:
            Dictionary with status information
        """
        status = {
            "running": self.running,
            "last_audit_time": self.last_audit_time.isoformat()
            if self.last_audit_time
            else None,
        }

        if self.leader_election:
            status.update(self.leader_election.get_status())

        if self.streaming_detector:
            status["streaming_detector"] = {
                "running": self.streaming_detector.running,
                "tracked_pairs": len(self.streaming_detector._last_seen),
            }

        return status
