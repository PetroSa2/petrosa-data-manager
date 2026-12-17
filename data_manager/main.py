"""
Main application entry point for Petrosa Data Manager.
"""

import asyncio
import gc
import logging
import os
import random
import signal
import sys
import time
from typing import TYPE_CHECKING, Any

# 1. Setup OpenTelemetry FIRST (before any other imports that might use it)
try:
    from petrosa_otel import (
        attach_logging_handler,
        setup_telemetry,
    )
except ImportError:
    setup_telemetry = None
    attach_logging_handler = None

import structlog
import uvicorn
from prometheus_client import Counter, start_http_server

import constants
from data_manager.api.app import create_app
from data_manager.consumer.decision_consumer import DecisionConsumer
from data_manager.consumer.execution_events_consumer import ExecutionEventsConsumer
from data_manager.consumer.intent_consumer import IntentConsumer
from data_manager.consumer.market_data_consumer import MarketDataConsumer
from data_manager.consumer.pnl_consumer import PnlConsumer
from data_manager.db.database_manager import DatabaseManager
from data_manager.db.migration_status import unapplied_migrations
from data_manager.observability.write_metrics import SUMMARY, summary_loop
from data_manager.observability_metrics import (
    STARTUP_COMPONENT_UP,
    initialize_readiness_metrics,
)
from data_manager.services.alert_dispatcher import AlertDispatcher

if TYPE_CHECKING:
    from data_manager.backfiller.orchestrator import BackfillOrchestrator
    from data_manager.leader_election import LeaderElectionManager
    from data_manager.services.backfill_trigger import BackfillTrigger

# Configure structured logging
structlog.configure(
    processors=[
        structlog.stdlib.filter_by_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
        structlog.processors.JSONRenderer(),
    ],
    context_class=dict,
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

logging.basicConfig(
    format="%(message)s",
    stream=sys.stdout,
    level=getattr(logging, constants.LOG_LEVEL.upper()),
)

logger = logging.getLogger(__name__)

db_init_attempts_total = Counter(
    "data_manager_db_init_attempts_total",
    "Database initialization attempts by result",
    ["result"],
)


def _resolve_auditor_nats_client(consumer) -> Any:
    """Resolve the NATS client to pass to AuditScheduler.

    Returns the wrapper ``consumer.nats_client`` when available, or ``None``.
    This is the single injection point that feeds both
    ``NatsVerdictPublisher.publish`` and ``StreamingGapDetector.start()``.
    """
    if consumer is not None and getattr(consumer, "nats_client", None):
        return consumer.nats_client
    return None


def _warm_analytics_imports() -> None:
    """Import pandas, numpy and scipy before the first request (#968, #1006).

    Their cold import took 3.8 to 9.4 s on the first rounds refresh and held the event loop; scipy, imported by the
    analytics modules on the loop, held it for about 1 s. Run in a worker thread at startup, so no request pays for it.
    """
    import numpy  # noqa: F401
    import pandas  # noqa: F401
    import scipy.fft  # noqa: F401
    import scipy.signal  # noqa: F401
    import scipy.stats  # noqa: F401


class DataManagerApp:
    """Main application coordinator."""

    def __init__(self):
        self.db_manager: DatabaseManager | None = None
        self.consumer: MarketDataConsumer | None = None
        self.intent_consumer: IntentConsumer | None = None
        self.decision_consumer: DecisionConsumer | None = None
        self.execution_events_consumer: ExecutionEventsConsumer | None = None
        self.pnl_consumer: PnlConsumer | None = None
        self.api_server_task: asyncio.Task | None = None
        self.loop_lag_monitor_task: asyncio.Task | None = None
        self.leader_election: LeaderElectionManager | None = None
        self.backfill_orchestrator: BackfillOrchestrator | None = None
        self.ingest_evaluator = None  # P2.2 (#593) — set in start()
        self.execution_evaluator = None  # P2.4 (#595) — set in start()
        self.audit_evaluator = None  # P2.5 (#596) — set in start()
        self.pnl_publisher = None  # P4.1 follow-up (#652) — set in start()
        self.alert_dispatcher: AlertDispatcher | None = None  # #183 alert spine
        self.candle_warmup_scheduler = None  # #319 — set in start()
        self.ledger_tieout_scheduler = None
        self.klines_freshness_task: asyncio.Task | None = None
        self.klines_completeness_task: asyncio.Task | None = None
        self.klines_daily_gaps_task: asyncio.Task | None = None
        self.klines_retention_task: asyncio.Task | None = None
        self.mysql_server_status_task: asyncio.Task | None = None
        self.mongo_data_size_task: asyncio.Task | None = None
        self.pending_write_age_task: asyncio.Task | None = None
        self.report_precomputer = None
        self.running = False
        self._shutdown_event = asyncio.Event()
        self._db_retry_task: asyncio.Task | None = None
        # petrosa-data-manager#926: a failed startup index/TTL pass is retried in the background.
        self._ttl_coverage_retry_task: asyncio.Task | None = None
        self._ttl_coverage_retry_base_seconds = 60.0
        self._ttl_coverage_retry_max_seconds = 900.0
        self._summary_task: asyncio.Task | None = None
        self._db_retry_base_seconds = float(
            os.getenv("DM_DB_INIT_RETRY_BASE_SECONDS", "2")
        )
        self._db_retry_cap_seconds = float(
            os.getenv("DM_DB_INIT_RETRY_CAP_SECONDS", "60")
        )
        self._database_consumers_started = False
        self._coordination_pending = False

    def _set_leader_election_health_reference(self, leader_election) -> None:
        from data_manager import api

        api.app.leader_election = leader_election

    def _set_audit_scheduler_health_reference(self, audit_scheduler) -> None:
        from data_manager import api

        api.app.audit_scheduler = audit_scheduler

    def _wire_route_publishers(self, deferred_publisher: Any) -> None:
        """Wire NATS publishers used by operator routes (#197).

        Both ``envelopes.changed`` (from envelopes.py route) and
        ``cio.config.leverage_bounds.updated`` (from leverage_bounds.py
        route) receive the SAME publisher instance (AC3 — one connection,
        two subjects). Extracted as a method so the wiring is testable in
        isolation without booting the full DataManagerApp (codecov gap fix
        for #197).
        """
        from data_manager.api.routes.envelopes import (
            set_envelopes_changed_publisher,
        )
        from data_manager.api.routes.leverage_bounds import (
            set_leverage_bounds_publisher,
        )

        self._envelope_leverage_publisher = deferred_publisher
        set_envelopes_changed_publisher(deferred_publisher)
        set_leverage_bounds_publisher(deferred_publisher)
        logger.info("Envelope/leverage NATS publishers wired at boot (#197)")

    def _unwire_route_publishers(self) -> None:
        """Unwire operator-route NATS publishers (#197 AC5).

        Passes ``None`` to both setters so the route modules' module-level
        ``_publisher`` globals reset — a subsequent restart starts from a
        clean slate, no stale closed-conn reference. Extracted from stop()
        for testability (codecov gap fix for #197).
        """
        try:
            from data_manager.api.routes.envelopes import (
                set_envelopes_changed_publisher,
            )
            from data_manager.api.routes.leverage_bounds import (
                set_leverage_bounds_publisher,
            )

            set_envelopes_changed_publisher(None)
            set_leverage_bounds_publisher(None)
            logger.info("Envelope/leverage NATS publishers unwired (#197)")
        except Exception as e:
            logger.warning(f"Failed to unwire route publishers: {e}")

    def _start_loop_lag_monitor(self) -> None:
        """Start optional event-loop diagnostics (``DM_LOOP_LAG_MONITOR``, #370).

        Called first in ``start()`` so that stalls during startup, such as the
        MySQL connect and table creation in database initialization, are
        measured too, not just steady-state traffic.
        """
        if not constants.DM_LOOP_LAG_MONITOR:
            return

        from data_manager.utils.event_loop_monitor import monitor_event_loop_lag

        self.loop_lag_monitor_task = asyncio.create_task(
            monitor_event_loop_lag(stop_event=self._shutdown_event)
        )
        logger.info("Event-loop lag monitor enabled")

    async def _check_schema_migrations(self) -> None:
        """Warn about operator migrations that have no completion record."""
        if not self.db_manager or not self.db_manager.mysql_adapter:
            return
        try:
            missing = await asyncio.to_thread(
                unapplied_migrations, self.db_manager.mysql_adapter.engine
            )
            if missing:
                logger.warning("Unapplied operator migrations: %s", ", ".join(missing))
        except Exception as exc:
            logger.warning("Unable to check operator migration status: %s", exc)

    async def _ensure_mongodb_indexes(self) -> None:
        if not self.db_manager or not self.db_manager.mongodb_adapter:
            return

        from data_manager.db.repositories.service_config_repository import (
            ServiceConfigRepository,
        )

        adapter = self.db_manager.mongodb_adapter
        await ServiceConfigRepository(adapter).ensure_indexes()
        await adapter.ensure_indexes("service_leases")
        await adapter.ensure_indexes("funding_rates")
        await adapter.ensure_indexes("execution_events")
        await adapter.ensure_indexes("strategy_lifecycle_events")
        await adapter.ensure_indexes("strategy_lifecycle_states")
        collections = await adapter.list_collections()
        for collection in collections:
            if collection.startswith(("analytics_", "trades_")):
                await adapter.ensure_indexes(collection)
        for collection in (
            "positions",
            "strategy_positions",
            "pending_entries",
            "pending_writes",
            "daily_pnl",
            "signals",
            "health_metrics",
            "audit_logs",
            "datasets",
            "lineage_records",
        ):
            await adapter.ensure_indexes(collection)
        for timeframe in constants.SUPPORTED_INTERVALS:
            await adapter.ensure_indexes(f"klines_{timeframe}")
        await adapter.ensure_ttl_coverage()

    def _create_daily_gap_detector(self):
        if self.db_manager is None:
            logger.warning("Daily gap detector deferred: database unavailable")
            return None

        from data_manager.auditor.gap_detector import GapDetector

        return GapDetector(
            self.db_manager,
            backfill_orchestrator=self.backfill_orchestrator,
            backfill_queue=self.backfill_queue,
        )

    @staticmethod
    def _daily_gap_backfill_callback(detector):
        return getattr(detector, "request_backfill", None)

    def _lazy_daily_gap_backfill(self):
        """A backfill callback that builds the gap detector once the database exists."""
        detector = None

        async def backfill(*args, **kwargs):
            nonlocal detector
            if detector is None:
                detector = self._create_daily_gap_detector()
                if detector is None:
                    return None
            return await detector.request_backfill(*args, **kwargs)

        return backfill

    def _start_mysql_server_status_collector(self) -> None:
        from data_manager.maintenance.mysql_server_status import (
            mysql_server_status_loop,
        )

        self.mysql_server_status_task = asyncio.create_task(
            mysql_server_status_loop(
                lambda: (
                    self.db_manager.mysql_adapter
                    if self.db_manager is not None
                    else None
                ),
                self._shutdown_event,
            )
        )

    @staticmethod
    def _component_up(component: str, up: bool) -> None:
        """Export whether a startup component runs (OTLP ``startup_component_up``)."""
        STARTUP_COMPONENT_UP.set(1 if up else 0, {"component": component})

    async def _wait_for_database(self, component: str) -> bool:
        """Wait until the startup or retry path publishes the database; False on shutdown.

        A component that needs the database waits for it instead of giving up for the pod's lifetime,
        so a startup outage followed by a successful retry still starts it, exactly once. The component
        reports ``startup_component_up=1`` itself, where it actually starts.
        """
        if self.db_manager is None:
            self._component_up(component, False)
            logger.warning("%s waits for the database", component)
        while self.db_manager is None or getattr(self, "_coordination_pending", False):
            if self._shutdown_event.is_set():
                return False
            await asyncio.sleep(max(self._db_retry_base_seconds, 1))
        return True

    async def _ensure_mongodb_indexes_or_report(self) -> None:
        """Index/TTL coverage failure is reported, never a reason to drop the database.

        A collection missing from the TTL registry used to fail the whole startup, which left analytics,
        regimes, report precompute and leader election off on every pod (petrosa-data-manager#829).
        """
        try:
            await self._ensure_mongodb_indexes()
        except Exception as exc:
            self._component_up("mongodb_ttl_coverage", False)
            logger.error(
                "startup: MongoDB index/TTL coverage failed; the service continues and "
                "retries in the background: %s",
                exc,
                exc_info=True,
            )
            self._start_ttl_coverage_retry()
        else:
            self._component_up("mongodb_ttl_coverage", True)

    def _start_ttl_coverage_retry(self) -> None:
        """One background retry of the index/TTL pass at a time (petrosa-data-manager#926)."""
        task = self._ttl_coverage_retry_task
        if task is not None and not task.done():
            return
        if self._shutdown_event.is_set():
            return
        self._ttl_coverage_retry_task = asyncio.create_task(self._retry_ttl_coverage())

    async def _retry_ttl_coverage(self) -> None:
        """Re-run the whole index/TTL pass with capped exponential backoff until it succeeds.

        A single Atlas timeout used to skip the pass, and the TTL check, for the pod's lifetime.
        """
        delay = self._ttl_coverage_retry_base_seconds
        attempt = 0
        while not self._shutdown_event.is_set():
            try:
                # A little jitter so pods that hit the same Atlas blip don't retry in step.
                # event-wait: wait_for can swallow a cancel that lands as the event is set;
                # safe because the return below ends the loop when the event wins.
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=delay * (1 + random.uniform(0, 0.1)),
                )
                return  # shutting down
            except TimeoutError:
                pass
            manager = self.db_manager
            if manager is None or getattr(manager, "mongodb_adapter", None) is None:
                # No database right now (the DB retry dropped it): nothing ran, so
                # nothing succeeded; the DB retry runs its own pass once it publishes one.
                continue
            attempt += 1
            try:
                await self._ensure_mongodb_indexes()
            except Exception as exc:
                logger.warning(
                    "MongoDB index/TTL coverage retry %d failed; next in %.0fs: %s",
                    attempt,
                    min(delay * 2, self._ttl_coverage_retry_max_seconds),
                    exc,
                    exc_info=True,
                )
                delay = min(delay * 2, self._ttl_coverage_retry_max_seconds)
                continue
            self._component_up("mongodb_ttl_coverage", True)
            logger.info("MongoDB index/TTL coverage succeeded on retry %d", attempt)
            return

    async def _start_coordination(self) -> None:
        """Start leader election and report precompute once the database exists; idempotent."""
        if self.db_manager is None:
            return
        if (
            self.leader_election is None
            and constants.ENABLE_LEADER_ELECTION
            and self.db_manager.mongodb_adapter
        ):
            self._set_leader_election_health_reference(None)
            try:
                from data_manager.leader_election import LeaderElectionManager

                self.leader_election = LeaderElectionManager()
                await self.leader_election.initialize(
                    self.db_manager.mongodb_adapter.client
                )
                await self.leader_election.start()
                self._set_leader_election_health_reference(self.leader_election)
                self._component_up("leader_election", True)
                logger.info(
                    f"Leader election initialized: "
                    f"is_leader={self.leader_election.is_leader}, "
                    f"pod_id={self.leader_election.pod_id}"
                )
            except Exception as e:
                self._component_up("leader_election", False)
                logger.error(
                    f"Failed to initialize leader election: {e}", exc_info=True
                )
                self.leader_election = None

        if self.report_precomputer is None and constants.ENABLE_REPORT_PRECOMPUTE:
            from data_manager import api
            from data_manager.services.report_precompute import ReportPrecomputer

            try:
                precomputer = ReportPrecomputer(self.db_manager, self.leader_election)
                await precomputer.start()
            except Exception as e:
                # Never raise: on the retry path the consumers already run on this manager.
                self._component_up("report_precompute", False)
                logger.error(f"Failed to start report precompute: {e}", exc_info=True)
            else:
                self.report_precomputer = precomputer
                api.app.report_precomputer = precomputer
                self._component_up("report_precompute", True)

    async def start(self) -> None:
        """Start all application components."""
        if constants.DEPLOYMENT_TIER not in {"qa", "production"}:
            raise ValueError("DEPLOYMENT_TIER must be qa or production")
        initialize_readiness_metrics()
        logger.info(
            "Starting Petrosa Data Manager",
            extra={
                "version": constants.SERVICE_VERSION,
                "environment": constants.ENVIRONMENT,
            },
        )

        # dm#1006: freeze only the import-time heap, before the loop-lag monitor and any await that can run a task.
        gc.collect()
        gc.freeze()
        logger.info("GC_FREEZE frozen=%d", gc.get_freeze_count())

        self._start_loop_lag_monitor()
        await asyncio.to_thread(_warm_analytics_imports)
        # dm#1006: numpy, pandas and scipy load after the first freeze, about 73k tracked objects that every full
        # collection scanned (about 40 ms each in the pod). Freeze them too; nothing but the monitor ran meanwhile.
        gc.collect()
        gc.freeze()
        logger.info("GC_FREEZE frozen=%d", gc.get_freeze_count())
        self._summary_task = asyncio.create_task(summary_loop(self._shutdown_event))

        # Start Prometheus metrics server
        try:
            start_http_server(constants.METRICS_PORT)
            logger.info(
                f"Prometheus metrics server started on port {constants.METRICS_PORT}"
            )
        except Exception as e:
            logger.error(f"Failed to start metrics server: {e}")

        # Start FastAPI server in background EARLY to handle health checks
        if constants.ENABLE_API:
            self.api_server_task = asyncio.create_task(self._run_api_server())
            logger.info("API server task created (health checks available)")

        self._start_mongo_data_size_loop()
        self._start_pending_write_age_loop()

        # Initialize database connections. A transient startup outage must not
        # permanently leave the API's shared manager unset.
        try:
            self.db_manager = DatabaseManager(
                warm_pools=constants.MONGODB_POOL_WARMUP_ENABLED
            )
            await self.db_manager.initialize()
            db_init_attempts_total.labels(result="success").inc()
            logger.info("Database connections initialized successfully")
            await self._check_schema_migrations()
            await self._ensure_mongodb_indexes_or_report()

            # Update API server with initialized db_manager
            if self.api_server_task:
                from data_manager import api

                api.app.publish_database(self.db_manager)
                # Also update repositories in routers
                from data_manager.api.routes import config, ingest, service_config

                config.set_database_manager(self.db_manager)
                service_config.set_database_manager(self.db_manager)
                ingest.set_database_manager(self.db_manager)

        except Exception as e:
            db_init_attempts_total.labels(result="failure").inc()
            logger.warning(
                f"Failed to initialize databases: {e}. "
                "Retrying database initialization in the background."
            )
            self.db_manager = None
            self._db_retry_task = asyncio.create_task(
                self._retry_database_initialization()
            )

        await self._start_coordination()

        # Initialize and start NATS consumer.
        # Per #593 (P2.2): wire the consumer to the ingest evaluator
        # before starting it so the very first message is recorded. The
        # publisher uses the raw nats.aio.client.Client we hand it; for
        # the first start the consumer has not yet connected, so we
        # construct the publisher with a deferred lookup via a tiny
        # adapter — the evaluator only tries to publish on tick(), which
        # runs after the consumer is connected.
        if constants.ENABLE_API or True:  # Always start consumer for now
            from petrosa_otel.evaluators import NatsVerdictPublisher

            from data_manager.auditor.ingest_evaluator import IngestEvaluator

            class _DeferredNatsClient:
                """Forwards publish() to consumer.nats_client.nc after start."""

                def __init__(self, get_nc):
                    self._get_nc = get_nc

                async def publish(self, subject, payload):
                    nc = self._get_nc()
                    if nc is None:
                        return
                    await nc.publish(subject, payload)

            self.ingest_evaluator = IngestEvaluator(
                subjects=[constants.NATS_CONSUMER_SUBJECT],
                publisher=NatsVerdictPublisher(
                    nats_client=_DeferredNatsClient(
                        lambda: getattr(self.consumer.nats_client, "nc", None)
                        if self.consumer is not None
                        else None
                    )
                ),
            )
            self.consumer = MarketDataConsumer(
                db_manager=self.db_manager,
                ingest_evaluator=self.ingest_evaluator,
            )
            if await self.consumer.start():
                logger.info("Market data consumer started successfully")
                # Start the periodic ingest-evaluator tick loop.
                asyncio.create_task(self._run_ingest_evaluator_loop())
            else:
                logger.error("Failed to start market data consumer")

            # Wire NATS publishers for operator endpoint cache-bust events (#197).
            # Both routes share ONE publisher instance (AC3): one connection, two
            # subjects (``envelopes.changed`` from envelopes.py + #193, and
            # ``cio.config.leverage_bounds.updated`` from leverage_bounds.py + #182).
            # The _DeferredNatsClient lambda defers nats_client lookup until publish
            # time, so wiring here — after consumer.start() succeeded — guarantees the
            # first accept/reject request resolves to a live NATS connection (AC4).
            self._wire_route_publishers(
                _DeferredNatsClient(
                    lambda: getattr(self.consumer.nats_client, "nc", None)
                    if self.consumer is not None
                    else None
                )
            )

        # Initialize and start intent consumer (cross-service identifier contract, P0.2a)
        if constants.ENABLE_INTENT_CONSUMER and self.db_manager is not None:
            self.intent_consumer = IntentConsumer(db_manager=self.db_manager)
            if await self.intent_consumer.start():
                logger.info("Intent consumer started successfully")
            else:
                logger.error("Failed to start intent consumer")

        # Initialize and start CIO decision consumer (P0.2b)
        if constants.ENABLE_DECISION_CONSUMER and self.db_manager is not None:
            self.decision_consumer = DecisionConsumer(db_manager=self.db_manager)
            if await self.decision_consumer.start():
                logger.info("Decision consumer started successfully")
            else:
                logger.error("Failed to start decision consumer")

        # LLM gateway call records (petrosa-data-manager#841): a durable JetStream pull consumer on the
        # infra-owned LLM_CALL_RECORDS stream, shared by the pods; acks only after the Mongo write.
        if (
            os.getenv("ENABLE_LLM_CALL_RECORD_CONSUMER", "true").lower() == "true"
            and self.db_manager is not None
        ):
            from data_manager.consumer.llm_call_record_consumer import (
                LlmCallRecordConsumer,
            )

            self.llm_call_record_consumer = LlmCallRecordConsumer(
                db_manager=self.db_manager
            )
            if await self.llm_call_record_consumer.start():
                logger.info("LLM call record consumer started")
            else:
                logger.error("Failed to start the LLM call record consumer")

        # Initialize and start alert dispatcher (#183, FR66). Subscribes to
        # `alerts.>`, persists every event into the `alerts` Mongo collection,
        # attempts delivery to the operator webhook (or marks delivered_mock
        # when no webhook is configured), and enforces per-category rate
        # limiting + summary rollup.
        if constants.ENABLE_ALERT_DISPATCHER and self.db_manager is not None:
            self.alert_dispatcher = AlertDispatcher(
                db_manager=self.db_manager,
                subject=constants.NATS_ALERTS_SUBJECT,
            )
            if await self.alert_dispatcher.start():
                logger.info("Alert dispatcher started successfully")
            else:
                logger.error("Failed to start alert dispatcher")

        # Initialize and start execution events consumer (P0.2c)
        if constants.ENABLE_EXECUTION_EVENTS_CONSUMER and self.db_manager is not None:
            # P4.1 follow-up (#652): bind a NATS-backed P&L publisher to the
            # consumer's `on_persisted` hook so every persisted fill emits a
            # `pnl.events.<strategy_id>` message. The publisher owns a long-
            # lived `PnlCalculator` so FIFO lot state survives between fills.
            on_persisted_hook = None
            if constants.ENABLE_PNL_PUBLISHER:
                from data_manager.services.pnl_publisher import PnlEventPublisher

                self.pnl_publisher = PnlEventPublisher(
                    nats_client=_DeferredNatsClient(
                        lambda: getattr(self.consumer.nats_client, "nc", None)
                        if self.consumer is not None
                        else None
                    ),
                )
                # Cold-start seed: replay the last N days of execution_events
                # so the FIFO lot state reflects positions opened before this
                # process started. Absence of mongo (limited mode) is fine —
                # the calculator just starts empty and the first live fill
                # opens lots from zero.
                await self._seed_pnl_calculator(self.pnl_publisher)
                on_persisted_hook = self.pnl_publisher.on_persisted

            # #994 step 3: a persisted fill refreshes that strategy's live realized P&L (debounced).
            from data_manager.services.strategy_realized_live import (
                RealizedLiveRefresh,
            )

            realized_live = RealizedLiveRefresh(self.db_manager)
            pnl_hook = on_persisted_hook

            async def chained_hook(event):
                await realized_live.on_persisted(event)
                if pnl_hook is not None:
                    await pnl_hook(event)

            self.execution_events_consumer = ExecutionEventsConsumer(
                db_manager=self.db_manager,
                on_persisted=chained_hook,
            )
            if await self.execution_events_consumer.start():
                logger.info("Execution events consumer started successfully")
            else:
                logger.error("Failed to start execution events consumer")

        # Initialize and start execution evaluator (P2.4, #595). Runs over
        # the `execution_events` collection persisted by the consumer above.
        # The consumer is the precondition: without P0.2c traffic, the
        # evaluator's provider returns no rows and it stays in "unknown".
        if constants.ENABLE_EXECUTION_EVALUATOR and self.db_manager is not None:
            from petrosa_otel.evaluators import NatsVerdictPublisher

            from data_manager.auditor.execution_evaluator import (
                ExecutionEvaluator,
            )

            mongodb_adapter = self.db_manager.mongodb_adapter

            async def _execution_event_provider(start, end):
                # Pulled via closure so the evaluator never needs to know
                # about the database manager directly.
                return await mongodb_adapter.query_range(
                    "execution_events", start=start, end=end
                )

            self.execution_evaluator = ExecutionEvaluator(
                event_provider=_execution_event_provider,
                publisher=NatsVerdictPublisher(
                    nats_client=_DeferredNatsClient(
                        lambda: getattr(self.consumer.nats_client, "nc", None)
                        if self.consumer is not None
                        else None
                    )
                ),
            )
            asyncio.create_task(self._run_execution_evaluator_loop())
            logger.info("Execution evaluator started successfully")

        # Initialize and start audit evaluator (P2.5, #596). Runs over the
        # `intents`, `cio_decisions`, and `execution_events` collections
        # plus the Prometheus receipt/persist counters on each consumer.
        if constants.ENABLE_AUDIT_EVALUATOR and self.db_manager is not None:
            from petrosa_otel.evaluators import NatsVerdictPublisher

            from data_manager.auditor.audit_evaluator import AuditEvaluator
            from data_manager.consumer.decision_consumer import (
                decision_messages_persisted,
                decision_messages_received,
            )
            from data_manager.consumer.execution_events_consumer import (
                execution_messages_persisted,
                execution_messages_received,
            )
            from data_manager.consumer.intent_consumer import (
                intent_messages_persisted,
                intent_messages_received,
            )

            def _sum_metric(metric) -> int:
                """Sum every sample of a prometheus Counter, label or no label."""
                total = 0
                for family in metric.collect():
                    for sample in family.samples:
                        if sample.name.endswith("_total"):
                            total += int(sample.value)
                return total

            def _audit_counter_source() -> dict[str, tuple[int, int]]:
                return {
                    "intent": (
                        _sum_metric(intent_messages_received),
                        _sum_metric(intent_messages_persisted),
                    ),
                    "decision": (
                        _sum_metric(decision_messages_received),
                        _sum_metric(decision_messages_persisted),
                    ),
                    "execution": (
                        _sum_metric(execution_messages_received),
                        _sum_metric(execution_messages_persisted),
                    ),
                }

            audit_mongodb = self.db_manager.mongodb_adapter

            async def _audit_event_source(collection, start, end):
                return await audit_mongodb.query_range(collection, start=start, end=end)

            self.audit_evaluator = AuditEvaluator(
                counter_source=_audit_counter_source,
                event_source=_audit_event_source,
                lookback_s=constants.AUDIT_EVALUATOR_LOOKBACK_S,
                latest_doc_source=self._audit_latest_doc_source,
                staleness_collections=constants.AUDIT_STALENESS_COLLECTIONS,
                staleness_threshold_s=constants.AUDIT_STALENESS_THRESHOLD_S,
                publisher=NatsVerdictPublisher(
                    nats_client=_DeferredNatsClient(
                        lambda: getattr(self.consumer.nats_client, "nc", None)
                        if self.consumer is not None
                        else None
                    )
                ),
            )
            asyncio.create_task(self._run_audit_evaluator_loop())
            logger.info("Audit evaluator started successfully")

        # Initialize and start pnl events consumer (P0.2d). Subscriber-only
        # today; the publisher side ships with P4.1 P&L computation. The
        # subscription is harmless until traffic arrives — at which point
        # the collection + indexes already exist.
        if constants.ENABLE_PNL_CONSUMER and self.db_manager is not None:
            self.pnl_consumer = PnlConsumer(db_manager=self.db_manager)
            if await self.pnl_consumer.start():
                logger.info("Pnl consumer started successfully")
            else:
                logger.error("Failed to start pnl consumer")

        # Initialize backfill orchestrator
        if self.db_manager and constants.ENABLE_BACKFILLER:
            from data_manager.backfiller.orchestrator import BackfillOrchestrator

            self.backfill_orchestrator = BackfillOrchestrator(self.db_manager)
            logger.info("Backfill orchestrator initialized")
        else:
            self.backfill_orchestrator = None

        # In-memory backfill request queue (petrosa-data-manager#320).
        # Always created as a safety net: even when the orchestrator is
        # available, transient failures will use the queue.
        from data_manager.services.backfill_queue import BackfillRequestQueue

        self.backfill_queue = BackfillRequestQueue(
            max_size=constants.BACKFILL_QUEUE_MAX_SIZE,
        )
        logger.info(
            f"Backfill request queue initialized (max_size={constants.BACKFILL_QUEUE_MAX_SIZE})"
        )

        # Start background workers
        asyncio.create_task(self._run_auditor())
        asyncio.create_task(self._run_analytics())
        asyncio.create_task(self._run_drawdown_scheduler())
        asyncio.create_task(self._run_candle_warmup_scheduler())
        asyncio.create_task(self._run_strategy_stats_refresh())
        asyncio.create_task(self._run_llm_call_records_copy())
        asyncio.create_task(self._run_execution_events_recopy())
        asyncio.create_task(self._run_mysql_archive_recopy())
        asyncio.create_task(self._run_trades_recopy())
        asyncio.create_task(self._run_ledger_tieout_scheduler())

        self.running = True
        logger.info("All components started successfully")
        self._start_mysql_server_status_collector()

        from data_manager.maintenance.klines_mysql_freshness import freshness_loop

        self.klines_freshness_task = asyncio.create_task(
            freshness_loop(
                lambda: self.db_manager,
                self._shutdown_event,
                is_leader=lambda: (
                    self.leader_election is None or self.leader_election.is_leader
                ),
            )
        )
        from data_manager.maintenance.klines_completeness import (
            completeness_loop,
        )

        self.klines_completeness_task = asyncio.create_task(
            completeness_loop(
                lambda: self.db_manager,
                self._shutdown_event,
                is_leader=lambda: (
                    self.leader_election is None or self.leader_election.is_leader
                ),
            )
        )
        from data_manager.maintenance.klines_daily_gaps import (
            daily_completeness_loop,
        )

        daily_gap_detector = self._create_daily_gap_detector()

        self.klines_daily_gaps_task = asyncio.create_task(
            daily_completeness_loop(
                lambda: self.db_manager,
                self._shutdown_event,
                is_leader=lambda: (
                    self.leader_election is None or self.leader_election.is_leader
                ),
                backfill_gap=(
                    self._daily_gap_backfill_callback(daily_gap_detector)
                    or self._lazy_daily_gap_backfill()
                ),
            )
        )

        from data_manager.maintenance.klines_retention_scheduler import retention_loop

        self.klines_retention_task = asyncio.create_task(
            retention_loop(
                lambda: (
                    self.db_manager.mongodb_adapter
                    if self.db_manager is not None
                    else None
                ),
                self._shutdown_event,
                is_leader=lambda: (
                    self.leader_election is None or self.leader_election.is_leader
                ),
            )
        )

        # Wait for shutdown signal
        await self._shutdown_event.wait()

    async def _start_database_consumers_after_retry(self) -> None:
        """Start consumers that were intentionally deferred during DB outage.

        All or nothing: if one consumer fails to start, the ones started in this call are stopped and
        cleared before the error propagates, so the next retry starts each consumer exactly once on its
        new manager instead of leaving earlier ones bound to the failed one.
        """
        if self._database_consumers_started or self.db_manager is None:
            return
        specs: list[tuple[bool, str, Any]] = [
            (
                constants.ENABLE_INTENT_CONSUMER,
                "intent_consumer",
                lambda: IntentConsumer(db_manager=self.db_manager),
            ),
            (
                constants.ENABLE_DECISION_CONSUMER,
                "decision_consumer",
                lambda: DecisionConsumer(db_manager=self.db_manager),
            ),
            (
                constants.ENABLE_ALERT_DISPATCHER,
                "alert_dispatcher",
                lambda: AlertDispatcher(
                    db_manager=self.db_manager, subject=constants.NATS_ALERTS_SUBJECT
                ),
            ),
            (
                constants.ENABLE_EXECUTION_EVENTS_CONSUMER,
                "execution_events_consumer",
                lambda: ExecutionEventsConsumer(db_manager=self.db_manager),
            ),
            (
                constants.ENABLE_PNL_CONSUMER,
                "pnl_consumer",
                lambda: PnlConsumer(db_manager=self.db_manager),
            ),
        ]
        started: list[str] = []
        starting: str | None = None
        try:
            for enabled, attribute, build in specs:
                if not enabled:
                    continue
                starting = attribute
                consumer = build()
                setattr(self, attribute, consumer)
                await consumer.start()
                started.append(attribute)
                starting = None
        except BaseException:
            # The consumer whose start() raised may have opened a subscription or task first.
            to_stop = ([starting] if starting else []) + list(reversed(started))
            for attribute in to_stop:
                consumer = getattr(self, attribute, None)
                try:
                    if consumer is not None:
                        await consumer.stop()
                except Exception as exc:
                    logger.warning(
                        "Stopping %s after a failed retry start failed: %s",
                        attribute,
                        exc,
                    )
                setattr(self, attribute, None)
            for enabled, attribute, _build in specs:
                if enabled and attribute not in started:
                    setattr(self, attribute, None)
            raise
        self._database_consumers_started = True

    async def _retry_database_initialization(self) -> None:
        """Retry startup database initialization until it succeeds or shuts down."""
        delay = self._db_retry_base_seconds
        while not self._shutdown_event.is_set() and self.db_manager is None:
            manager: DatabaseManager | None = None
            try:
                await asyncio.sleep(delay)
                if self._shutdown_event.is_set():
                    return
                manager = DatabaseManager(
                    warm_pools=constants.MONGODB_POOL_WARMUP_ENABLED
                )
                await manager.initialize()
                db_init_attempts_total.labels(result="success").inc()
                # Components waiting in _wait_for_database start only after leader
                # election exists, so none of them acts as leader on every pod.
                self._coordination_pending = True
                try:
                    self.db_manager = manager
                    await self._check_schema_migrations()
                    await self._ensure_mongodb_indexes_or_report()
                    from data_manager import api

                    api.app.publish_database(manager)
                    from data_manager.api.routes import (
                        config,
                        ingest,
                        service_config,
                    )

                    config.set_database_manager(manager)
                    service_config.set_database_manager(manager)
                    ingest.set_database_manager(manager)
                    self._start_mongo_data_size_loop()
                    await self._start_database_consumers_after_retry()
                    await self._start_coordination()
                except BaseException:
                    # Unpublish before the waiters are released, so no component ever
                    # starts on a half-initialized manager; the next attempt retries.
                    from data_manager import api

                    if self.db_manager is manager:
                        self.db_manager = None
                    api.app.unpublish_database(manager)
                    raise
                finally:
                    self._coordination_pending = False
                logger.warning(
                    "Database connections initialized successfully after retry"
                )
                return
            except asyncio.CancelledError:
                # stop() cancelled us mid-initialize: close the manager the
                # cancel leaves behind, or its pool outlives the shutdown.
                if manager is not None and self.db_manager is not manager:
                    await self._close_unpublished_manager(manager)
                raise
            except Exception as exc:
                db_init_attempts_total.labels(result="failure").inc()
                logger.warning("Database initialization retry failed: %s", exc)
                if manager is not None and self.db_manager is not manager:
                    await self._close_unpublished_manager(manager)
                delay = min(delay * 2, self._db_retry_cap_seconds)

    @staticmethod
    async def _close_unpublished_manager(manager: DatabaseManager) -> None:
        try:
            await asyncio.shield(manager.shutdown())
        except Exception as exc:
            logger.warning("Closing the unpublished database manager failed: %s", exc)

    async def _cancel_database_retry(self) -> None:
        if self._db_retry_task:
            self._db_retry_task.cancel()
            try:
                await self._db_retry_task
            except asyncio.CancelledError:
                pass
            self._db_retry_task = None

    def _start_mongo_data_size_loop(self) -> None:
        """Start the gauge loop once and restart it if an earlier task exited."""
        if not constants.ENABLE_MONGO_DATA_SIZE_GAUGE:
            return
        if self.mongo_data_size_task and not self.mongo_data_size_task.done():
            return
        self.mongo_data_size_task = asyncio.create_task(
            self._run_mongo_data_size_loop()
        )

    def _start_pending_write_age_loop(self) -> None:
        """Start the pending-write age gauge loop on the API server only (k8s#1675)."""
        if not constants.ENABLE_API:
            return
        if self.pending_write_age_task and not self.pending_write_age_task.done():
            return
        self.pending_write_age_task = asyncio.create_task(
            self._run_pending_write_age_loop()
        )

    async def stop(self) -> None:
        """Stop all application components."""
        logger.info("Stopping Petrosa Data Manager")
        self.running = False
        # Cancel the startup retry first: it may publish or leave behind a
        # manager, and the shutdown below must see the final one.
        await self._cancel_database_retry()
        if self._ttl_coverage_retry_task:
            self._ttl_coverage_retry_task.cancel()
            try:
                await self._ttl_coverage_retry_task
            except asyncio.CancelledError:
                pass
            self._ttl_coverage_retry_task = None
        if self.mysql_server_status_task:
            self.mysql_server_status_task.cancel()
            try:
                await self.mysql_server_status_task
            except asyncio.CancelledError:
                pass
            self.mysql_server_status_task = None
        if self.pending_write_age_task:
            self.pending_write_age_task.cancel()
            try:
                await self.pending_write_age_task
            except asyncio.CancelledError:
                pass
            self.pending_write_age_task = None
        if self.mongo_data_size_task:
            self.mongo_data_size_task.cancel()
            try:
                await self.mongo_data_size_task
            except asyncio.CancelledError:
                pass
            self.mongo_data_size_task = None
        if self.klines_retention_task:
            self.klines_retention_task.cancel()
            try:
                await self.klines_retention_task
            except asyncio.CancelledError:
                pass
            self.klines_retention_task = None
        if self.db_manager:
            await self.db_manager.shutdown()
            logger.info("Database connections closed")
        if self.klines_daily_gaps_task:
            self.klines_daily_gaps_task.cancel()
            try:
                await self.klines_daily_gaps_task
            except asyncio.CancelledError:
                pass
            self.klines_daily_gaps_task = None
        if self.klines_freshness_task:
            self.klines_freshness_task.cancel()
            try:
                await self.klines_freshness_task
            except asyncio.CancelledError:
                pass
            self.klines_freshness_task = None
        if self.klines_completeness_task:
            self.klines_completeness_task.cancel()
            try:
                await self.klines_completeness_task
            except asyncio.CancelledError:
                pass
            self.klines_completeness_task = None
        if self._summary_task:
            self._summary_task.cancel()
            try:
                await self._summary_task
            except asyncio.CancelledError:
                pass
            self._summary_task = None
        SUMMARY.emit(force=True)
        if self.loop_lag_monitor_task:
            self.loop_lag_monitor_task.cancel()
            try:
                await self.loop_lag_monitor_task
            except asyncio.CancelledError:
                pass
            self.loop_lag_monitor_task = None
        self._shutdown_event.set()

        # Flush telemetry first
        try:
            from petrosa_otel import flush_telemetry

            flush_telemetry()
            logger.info("✅ Telemetry flushed")
        except ImportError:
            pass

        # Stop the continuous candle warm-up scheduler (#319) before leader
        # election goes away, so the loop exits on its own flag rather than
        # discovering a dead LeaderElectionManager mid-cycle.
        if self.candle_warmup_scheduler:
            try:
                await self.candle_warmup_scheduler.stop()
                logger.info("Candle warm-up scheduler stopped")
            except Exception as e:
                logger.warning(f"Error stopping candle warm-up scheduler: {e}")

        if self.ledger_tieout_scheduler:
            try:
                await self.ledger_tieout_scheduler.stop()
                logger.info("Ledger tie-out scheduler stopped")
            except Exception as e:
                logger.warning(f"Error stopping ledger tie-out scheduler: {e}")

        if self.report_precomputer:
            await self.report_precomputer.stop()
            self.report_precomputer = None
            from data_manager import api

            api.app.report_precomputer = None

        # Stop leader election
        if self.leader_election:
            await self.leader_election.stop()
            logger.info("Leader election stopped")

        # Unwire operator-route NATS publishers (#197 AC5). Done BEFORE
        # consumer.stop() closes the underlying nats_client.nc so a late
        # in-flight accept/reject request gets `publisher is None` (graceful
        # no-op) instead of a publish() against a half-closed connection.
        self._unwire_route_publishers()

        # Stop consumer
        if self.consumer:
            await self.consumer.stop()
            logger.info("Consumer stopped")

        # Stop intent consumer
        if self.intent_consumer:
            await self.intent_consumer.stop()
            logger.info("Intent consumer stopped")

        # Stop decision consumer
        if self.decision_consumer:
            await self.decision_consumer.stop()
        if getattr(self, "llm_call_record_consumer", None) is not None:
            await self.llm_call_record_consumer.stop()
            logger.info("Decision consumer stopped")

        # Stop alert dispatcher (#183)
        if self.alert_dispatcher:
            await self.alert_dispatcher.stop()
            logger.info("Alert dispatcher stopped")

        # Stop execution events consumer
        if self.execution_events_consumer:
            await self.execution_events_consumer.stop()
            logger.info("Execution events consumer stopped")

        # Stop pnl consumer (P0.2d)
        if self.pnl_consumer:
            await self.pnl_consumer.stop()
            logger.info("Pnl consumer stopped")

        # Stop API server
        if self.api_server_task:
            self.api_server_task.cancel()
            try:
                await self.api_server_task
            except asyncio.CancelledError:
                pass
            logger.info("API server stopped")

        logger.info("Petrosa Data Manager stopped")

    async def _run_api_server(self) -> None:
        """Run FastAPI server."""
        logger.info(f"Starting API server on {constants.API_HOST}:{constants.API_PORT}")

        # Create app and set database manager reference
        app = create_app()
        from data_manager import api
        from data_manager.api.routes import backfill, config, ingest, service_config

        # Never publish self.db_manager here: start() assigns it before initialize() finishes, and
        # this task can run in between (#829: the copy worker saw Mongo without MySQL). start() and
        # the DB retry publish it once it is initialized; reuse what is already published.
        published = api.app.db_manager
        backfill.backfill_orchestrator = getattr(self, "backfill_orchestrator", None)
        if published is not None:
            config.set_database_manager(published)
            service_config.set_database_manager(published)
            ingest.set_database_manager(published)

        # Initialize and set configuration rate limiter
        try:
            from petrosa_otel import ConfigRateLimiter

            if ConfigRateLimiter:
                mongodb_client = (
                    self.db_manager.mongodb_adapter
                    if self.db_manager
                    and getattr(self.db_manager, "mongodb_adapter", None)
                    else None
                )
                if mongodb_client is not None:
                    # data-manager#302 AC (env kill-switch): the
                    # `config_rate_limits` collection's TTL index was found
                    # live-applied nowhere (see docs/readerless-collections-
                    # audit-2026-09-15.md); mirror the `alerts`/`signals`
                    # kill-switch pattern so this service's own writer can be
                    # disabled via config + restart, no code change, while
                    # `check_rate_limit` continues to no-op-allow per
                    # `ConfigRateLimiter(enabled=False)`'s documented behavior.
                    rate_limit_enabled = (
                        os.getenv("CONFIG_RATE_LIMIT_ENABLED", "true").lower() == "true"
                    )
                    rate_limiter = ConfigRateLimiter(
                        mongodb_client=mongodb_client,
                        service_name="data-manager",
                        per_agent_limit=int(
                            os.getenv("CONFIG_RATE_LIMIT_PER_AGENT", "10")
                        ),
                        cooldown_seconds=int(
                            os.getenv("CONFIG_RATE_LIMIT_COOLDOWN", "300")
                        ),
                        enabled=rate_limit_enabled,
                    )
                    app.state.rate_limiter = rate_limiter
                    logger.info(
                        "✅ Configuration rate limiter initialized (enabled=%s)",
                        rate_limit_enabled,
                    )
                else:
                    logger.warning(
                        "Database manager or MongoDB adapter not available; "
                        "skipping configuration rate limiter initialization."
                    )
        except ImportError:
            logger.warning(
                "petrosa_otel not found, skipping rate limiter initialization."
            )

        config = uvicorn.Config(
            app,
            host=constants.API_HOST,
            port=constants.API_PORT,
            log_level=constants.LOG_LEVEL.lower(),
            access_log=True,
        )
        server = uvicorn.Server(config)

        try:
            await server.serve()
        except asyncio.CancelledError:
            logger.info("API server task cancelled")

    async def _run_auditor(self) -> None:
        """Run data auditor in background."""
        if not constants.ENABLE_AUDITOR:
            logger.info("Auditor is disabled")
            return

        if not await self._wait_for_database("auditor"):
            return

        # Check database health before starting
        if not self.db_manager.mongo_healthy():
            self._component_up("auditor", False)
            logger.warning(
                "Auditor not started: Database connections not healthy. "
                "This is expected if databases are not yet configured."
            )
            return

        logger.info("Starting auditor background worker")

        self._set_audit_scheduler_health_reference(None)

        # Import here to avoid circular dependency
        from data_manager.auditor.scheduler import AuditScheduler

        # Per #634: pass the NATS wrapper to the scheduler so both the
        # P2.1 evaluator framework (NatsVerdictPublisher.publish) and the
        # StreamingGapDetector (is_connected / connect / subscribe) receive
        # an object with the contract they expect.  The wrapper satisfies
        # both consumers; passing the raw ``.nc`` client broke the
        # detector because ``nats.aio.client.Client.is_connected`` is a
        # bool property, not a callable method.  Fall back to ``None``
        # when the consumer hasn't connected (e.g. local dev without a
        # broker) — the scheduler then runs without publishing, which is
        # safe and was the legacy behavior.
        auditor_nats_client = _resolve_auditor_nats_client(self.consumer)

        # Per petrosa-data-manager#317 AC4: wire the analytics bridge
        # (BackfillTrigger) so evaluator verdicts can trigger backfill
        # requests. Import here to avoid circular dependency at module load.
        from data_manager.services.backfill_trigger import BackfillTrigger  # noqa: F401

        backfill_trigger: BackfillTrigger | None = None
        try:
            audit_scheduler = AuditScheduler(
                self.db_manager,
                leader_election=self.leader_election,
                backfill_orchestrator=self.backfill_orchestrator,
                nats_client=auditor_nats_client,
                backfill_queue=self.backfill_queue,
            )

            # Wire the analytics bridge (BackfillTrigger) so evaluator
            # verdicts can trigger backfill requests. The trigger is
            # started alongside the audit scheduler and runs for the
            # lifetime of the auditor subsystem.
            backfill_trigger = BackfillTrigger(
                self.db_manager,
                backfill_orchestrator=self.backfill_orchestrator,
                backfill_queue=self.backfill_queue,
            )
            await backfill_trigger.start()

            self._set_audit_scheduler_health_reference(audit_scheduler)
            self._component_up("auditor", True)
            await audit_scheduler.start()
        except Exception as e:
            logger.error(f"Error in auditor: {e}", exc_info=True)
        finally:
            self._component_up("auditor", False)
            self._set_audit_scheduler_health_reference(None)
            if backfill_trigger is not None:
                await backfill_trigger.stop()

        logger.info("Auditor stopped")

    async def _run_ingest_evaluator_loop(self) -> None:
        """Periodic tick loop for the P2.2 ingest evaluator (#593).

        Runs the evaluator at roughly half the silence threshold so
        the silence detector commits its post-hysteresis verdict
        within the NFR-R1 detection-time window.
        """
        from data_manager.auditor.ingest_evaluator import (
            DEFAULT_SILENCE_THRESHOLD_S,
        )

        interval = max(
            5,
            int(
                getattr(
                    constants,
                    "INGEST_EVALUATOR_TICK_INTERVAL",
                    DEFAULT_SILENCE_THRESHOLD_S // 2,
                )
            ),
        )
        logger.info(f"Ingest evaluator loop started (interval={interval}s)")
        while self.running:
            try:
                await asyncio.sleep(interval)
                if self.ingest_evaluator is not None:
                    await self.ingest_evaluator.tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(f"Ingest evaluator tick failed: {exc}")
        logger.info("Ingest evaluator loop stopped")

    async def _run_execution_evaluator_loop(self) -> None:
        """Periodic tick loop for the P2.4 execution evaluator (#595).

        Cadence is half of the error-rate window by default so a
        committed-unhealthy verdict surfaces within roughly one
        detection-time budget after the underlying anomaly begins.
        """
        interval = max(
            5,
            int(
                getattr(
                    constants,
                    "EXECUTION_EVALUATOR_TICK_INTERVAL",
                    150,
                )
            ),
        )
        logger.info(f"Execution evaluator loop started (interval={interval}s)")
        while self.running:
            try:
                await asyncio.sleep(interval)
                if self.execution_evaluator is not None:
                    await self.execution_evaluator.tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(f"Execution evaluator tick failed: {exc}")
        logger.info("Execution evaluator loop stopped")

    async def _run_audit_evaluator_loop(self) -> None:
        """Periodic tick loop for the P2.5 audit evaluator (#596).

        Default cadence (5 min) gives the consume-without-persist detector
        a meaningful slice between snapshots; shorter cadences cause
        oscillation when persistence batches lag receipts by one tick.
        """
        interval = max(
            5,
            int(
                getattr(
                    constants,
                    "AUDIT_EVALUATOR_TICK_INTERVAL",
                    300,
                )
            ),
        )
        logger.info(f"Audit evaluator loop started (interval={interval}s)")
        while self.running:
            try:
                await asyncio.sleep(interval)
                if self.audit_evaluator is not None:
                    await self.audit_evaluator.tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(f"Audit evaluator tick failed: {exc}")
        logger.info("Audit evaluator loop stopped")

    async def _audit_latest_doc_source(self, collection: str):
        """Newest-document lookup for the AuditEvaluator staleness detector (#300).

        Returns the ``received_at`` (server-side persistence time — immune
        to a stale or replayed business ``timestamp``) of the newest
        document in ``collection``, or ``None`` if the collection has
        never been written or the database is unavailable. Extracted as
        its own method (rather than an inline closure in :meth:`start`)
        so it is directly unit-testable, matching the existing
        ``_seed_pnl_calculator`` / ``_run_mongo_data_size_loop`` pattern.
        """
        if not self.db_manager or not getattr(self.db_manager, "mongodb_adapter", None):
            return None

        try:
            rows = await self.db_manager.mongodb_adapter.find_filtered(
                collection,
                limit=1,
                sort_field="received_at",
                sort_order=-1,
            )
        except Exception as exc:
            logger.warning(
                "audit_staleness_lookup_failed",
                extra={"collection": collection, "error": str(exc)},
            )
            return None

        if not rows:
            return None
        newest = rows[0].get("received_at")
        if newest is None:
            return None
        if newest.tzinfo is None:
            try:
                from datetime import UTC as _UTC
            except ImportError:  # pragma: no cover — py310 compatibility
                from datetime import timezone as _tz

                _UTC = _tz.utc  # noqa: UP017
            newest = newest.replace(tzinfo=_UTC)
        return newest

    async def _seed_pnl_calculator(self, publisher) -> None:
        """Replay historical execution_events to seed the P&L calculator (#652).

        Without seeding, the first fills after a restart would mis-state
        realized P&L because the FIFO lot state would be empty. We pull
        ``PNL_PUBLISHER_SEED_DAYS`` of `execution_events` and replay them
        through `publisher.calculator.apply_fill` without publishing. The
        replay is best-effort: missing mongo (limited mode) or a query
        failure both degrade to an empty calculator, which is the same
        behavior as a true cold start with no prior history.
        """
        from datetime import datetime, timedelta

        try:
            from datetime import UTC
        except ImportError:  # Python 3.10 compatibility
            from datetime import timezone

            UTC = timezone.utc  # noqa: UP017

        if not self.db_manager or not getattr(self.db_manager, "mongodb_adapter", None):
            logger.info(
                "pnl_publisher_seed_skipped",
                extra={"reason": "no_mongodb_adapter"},
            )
            return

        end = datetime.now(UTC)
        start = end - timedelta(days=constants.PNL_PUBLISHER_SEED_DAYS)
        try:
            rows = await self.db_manager.mongodb_adapter.query_range(
                "execution_events", start=start, end=end
            )
        except Exception as exc:
            logger.warning(
                "pnl_publisher_seed_failed",
                extra={"error": str(exc), "days": constants.PNL_PUBLISHER_SEED_DAYS},
            )
            return

        applied = publisher.replay_history(rows)
        logger.info(
            "pnl_publisher_seed_complete",
            extra={
                "rows_scanned": len(rows),
                "fills_applied": applied,
                "days": constants.PNL_PUBLISHER_SEED_DAYS,
            },
        )

    async def _run_analytics(self) -> None:
        """Run analytics engine in background."""
        if not constants.ENABLE_ANALYTICS:
            logger.info("Analytics is disabled")
            return

        if not await self._wait_for_database("analytics"):
            return

        # Check database health before starting
        if not self.db_manager.mongo_healthy():
            self._component_up("analytics", False)
            logger.warning(
                "Analytics not started: Database connections not healthy. "
                "This is expected if databases are not yet configured."
            )
            return

        logger.info("Starting analytics background worker")

        # Import here to avoid circular dependency
        from data_manager.analytics.scheduler import AnalyticsScheduler

        try:
            analytics_scheduler = AnalyticsScheduler(self.db_manager)
            self._component_up("analytics", True)
            await analytics_scheduler.start()
        except Exception as e:
            logger.error(f"Error in analytics: {e}", exc_info=True)
        finally:
            self._component_up("analytics", False)

        logger.info("Analytics stopped")

    async def _run_drawdown_scheduler(self) -> None:
        """Periodic drawdown-vs-envelope check (P4.2, #602; FR30).

        Iterates known strategies on each tick, computes current
        drawdown against the latest characterization envelope, and
        emits a breach event on ``alerts.portfolio.drawdown.breach.{sid}``
        (petrosa-cio#215 — renamed from ``portfolio.drawdown.breach.{sid}``,
        which had zero subscribers) so CIO's ``alerts.>`` consumer can
        forward it to Telegram. Healthy ticks do not publish — only
        envelope breaches do.

        Surfaced as the FR30 production-wiring gap by the 2026-05-22
        reality-check audit (see prd-reality-check-2026-05-22.md).
        """
        if not await self._wait_for_database("drawdown_scheduler"):
            return
        if not getattr(self.db_manager, "mongodb_adapter", None):
            self._component_up("drawdown_scheduler", False)
            logger.warning("DrawdownScheduler not started: no mongodb_adapter")
            return

        if not self.db_manager.mongo_healthy():
            self._component_up("drawdown_scheduler", False)
            logger.warning("DrawdownScheduler not started: databases not healthy")
            return

        # Import here to avoid circular dependency at module load.
        from data_manager.db.repositories.characterization_repository import (
            CharacterizationRepository,
        )
        from data_manager.portfolio.drawdown_scheduler import (
            DrawdownScheduler,
        )

        # Same lazy-extraction pattern used by the audit scheduler:
        # the breach publisher tolerates a None client (logs + drops
        # without raising), so local-dev without a broker is safe.
        drawdown_nats_client = None
        if self.consumer is not None and getattr(self.consumer, "nats_client", None):
            drawdown_nats_client = getattr(self.consumer.nats_client, "nc", None)

        try:
            char_repo = CharacterizationRepository(
                mysql_adapter=None,
                mongodb_adapter=self.db_manager.mongodb_adapter,
            )
            scheduler = DrawdownScheduler(
                mongodb_adapter=self.db_manager.mongodb_adapter,
                characterization_repository=char_repo,
                nats_client=drawdown_nats_client,
            )
            await scheduler.start()
            self._component_up("drawdown_scheduler", True)
            logger.info(
                "drawdown_scheduler_started",
                extra={"interval_seconds": 300},
            )
        except Exception as e:
            self._component_up("drawdown_scheduler", False)
            logger.error(f"Error in DrawdownScheduler: {e}", exc_info=True)

    async def _run_ledger_tieout_scheduler(self) -> None:
        if not constants.LEDGER_TIEOUT_SCHEDULER_ENABLED:
            logger.info("Ledger tie-out scheduler is disabled")
            return
        if not await self._wait_for_database("ledger_tieout"):
            return
        if not self.db_manager.mysql_adapter:
            self._component_up("ledger_tieout", False)
            logger.warning("Ledger tie-out scheduler not started: no mysql_adapter")
            return

        from data_manager.db.repositories.ledger_repository import LedgerRepository
        from data_manager.services.ledger_tieout_scheduler import (
            LedgerTieoutScheduler,
        )

        try:
            repository = LedgerRepository(
                mysql_adapter=self.db_manager.mysql_adapter,
                mongodb_adapter=getattr(self.db_manager, "mongodb_adapter", None),
            )
            self.ledger_tieout_scheduler = LedgerTieoutScheduler(
                repository=repository,
                leader_election=self.leader_election,
            )
            await self.ledger_tieout_scheduler.start()
            self._component_up("ledger_tieout", True)
        except Exception as exc:  # noqa: BLE001
            self._component_up("ledger_tieout", False)
            logger.error(
                "Error starting ledger tie-out scheduler: %s", exc, exc_info=True
            )

    async def _run_candle_warmup_scheduler(self) -> None:
        """Continuous candle warm-up backfill (petrosa-data-manager#319).

        #275's warm-up backfill only ever ran once, at the #274 cutover, so
        gaps opened afterwards were never refilled and the ``candles_*``
        collections silently went shallow/stale. This task re-runs that exact
        backfill on a cadence, skipping every collection that still passes the
        #275 readiness gate.

        Opt-in (``ENABLE_CANDLE_WARMUP_SCHEDULER``) because it writes to
        MongoDB, and leader-elected so replicas do not double-write. Failures
        are isolated inside the scheduler; this wrapper is defense-in-depth so
        an unexpected error cannot take the process down.
        """
        if not constants.ENABLE_CANDLE_WARMUP_SCHEDULER:
            logger.info("Candle warm-up backfill scheduler is disabled")
            return

        if not await self._wait_for_database("candle_warmup"):
            return

        if not self.db_manager.mongo_healthy():
            logger.warning(
                "Candle warm-up scheduler starting while database connections are "
                "unhealthy; the scheduler will retry warm-up cycles"
            )

        from data_manager.maintenance.candle_warmup_scheduler import (
            CandleWarmupScheduler,
        )

        try:
            # The gauge follows the real state: 1 only while this pod runs
            # warm-up cycles as the leader (petrosa-data-manager#848).
            self.candle_warmup_scheduler = CandleWarmupScheduler(
                self.db_manager,
                leader_election=self.leader_election,
                on_active=lambda up: self._component_up("candle_warmup", up),
            )
            await self.candle_warmup_scheduler.start()
        except Exception as e:
            logger.error(f"Error in candle warm-up scheduler: {e}", exc_info=True)
        finally:
            self._component_up("candle_warmup", False)

        logger.info("Candle warm-up scheduler stopped")

    async def _run_strategy_stats_refresh(self) -> None:
        """Leader-only refresh of the exchange-truth strategy stats (petrosa-data-manager#842).

        Writes one ``strategy_stats_snapshots`` document per cycle; nothing changes what CIO sees until the
        ``strategy_stats_source`` switch says ``ground_truth``. The gauge follows the real state: 1 only while
        this pod refreshes as the leader.
        """
        if not await self._wait_for_database("strategy_stats_refresh"):
            return

        from data_manager.maintenance.strategy_stats_refresh import (
            StrategyStatsRefresh,
        )

        try:
            self.strategy_stats_refresh = StrategyStatsRefresh(
                self.db_manager,
                leader_election=self.leader_election,
                on_active=lambda up: self._component_up("strategy_stats_refresh", up),
            )
            await self.strategy_stats_refresh.start()
        except Exception as e:
            logger.error(f"Error in strategy stats refresh: {e}", exc_info=True)
        finally:
            self._component_up("strategy_stats_refresh", False)

    async def _run_execution_events_recopy(self) -> None:
        """Leader-only MySQL re-copy of execution_events without mysql_copied_at (petrosa-data-manager#914)."""
        if not await self._wait_for_database("execution_events_recopy"):
            return

        from data_manager.consumer.execution_events_consumer import (
            ExecutionEventsRecopy,
        )

        try:
            self.execution_events_recopy = ExecutionEventsRecopy(
                self.db_manager, leader_election=self.leader_election
            )
            await self.execution_events_recopy.start()
        except Exception as e:
            logger.error(f"Error in execution events recopy: {e}", exc_info=True)

    async def _run_mysql_archive_recopy(self) -> None:
        """Leader-only MySQL re-copy of pnl_events and funding_rates without mysql_copied_at (dm#892)."""
        if not await self._wait_for_database("mysql_archive_recopy"):
            return

        from data_manager.maintenance.mysql_archive_recopy import (
            CONVERTERS,
            MysqlArchiveRecopy,
        )

        self.mysql_archive_recopies = [
            MysqlArchiveRecopy(
                self.db_manager, collection, leader_election=self.leader_election
            )
            for collection in CONVERTERS
        ]
        results = await asyncio.gather(
            *(job.start() for job in self.mysql_archive_recopies),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.error(f"Error in MySQL archive recopy: {result}")

    async def _run_trades_recopy(self) -> None:
        """Leader-only MySQL re-copy of trades_* without mysql_copied_at (dm#893)."""
        if not await self._wait_for_database("trades_recopy"):
            return

        from data_manager.maintenance.trades_recopy import TradesRecopy

        try:
            self.trades_recopy = TradesRecopy(
                self.db_manager, leader_election=self.leader_election
            )
            await self.trades_recopy.start()
        except Exception as e:
            logger.error(f"Error in trades recopy: {e}", exc_info=True)

    async def _run_llm_call_records_copy(self) -> None:
        """Leader-only MySQL historic copy of LLM gateway call records (petrosa-data-manager#841)."""
        if not await self._wait_for_database("llm_call_records_copy"):
            return

        from data_manager.maintenance.llm_call_records_copy import LlmCallRecordsCopy

        try:
            self.llm_call_records_copy = LlmCallRecordsCopy(
                self.db_manager, leader_election=self.leader_election
            )
            await self.llm_call_records_copy.start()
        except Exception as e:
            logger.error(f"Error in llm call records copy: {e}", exc_info=True)

    async def _run_mongo_data_size_loop(self) -> None:
        """Periodic MongoDB logical-data-size gauge refresh (dm#248).

        Producer half of the Atlas M0 data-size leading-indicator alert
        (petrosa_k8s#905 / dm#244 AC6). Refreshes
        the ``data_manager_mongo_data_size_bytes`` cache from ``dbStats().dataSize``
        every ``MONGO_DATA_SIZE_REFRESH_INTERVAL`` seconds; the OTLP
        ObservableGauge then exports it into Grafana Cloud (dm#252 — the
        prometheus_client :9090 registry is NOT scraped there).

        The refresh is failure-isolated inside
        :func:`refresh_mongo_data_size` (a Mongo error leaves the last-known
        value and bumps ``..._scrape_errors_total``); the extra try/except
        here is defense-in-depth so a genuinely unexpected error can never
        kill the loop.
        """
        if not constants.ENABLE_MONGO_DATA_SIZE_GAUGE:
            logger.info("Mongo data-size gauge disabled")
            return

        from data_manager.maintenance.mongo_data_size_gauge import (
            refresh_mongo_data_size,
        )

        interval = max(
            10,
            int(getattr(constants, "MONGO_DATA_SIZE_REFRESH_INTERVAL", 60)),
        )
        extra_dbs = tuple(getattr(constants, "MONGO_DATA_SIZE_DATABASES", ()))
        last_wait_warning = 0.0
        started = False
        while not self._shutdown_event.is_set():
            adapter = (
                getattr(self.db_manager, "mongodb_adapter", None)
                if self.db_manager
                else None
            )
            if not adapter:
                now = time.monotonic()
                if not last_wait_warning or now - last_wait_warning >= 600:
                    logger.warning("Mongo data-size gauge waiting: no mongodb_adapter")
                    last_wait_warning = now
                try:
                    await asyncio.sleep(interval)
                except asyncio.CancelledError:
                    break
                continue

            if not started:
                logger.info(
                    f"Mongo data-size gauge loop started (interval={interval}s)"
                )
                started = True
            try:
                await refresh_mongo_data_size(adapter, extra_databases=extra_dbs)
            except Exception as exc:
                logger.warning(f"Mongo data-size refresh failed: {exc}")
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
        logger.info("Mongo data-size gauge loop stopped")

    async def _run_pending_write_age_loop(self) -> None:
        """Refresh the pending-write age cache until shutdown (k8s#1675). Never raises."""
        from data_manager.db.repositories.pending_write_repository import (
            PendingWriteRepository,
        )
        from data_manager.maintenance.pending_write_age_gauge import (
            REFRESH_INTERVAL_SECONDS,
            refresh_pending_write_age,
        )

        while not self._shutdown_event.is_set():
            manager = self.db_manager
            adapter = getattr(manager, "mongodb_adapter", None) if manager else None
            if adapter:
                try:
                    repo = PendingWriteRepository(
                        getattr(manager, "mysql_adapter", None), adapter
                    )
                    await refresh_pending_write_age(repo)
                except Exception as exc:
                    logger.warning("Pending-write age refresh failed: %s", exc)
            try:
                await asyncio.sleep(REFRESH_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                break

    def shutdown(self, signum, frame):
        """Handle shutdown signal."""
        logger.info(f"Received signal {signum}, initiating shutdown")
        self._shutdown_event.set()


async def main():
    """Main application entry point."""
    # 1. Setup OpenTelemetry
    if constants.OTEL_ENABLED and setup_telemetry:
        try:
            logger.info("Initializing OpenTelemetry")
            setup_telemetry(
                service_name=constants.OTEL_SERVICE_NAME,
                service_type="async",
                enable_mysql=True,
                enable_mongodb=True,
                enable_http=True,
            )
        except Exception as e:
            logger.warning(
                f"petrosa_otel package not available or failed to initialize: {e}"
            )
        else:
            # dm#852: a silent stall of the OTLP metric export becomes a WARNING,
            # a :9090 counter and one all-thread stack dump in the pod log.
            try:
                from opentelemetry import metrics as otel_metrics

                from data_manager.observability.otel_export_watchdog import (
                    start_export_watchdog,
                )

                start_export_watchdog(otel_metrics.get_meter_provider())
            except Exception as e:
                logger.warning(f"otel export watchdog not started: {e}")

    # 3. Attach OTel logging handler LAST (after logging is configured)
    if constants.OTEL_ENABLED and attach_logging_handler:
        try:
            success = attach_logging_handler()
            if success:
                logger.info(
                    "✅ OpenTelemetry logging handler attached - logs will be exported to Grafana"
                )
            else:
                logger.error(
                    "❌ Failed to attach OpenTelemetry logging handler - logs will NOT be exported to Grafana"
                )
        except Exception as e:
            logger.error(
                f"Failed to attach OpenTelemetry logging handler: {e}", exc_info=True
            )

    app = DataManagerApp()

    # Register signal handlers
    signal.signal(signal.SIGINT, app.shutdown)
    signal.signal(signal.SIGTERM, app.shutdown)

    try:
        await app.start()
    except KeyboardInterrupt:
        logger.info("Received keyboard interrupt")
    except Exception as e:
        logger.error(f"Application error: {e}", exc_info=True)
    finally:
        await app.stop()


if __name__ == "__main__":
    asyncio.run(main())
