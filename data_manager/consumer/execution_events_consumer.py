"""Execution-events NATS consumer that persists into `execution_events` (P0.2c)."""

import asyncio
import json
import logging
import os
import time
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Any

from opentelemetry import trace
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

try:
    from petrosa_otel import (
        extract_decision_context_from_nats,
        get_meter,
        set_decision_context,
    )
except ImportError:
    from opentelemetry import metrics as _otel_metrics

    def get_meter(name: str) -> Any:
        return _otel_metrics.get_meter(name)

    def extract_decision_context_from_nats(message_dict: Any) -> dict[str, Any]:
        return {}

    def set_decision_context(span: Any, **attributes: Any) -> None:
        return None


import constants
from data_manager.api.middleware import metrics
from data_manager.consumer.nats_client import NATSClient
from data_manager.consumer.nats_metrics import record_latency, record_received
from data_manager.db.base_adapter import TemporalValueError
from data_manager.models.execution_event import ExecutionEvent, KeyedExecutionEvent
from data_manager.observability.thin_data_evidence import (
    record_execution_event_validation_error,
)
from data_manager.services.fill_dedupe import (
    POSITION_CLOSED,
    close_copy,
    close_values,
    execution_event_id,
    legacy_event_id,
    same_legacy_event,
    scoped_close_id,
)
from data_manager.utils.nats_trace_propagator import NATSTracePropagator
from data_manager.utils.retry import is_permanent_data_error

logger = logging.getLogger(__name__)

# petrosa-data-manager#925: whole regime documents (~1 KB, ~1,400 per symbol) took ~13 s per symbol
# on Atlas and timed out at 5 s. A fill stamp needs only the regime and its time fields
# (slippage_report.regime_time), newest first: 500 documents cover about a day.
_REGIME_PROJECTION = {
    "_id": 0,
    "regime": 1,
    "computed_at": 1,
    "metadata.computed_at": 1,
    "timestamp": 1,
}
_REGIME_REFRESH_LIMIT = 500
tracer = trace.get_tracer(__name__)

EXECUTION_EVENTS_COLLECTION = "execution_events"
_EXECUTION_EVENT_PRODUCER = "petrosa-tradeengine"

_meter = get_meter(__name__)
_METRIC_ATTRS = {"service": constants.OTEL_SERVICE_NAME, "consumer": "execution"}

execution_messages_received = _meter.create_counter(
    "data_manager_execution_messages_received_total",
    description="Total execution-event messages received from NATS",
)
execution_messages_persisted = _meter.create_counter(
    "data_manager_execution_messages_persisted_total",
    description="Total execution-event messages successfully persisted",
)
execution_messages_failed = _meter.create_counter(
    "data_manager_execution_messages_failed_total",
    description="Total execution-event messages that failed processing",
)
execution_processing_time = _meter.create_histogram(
    "data_manager_execution_processing_seconds",
    description="Execution-event message processing time in seconds",
    unit="s",
)

# Business metrics for the trade-audit Grafana dashboard (#256). These are
# emitted per persisted fill so the dashboard can chart fill throughput,
# realized PnL, fees, and win/loss rate straight from Prometheus instead of
# querying MongoDB through the /api/v1/trades API on every panel refresh.
_FILL_EVENT_TYPES = ("filled", "partial_fill")

_FILL_COUNTER_SPECS = (
    (
        "data_manager_execution_fills_total",
        "Total execution fill events persisted (filled / partial_fill)",
    ),
    (
        "data_manager_execution_fill_pnl_total",
        "Cumulative realized gains (positive PnL only) across persisted fills (quote currency)",
    ),
    (
        "data_manager_execution_fill_pnl_loss_total",
        "Cumulative realized losses (absolute value of negative PnL) across persisted fills (quote currency)",
    ),
    (
        "data_manager_execution_fill_fee_total",
        "Cumulative trading fees across persisted fills",
    ),
    (
        "data_manager_execution_fill_wins_total",
        "Persisted fills with positive realized PnL (win)",
    ),
    (
        "data_manager_execution_fill_losses_total",
        "Persisted fills with negative realized PnL (loss)",
    ),
)


def _create_fill_counters(meter: Any) -> tuple[Any, ...]:
    return tuple(
        meter.create_counter(name, description=description)
        for name, description in _FILL_COUNTER_SPECS
    )


(
    execution_fills_total,
    execution_fill_pnl_total,
    execution_fill_pnl_loss_total,
    execution_fill_fee_total,
    execution_fill_wins_total,
    execution_fill_losses_total,
) = _create_fill_counters(_meter)

# #889: a labelled OTel counter only appears on its first increment, so between
# a restart and the first fill there was no series at all and the
# `data-manager-no-execution-fills` alert could not tell "no fills" from
# "metric missing". Worse, `increase()` over a series first scraped at 1 reads
# 0, hiding the first fill of every label set. Pre-initializing the bounded
# label set at 0 fixes both.
#
# The label set is bounded on purpose: a fill's `symbol` and `side` are
# clamped to configured values at emission, so neither can add a free-form
# series. `symbol` is one of the configured `SUPPORTED_PAIRS` (or `other` for
# a symbol outside that list) and `side` is one of `buy` / `sell` (or `other`).
# The per-fill attributes also carry the constant `service` / `consumer`
# labels. One unlabelled series is pre-created too, so
# `data_manager_execution_fills_total` itself exists however the labelled
# series are queried. Series per counter: `1 + 3 * (len(SUPPORTED_PAIRS) + 1)`
# (28 with the default 8 pairs), i.e. 168 for the six counters. A
# PetroSa2/petrosa_k8s series-allowlist entry should use these counts; keep
# this in sync with README.md.
_FILL_SIDES = ("buy", "sell")
_OTHER_LABEL = "other"
_FILL_COUNTERS = (
    execution_fills_total,
    execution_fill_pnl_total,
    execution_fill_pnl_loss_total,
    execution_fill_fee_total,
    execution_fill_wins_total,
    execution_fill_losses_total,
)


def _supported_symbols() -> list[str]:
    return list(
        dict.fromkeys(
            pair.strip() for pair in constants.SUPPORTED_PAIRS if pair.strip()
        )
    )


def _bounded_symbol(symbol: Any) -> str:
    return (
        symbol
        if isinstance(symbol, str) and symbol in _supported_symbols()
        else _OTHER_LABEL
    )


def _bounded_side(side: Any) -> str:
    bounded = side.strip().lower() if isinstance(side, str) else ""
    return bounded if bounded in _FILL_SIDES else _OTHER_LABEL


def _fill_label_sets() -> list[dict[str, str]]:
    """The bounded fill-counter label sets: the unlabelled series first."""
    symbols = [*_supported_symbols(), _OTHER_LABEL]
    sides = (*_FILL_SIDES, _OTHER_LABEL)
    label_sets: list[dict[str, str]] = [{}]
    for symbol in symbols:
        for side in sides:
            label_sets.append({**_METRIC_ATTRS, "symbol": symbol, "side": side})
    return label_sets


def preinitialize_fill_counters(counters: Any = _FILL_COUNTERS) -> int:
    """Create every bounded fill-counter series at 0 (#889).

    Returns the number of label sets applied to each counter.
    """
    label_sets = _fill_label_sets()
    for counter in counters:
        for attrs in label_sets:
            counter.add(0, attrs)
    return len(label_sets)


preinitialize_fill_counters()


def _emit_fill_business_metrics(event: "ExecutionEvent") -> None:
    """Emit per-fill business metrics for the #256 trade-audit dashboard.

    Only fill events carry PnL/fee economics; non-fill events (placed,
    rejected) are ignored. Metric attributes are kept low-cardinality
    (symbol + side) so Prometheus series count stays bounded.
    """
    if event.event_type not in _FILL_EVENT_TYPES:
        return

    attrs = {
        **_METRIC_ATTRS,
        "symbol": _bounded_symbol(event.symbol),
        "side": _bounded_side(event.side),
    }

    execution_fills_total.add(1, attrs)

    fee = event.fee
    if fee is not None:
        execution_fill_fee_total.add(abs(float(fee)), attrs)

    pnl = event.pnl
    if pnl is not None:
        pnl_value = float(pnl)
        # An OTel Counter drops negative adds (#1134), so gains and losses go
        # to two counters. Net PnL = pnl_total - pnl_loss_total.
        if pnl_value > 0:
            execution_fill_pnl_total.add(pnl_value, attrs)
            execution_fill_wins_total.add(1, attrs)
        elif pnl_value < 0:
            execution_fill_pnl_loss_total.add(-pnl_value, attrs)
            execution_fill_losses_total.add(1, attrs)


#: Pauses before each retry of the legacy-id lookup (#1034): about 0.75 s in all, then give up.
LEGACY_LOOKUP_RETRY_DELAYS = (0.05, 0.2, 0.5)


class ExecutionEventsConsumer:
    """Subscribes to `execution.events.>` and persists each event to MongoDB.

    Mirrors `DecisionConsumer` / `IntentConsumer` exactly so that operational
    behaviour (queue sizing, worker concurrency, OTel context propagation,
    DuplicateKeyError tolerance) stays uniform across the four audit-trail
    subscribers (P0.2a/b/c/d).
    """

    def __init__(
        self,
        nats_client: NATSClient | None = None,
        db_manager: Any | None = None,
        subject: str | None = None,
        on_persisted: Any | None = None,
    ) -> None:
        self.nats_client = nats_client or NATSClient()
        self.db_manager = db_manager
        self.subject = subject or constants.NATS_EXECUTION_EVENTS_SUBJECT
        self.running = False
        self.subscription: Any = None
        self._message_queue: asyncio.Queue = asyncio.Queue(
            maxsize=constants.MESSAGE_QUEUE_SIZE
        )
        self._processing_tasks: list[asyncio.Task] = []
        self._owns_nats_client = nats_client is None
        # P4.1 (#601): after a fill is successfully persisted, this
        # awaitable is invoked with the `ExecutionEvent`. The hook is
        # responsible for any downstream side-effects (publishing
        # `pnl.events.<strategy_id>` in the production wiring).
        # Optional so this consumer remains usable in isolation.
        self._on_persisted = on_persisted
        # Set by `_persist`: True only when a fresh document was inserted
        # (False on DuplicateKeyError replay). Gates the #256 business
        # metrics so redelivery does not double-count PnL/fees.
        self._last_persist_was_insert = False
        self._mysql_persist_tasks: set[asyncio.Task[Any]] = set()
        self._regime_cache: dict[str, tuple[datetime, list[dict[str, Any]]]] = {}
        self._regime_refresh_task: asyncio.Task[Any] | None = None

    async def start(self) -> bool:
        try:
            # #889: instruments created at import are proxies when the meter
            # provider is configured later, so the zero-valued series are
            # registered here again, on the real meter, before any fill.
            preinitialize_fill_counters()
            logger.info(
                "Starting execution events consumer", extra={"subject": self.subject}
            )

            if self._owns_nats_client and not await self.nats_client.connect():
                logger.error("Failed to connect to NATS for execution events consumer")
                return False

            await self._ensure_indexes()

            self.subscription = await self.nats_client.subscribe(
                subject=self.subject,
                callback=self._on_message,
            )
            if not self.subscription:
                logger.error(
                    "Failed to subscribe to execution events subject",
                    extra={"subject": self.subject},
                )
                return False

            self.running = True
            self._regime_refresh_task = asyncio.create_task(self._refresh_regimes())
            workers = min(constants.MAX_CONCURRENT_TASKS, 5)
            for i in range(workers):
                self._processing_tasks.append(asyncio.create_task(self._worker(i)))

            logger.info(
                "Execution events consumer started",
                extra={"subject": self.subject, "workers": workers},
            )
            return True
        except Exception as e:
            logger.error(
                f"Failed to start execution events consumer: {e}", exc_info=True
            )
            return False

    async def stop(self) -> None:
        logger.info("Stopping execution events consumer")
        self.running = False

        if self._regime_refresh_task:
            self._regime_refresh_task.cancel()
            await asyncio.gather(self._regime_refresh_task, return_exceptions=True)
            self._regime_refresh_task = None

        if self._processing_tasks:
            for task in self._processing_tasks:
                task.cancel()
            await asyncio.gather(*self._processing_tasks, return_exceptions=True)

        if self._mysql_persist_tasks:
            tasks = tuple(self._mysql_persist_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._mysql_persist_tasks.clear()

        if self.subscription:
            try:
                await self.subscription.unsubscribe()
            except Exception as e:
                logger.warning(f"Error unsubscribing execution events consumer: {e}")

        if self._owns_nats_client:
            await self.nats_client.disconnect()

        logger.info("Execution events consumer stopped")

    async def _ensure_indexes(self) -> None:
        if not self.db_manager or not getattr(self.db_manager, "mongodb_adapter", None):
            logger.warning(
                "Execution events consumer: MongoDB unavailable; persistence will no-op"
            )
            return
        try:
            await self.db_manager.mongodb_adapter.ensure_indexes(
                EXECUTION_EVENTS_COLLECTION
            )
        except Exception as e:
            logger.warning(
                f"Failed to ensure indexes for {EXECUTION_EVENTS_COLLECTION}: {e}"
            )

    async def _on_message(self, msg: Any) -> None:
        subject = getattr(msg, "subject", self.subject)
        receipt = record_received(msg, subject)
        try:
            await self._message_queue.put((msg, receipt))
        except asyncio.QueueFull:
            logger.warning("Execution events queue full; dropping message")
            execution_messages_failed.add(
                1, {**_METRIC_ATTRS, "error_type": "queue_full"}
            )

    async def _worker(self, worker_id: int) -> None:
        logger.info(f"Execution events worker {worker_id} started")
        try:
            while self.running:
                try:
                    async with asyncio.timeout(1.0):
                        msg, receipt = await self._message_queue.get()
                except TimeoutError:
                    continue
                try:
                    await self._process_message(msg, receipt)
                except Exception as e:
                    logger.error(
                        f"Error in execution events worker {worker_id}: {e}",
                        exc_info=True,
                    )
                    execution_messages_failed.add(
                        1, {**_METRIC_ATTRS, "error_type": "processing"}
                    )
        except asyncio.CancelledError:
            pass
        logger.info(f"Execution events worker {worker_id} stopped")

    async def _process_message(self, msg: Any, receipt: float | None = None) -> None:
        start_time = receipt if receipt is not None else time.perf_counter()
        subject = getattr(msg, "subject", self.subject)
        try:
            await self._handle_message(msg, subject, start_time)
        finally:
            record_latency(start_time, subject)

    async def _handle_message(self, msg: Any, subject: str, start_time: float) -> None:
        try:
            data = json.loads(msg.data.decode())
        except (json.JSONDecodeError, AttributeError) as e:
            logger.error(f"Failed to decode execution event message: {e}")
            record_execution_event_validation_error(
                producer=_EXECUTION_EVENT_PRODUCER,
                subject=subject,
                validation_field="json",
            )
            execution_messages_failed.add(
                1, {**_METRIC_ATTRS, "error_type": "json_decode"}
            )
            return

        execution_messages_received.add(1, {**_METRIC_ATTRS, "subject": subject})

        with NATSTracePropagator.create_span_from_message(
            tracer,
            data,
            "persist_execution_event",
            span_kind=trace.SpanKind.CONSUMER,
        ) as span:
            span.set_attribute("messaging.destination", subject)

            payload_is_object = isinstance(data, dict)
            event = ExecutionEvent.from_nats_message(
                data if payload_is_object else {}, subject=subject
            )
            if event is None:
                validation_field = (
                    "payload"
                    if not payload_is_object
                    else ExecutionEvent.validation_error_field(data) or "timestamp"
                )
                span.set_attribute("message.invalid", True)
                record_execution_event_validation_error(
                    producer=_EXECUTION_EVENT_PRODUCER,
                    subject=subject,
                    validation_field=validation_field,
                )
                logger.warning(
                    "invalid_execution_event_received",
                    extra={
                        "producer": _EXECUTION_EVENT_PRODUCER,
                        "subject": subject,
                        "validation_field": validation_field,
                    },
                )
                execution_messages_failed.add(
                    1, {**_METRIC_ATTRS, "error_type": "invalid_payload"}
                )
                return

            # Span attribute names match the cross-service identifier contract;
            # `execution.event_type` is consumed by the audit evaluator (FR22).
            span.set_attribute("decision.decision_id", event.decision_id)
            span.set_attribute("execution.event_type", event.event_type)
            span.set_attribute("execution.order_id", event.order_id)

            decision_attrs: dict[str, Any] = {
                "decision_id": event.decision_id,
                "strategy_id": event.strategy_id,
            }
            if event.symbol:
                decision_attrs["symbol"] = event.symbol
            embedded_ctx = extract_decision_context_from_nats(data)
            for k, v in embedded_ctx.items():
                decision_attrs.setdefault(k, v)
            set_decision_context(span, **decision_attrs)

            log_extra = {
                "subject": subject,
                "decision_id": event.decision_id,
                "strategy_id": event.strategy_id,
                "order_id": event.order_id,
                "event_type": event.event_type,
            }

            persisted = await self._persist(event)
            if persisted:
                execution_messages_persisted.add(1, _METRIC_ATTRS)
                if self._last_persist_was_insert:
                    _emit_fill_business_metrics(event)
                logger.info("execution_event_persisted", extra=log_extra)
                span.set_status(trace.Status(trace.StatusCode.OK))
                # P4.1 (#601): hand the just-persisted event to the
                # optional `on_persisted` hook (the production wiring
                # publishes pnl.events on fills). Hook errors must NOT
                # poison the consumer's main path.
                # Every pod sees every event and keeps its own live state, so the hook runs on a fresh insert
                # and on a duplicate key alike; the P&L hook drops an event id it already booked (#1034).
                if self._on_persisted is not None:
                    try:
                        await self._on_persisted(event)
                    except Exception as hook_exc:
                        logger.warning(
                            "execution_event_on_persisted_hook_failed",
                            extra={
                                **log_extra,
                                "error": str(hook_exc),
                            },
                        )
            else:
                execution_messages_failed.add(
                    1, {**_METRIC_ATTRS, "error_type": "persistence"}
                )
                logger.warning("execution_event_persistence_skipped", extra=log_extra)
                span.set_attribute("persistence.skipped", True)

            execution_processing_time.record(
                time.perf_counter() - start_time, _METRIC_ATTRS
            )

    async def _persist(self, event: ExecutionEvent) -> bool:
        self._last_persist_was_insert = False
        adapter = (
            getattr(self.db_manager, "mongodb_adapter", None)
            if self.db_manager
            else None
        )
        if adapter is None or getattr(adapter, "db", None) is None:
            return False
        try:
            copies = close_copy(event) if event.event_type == POSITION_CLOSED else None
            if copies is not None:
                pnl, fee = close_values(copies)
                event = event.model_copy(update={"pnl": pnl, "fee": fee})
            doc = event.model_dump(exclude_none=True)
            if event.event_type in _FILL_EVENT_TYPES and event.symbol:
                try:
                    regime = await self._regime_at_fill(
                        event.symbol, event.fill_time or event.timestamp
                    )
                    if regime and regime != "no_regime":
                        event.payload.setdefault("regime_at_fill", regime)
                        doc = event.model_dump(exclude_none=True)
                except Exception:
                    logger.warning("Could not stamp regime on fill", exc_info=True)
            doc["_id"] = execution_event_id(event)
            if copies is not None and scoped_close_id(doc):
                doc["close_copies"] = copies  # the other copy is added to it (#1165)
            doc = adapter._prepare_for_bson(doc)
            try:
                from pymongo.errors import DuplicateKeyError
            except ImportError:  # pragma: no cover - pymongo ships with motor
                DuplicateKeyError = Exception  # type: ignore[assignment, misc]
            # An order-level fill and the per-trade fills of the same order are all stored (and copied to
            # MySQL); readers book the order once through fill_dedupe, so no check-then-write race (#1034).
            collection = adapter.db[EXECUTION_EVENTS_COLLECTION]
            legacy = await self._stored_under_legacy_id(collection, doc)
            if legacy is None:
                # The lookup kept failing. The insert-failure path only logs and drops (core NATS, no
                # redelivery), so store the event under its new id with a flag instead of losing it: the read
                # path keeps one row per trade or close, and the publisher seeds legacy trade ids (#1034, #1161).
                execution_messages_failed.add(
                    1, {**_METRIC_ATTRS, "error_type": "legacy_lookup"}
                )
                logger.warning(
                    "execution_event_legacy_lookup_failed",
                    extra={"order_id": event.order_id, "event_type": event.event_type},
                )
                event.payload["legacy_check_failed"] = True
                doc.setdefault("payload", {})["legacy_check_failed"] = True
            if legacy:
                # Stored under its old id (a fill before #1034, a close before #1161) and delivered again after
                # the rollout: already stored. Its copy to MySQL keeps the old id too.
                self._last_persist_was_insert = False
                return True
            try:
                await collection.insert_one(doc)
                self._last_persist_was_insert = True
                self._schedule_mysql_persist(event, doc["_id"])
                return True
            except DuplicateKeyError:
                self._last_persist_was_insert = False
                logger.debug(
                    "execution_event_already_persisted",
                    extra={"order_id": event.order_id, "event_type": event.event_type},
                )
                merged = False
                if "close_copies" in doc:
                    stored = await self._merge_close_copy(collection, doc)
                    merged = bool(stored.get("close_merged"))
                    event = _event_of(stored)
                self._schedule_mysql_persist(event, doc["_id"], merged)
                return True
        except Exception as e:
            logger.error(
                f"Failed to persist execution event "
                f"{event.order_id}:{event.event_type}: {e}"
            )
            return False

    @staticmethod
    async def _merge_close_copy(collection: Any, doc: dict[str, Any]) -> dict[str, Any]:
        """Add this copy of a close to the stored one and return the stored document (#1165).

        The first event of each copy stays, so the other copy read here cannot change and two consumers write the
        same values. One update sets the values and drops the MySQL stamp: until the MySQL row is written again,
        ``ExecutionEventsRecopy`` sees the close as not copied. A close stored without ``close_copies`` (before
        #1165, or by a pod of the old version) is not changed.
        """
        stored = await collection.find_one({"_id": doc["_id"]})
        if stored is None:
            raise RuntimeError(f"close {doc['_id']} exists but could not be read")
        ((name, values),) = doc["close_copies"].items()
        if not stored.get("close_copies"):
            return dict(stored)
        pnl, fee = close_values({**stored["close_copies"], name: values})
        known = {k: v for k, v in (("pnl", pnl), ("fee", fee)) if v is not None}
        final = await collection.find_one_and_update(
            {"_id": doc["_id"], f"close_copies.{name}": {"$exists": False}},
            {
                "$set": {f"close_copies.{name}": values, "close_merged": True, **known},
                "$unset": {"mysql_copied_at": ""},
            },
            return_document=ReturnDocument.AFTER,
        )
        # None: an event of this copy is stored already, so its values are the ones that count.
        return dict(final or await collection.find_one({"_id": doc["_id"]}) or stored)

    @staticmethod
    async def _stored_under_legacy_id(
        collection: Any, doc: dict[str, Any]
    ) -> bool | None:
        """True when this fill or close is already stored under its old ``order_id:event_type`` id.

        None when the lookup still fails after the short bounded retries.

        See ``same_legacy_event`` for what counts as the same event.
        shortcut: one extra read per fill and close; drop this once no event stored under an old id can be
        redelivered.
        """
        legacy_id = legacy_event_id(doc)
        if legacy_id is None:
            return False
        legacy: Any = None
        for attempt, delay in enumerate((0.0, *LEGACY_LOOKUP_RETRY_DELAYS)):
            if delay:
                await asyncio.sleep(delay)
            try:
                legacy = await collection.find_one({"_id": legacy_id})
                break
            except Exception:
                logger.warning(
                    "legacy event lookup failed (attempt %d)",
                    attempt + 1,
                    exc_info=True,
                )
        else:
            return None
        return same_legacy_event(legacy, doc)

    async def _regime_at_fill(self, symbol: str, when: Any) -> str | None:
        """Stamp the regime without querying Mongo for every fill."""
        cached = self._regime_cache.get(symbol)
        if cached is None:
            return None
        from data_manager.services.slippage_report import RegimeTimeline, _when

        timestamp = _when(when) or datetime.now(UTC)
        return RegimeTimeline(cached[1]).at(timestamp)

    async def _refresh_regimes(self) -> None:
        """Refresh all regime timelines away from the fill consumer path."""
        while self.running:
            adapter = getattr(self.db_manager, "mongodb_adapter", None)
            if adapter is not None and getattr(adapter, "db", None) is not None:
                now = datetime.now(UTC)
                for symbol in constants.SUPPORTED_PAIRS:
                    try:
                        docs = await (
                            adapter.db[f"analytics_{symbol.strip()}_regime"]
                            .find({}, _REGIME_PROJECTION)
                            .sort([("_id", -1)])
                            .limit(_REGIME_REFRESH_LIMIT)
                            .to_list(length=_REGIME_REFRESH_LIMIT)
                        )
                        self._regime_cache[symbol.strip()] = (now, docs)
                    except Exception as exc:
                        # The symbol keeps its last good timeline. An Atlas error is one line;
                        # anything else keeps its traceback (review of #927).
                        logger.warning(
                            "Could not refresh regime cache for %s: %s: %s",
                            symbol,
                            type(exc).__name__,
                            exc,
                            exc_info=None if isinstance(exc, PyMongoError) else True,
                        )
            await asyncio.sleep(900)

    def _schedule_mysql_persist(
        self,
        event: ExecutionEvent,
        event_key: str | None = None,
        merged: bool = False,
    ) -> None:
        if (
            os.environ.get(
                "PETROSA_EXECUTION_EVENTS_MYSQL_PERSIST_ENABLED", "true"
            ).lower()
            == "true"
        ):
            task = asyncio.create_task(self._dual_write_mysql(event, event_key, merged))
            self._mysql_persist_tasks.add(task)
            task.add_done_callback(self._mysql_persist_tasks.discard)

    async def _dual_write_mysql(
        self,
        event: ExecutionEvent,
        event_key: str | None = None,
        merged: bool = False,
    ) -> None:
        """Copy one event to MySQL insert-only on `event_key` (the Mongo `_id`), then stamp it.

        A `merged` close replaces its row, see `copy_events_to_mysql`.
        A failure leaves the document unstamped; `ExecutionEventsRecopy` retries it (#914).
        """
        if (
            self.db_manager is None
            or getattr(self.db_manager, "mysql_adapter", None) is None
        ):
            return
        key = event_key or f"{event.order_id}:{event.event_type}"
        try:
            await copy_events_to_mysql(
                self.db_manager, [(key, event)], merged={key} if merged else ()
            )
        except Exception:
            metrics.MYSQL_PERSIST_FAILURES.labels(
                collection=EXECUTION_EVENTS_COLLECTION
            ).inc()
            logger.error(
                "MySQL execution_events dual-write failed for %s:%s",
                event.order_id,
                event.event_type,
                exc_info=True,
            )


def _event_of(document: dict[str, Any]) -> ExecutionEvent:
    """The event a stored document holds."""
    return ExecutionEvent(
        **{k: v for k, v in document.items() if k in ExecutionEvent.model_fields}
    )


class MySqlRejectedRows(RuntimeError):
    """MySQL answered and rejected rows (as opposed to being unreachable)."""


def is_permanent_row_error(exc: BaseException) -> bool:
    """True only for an error caused by the row's own data (rejected, bad value, data error).

    Everything else is transient or unknown (OperationalError, timeouts, lost connection, deadlock,
    lock wait, too many connections, open circuit breaker) and must never mark a row poison. The
    MySQL adapter wraps driver errors in DatabaseError `from` the original, so the cause chain is read.
    """
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, MySqlRejectedRows | TemporalValueError):
            return True
        cause = cause.__cause__
    return is_permanent_data_error(exc)


async def copy_events_to_mysql(
    db_manager: Any,
    keyed_events: list[tuple[str, ExecutionEvent]],
    recopy: bool = False,
    merged: Collection[str] = (),
) -> int:
    """Insert-only MySQL write on `event_key`, then stamp `mysql_copied_at` in Mongo.

    An existing MySQL row is never changed, with one exception: a close named in `merged` holds the final values
    of its two copies (`close_merged`, #1165) and replaces its row. A write of the values from before the merge is
    insert-only, so it cannot undo that, and it does not stamp a document that was merged meanwhile.
    The stamp is set only after the MySQL write returns without failures; it is kept if already present, so two
    pods can run this.
    Raises when MySQL fails: nothing is stamped then. `recopy=True` (the re-copy job only) keeps
    row-data errors out of the shared MySQL circuit breaker, which the live writers also use.
    """
    final = [item for item in keyed_events if item[0] in merged]
    if final and len(final) < len(keyed_events):
        first = [item for item in keyed_events if item[0] not in merged]
        return await copy_events_to_mysql(
            db_manager, first, recopy
        ) + await copy_events_to_mysql(db_manager, final, recopy, merged)
    rows = [
        KeyedExecutionEvent(**event.model_dump(), event_key=key)
        for key, event in keyed_events
    ]
    result = await asyncio.to_thread(
        db_manager.mysql_adapter.write,
        rows,
        EXECUTION_EVENTS_COLLECTION,
        insert_only=not final,
        natural_key="event_key",
        **({"data_errors_spare_breaker": True} if recopy else {}),
    )
    if getattr(result, "failed", 0):
        raise MySqlRejectedRows(f"MySQL write failed for {result.failed} rows")
    adapter = getattr(db_manager, "mongodb_adapter", None)
    if adapter is not None and getattr(adapter, "db", None) is not None:
        await adapter.db[EXECUTION_EVENTS_COLLECTION].update_many(
            {
                "_id": {"$in": [key for key, _ in keyed_events]},
                "mysql_copied_at": {"$exists": False},
                **({} if final else {"close_merged": {"$exists": False}}),
            },
            {"$set": {"mysql_copied_at": datetime.now(UTC)}},
        )
    return len(rows)


#: Labelled fallbacks, overridable by environment (#914).
RECOPY_INTERVAL_SECONDS = float(
    os.getenv("EXECUTION_EVENTS_RECOPY_INTERVAL_SECONDS", "300")
)
RECOPY_BATCH = int(os.getenv("EXECUTION_EVENTS_RECOPY_BATCH", "200"))
RECOPY_GRACE_SECONDS = float(os.getenv("EXECUTION_EVENTS_RECOPY_GRACE_SECONDS", "300"))
_RECOPY_MAX_TIME_MS = 10_000
#: A full batch means a backlog: the next run starts after this pause instead of the interval.
RECOPY_BACKLOG_PAUSE_SECONDS = float(
    os.getenv("EXECUTION_EVENTS_RECOPY_BACKLOG_PAUSE_SECONDS", "5")
)
#: Covers the unstamped scan. A partial index cannot (Mongo allows only `$exists: true` in a partial filter),
#: so a missing `mysql_copied_at` is the index's null key and the read is [null] x [received_at < cutoff].
RECOPY_INDEX_NAME = "mysql_copied_at_received_at"
RECOPY_INDEX_KEYS = [("mysql_copied_at", 1), ("received_at", 1)]


async def ensure_recopy_index(db_manager: Any) -> None:
    """Create the re-copy scan index on its own. A failure is an ERROR naming it and never raises."""
    try:
        collection = db_manager.mongodb_adapter.db[EXECUTION_EVENTS_COLLECTION]
        await collection.create_index(
            RECOPY_INDEX_KEYS, name=RECOPY_INDEX_NAME, background=True
        )
    except Exception as exc:
        logger.error(
            "Failed to ensure index %s on %s: %s: %s",
            RECOPY_INDEX_NAME,
            EXECUTION_EVENTS_COLLECTION,
            type(exc).__name__,
            exc,
        )


class ExecutionEventsRecopy:
    """Leader-only: copies Mongo `execution_events` without `mysql_copied_at` to MySQL (#914).

    MySQL is the permanent lake: rows are only inserted, never deleted, and only a merged close (#1165) is
    written again. A run reads at most `RECOPY_BATCH` documents older than the grace period (so the live
    dual-write is not raced), oldest `received_at` first, through the `RECOPY_INDEX_NAME` index, with no lower age limit.
    A document MySQL permanently rejects (a data error on that row) is logged once at ERROR, counted, and
    passed by a keyset cursor, however many there are; the Mongo document is not changed. A transient
    MySQL error aborts the run without marking any row.
    shortcut: the cursor is in memory, so a restart retries each poison row once; move to a Mongo
    failure mark if poison rows become common.
    """

    def __init__(self, db_manager: Any, leader_election: Any = None) -> None:
        self.db_manager = db_manager
        self.leader_election = leader_election
        self.running = False
        # Keyset cursor: every row with received_at below it is copied or poison; `_cursor_ids` are the
        # poison rows at exactly that time. Lost on restart, so a poison row is retried once then.
        self._cursor: datetime | None = None
        self._cursor_ids: set[str] = set()
        # Poison rows without `received_at`, read by the timestamp fallback (#893).
        # shortcut: in memory and unbounded; fine while poison rows are rare, as for `_cursor_ids`.
        self._fallback_skip: set[str] = set()
        self._pending_poison: list[tuple[str, Any, str, Exception]] = []
        self._received_at: dict[str, Any] = {}
        self._last_read = 0
        self._merged: set[str] = set()  # the merged closes of this run

    def _is_leader(self) -> bool:
        if not self.leader_election:
            return True
        return bool(getattr(self.leader_election, "is_leader", False))

    def _poison(self, key: str, reason: str, exc: Exception) -> None:
        # Left unstamped; the cursor moves past it when the run ends, so it is logged once.
        self._pending_poison.append((key, self._received_at.get(key), reason, exc))

    def _commit_poison(self) -> None:
        """Move the keyset cursor past the poison rows found in order, log each once, count it."""
        pending, self._pending_poison = self._pending_poison, []
        for key, received_at, reason, exc in pending:
            if received_at is None:
                # Read by the timestamp fallback: skip it from now on.
                self._fallback_skip.add(key)
            else:
                if self._cursor is None or received_at > self._cursor:
                    self._cursor, self._cursor_ids = received_at, set()
                if received_at == self._cursor:
                    self._cursor_ids.add(key)
            metrics.EXECUTION_EVENTS_RECOPY_SKIPPED.labels(reason=reason).inc()
            logger.error(
                "execution_events recopy skipped %s (%s): %s: %s",
                key,
                reason,
                type(exc).__name__,
                exc,
            )

    async def _copy(self, keyed: list[tuple[str, ExecutionEvent]]) -> int:
        """Copy a batch; on a permanent data error copy row by row to find the rows MySQL rejects.

        A transient error (connection lost, timeout, deadlock, ...) aborts the run at once: no row is
        marked poison and nothing past the failure is stamped. Only a permanent error on one row
        (see `is_permanent_row_error`) makes it poison.
        """
        try:
            return await copy_events_to_mysql(
                self.db_manager, keyed, recopy=True, merged=self._merged
            )
        except Exception as batch_exc:
            if not is_permanent_row_error(batch_exc):
                raise
            copied = 0
            for item in keyed:
                try:
                    copied += await copy_events_to_mysql(
                        self.db_manager, [item], recopy=True, merged=self._merged
                    )
                except Exception as row_exc:
                    if not is_permanent_row_error(row_exc):
                        self._commit_poison()
                        raise
                    self._poison(item[0], "mysql_rejected", row_exc)
            return copied

    async def run_once(self, now: datetime | None = None) -> int:
        mongodb = self.db_manager.mongodb_adapter
        if (
            self.db_manager.mysql_adapter is None
            or getattr(mongodb, "db", None) is None
        ):
            return 0
        cutoff = (now or datetime.now(UTC)) - timedelta(seconds=RECOPY_GRACE_SECONDS)
        received_at: dict[str, Any] = {"$lt": cutoff}
        query: dict[str, Any] = {
            "mysql_copied_at": {"$exists": False},
            "received_at": received_at,
        }
        if self._cursor is not None:
            received_at["$gte"] = self._cursor
            if self._cursor_ids:
                query["_id"] = {"$nin": list(self._cursor_ids)}
        collection = mongodb.db[EXECUTION_EVENTS_COLLECTION]
        documents = await (
            collection.find(query, max_time_ms=_RECOPY_MAX_TIME_MS)
            .sort("received_at", 1)
            .batch_size(RECOPY_BATCH)
            .limit(RECOPY_BATCH)
            .to_list(length=RECOPY_BATCH)
        )
        if len(documents) < RECOPY_BATCH:
            # Documents without `received_at` (imported history) never match the scan above, so they would
            # never be stamped and the TTL could never expire them. Fall back to `timestamp` (#893).
            room = RECOPY_BATCH - len(documents)
            fallback: dict[str, Any] = {
                "mysql_copied_at": {"$exists": False},
                "received_at": None,  # missing or null: the index's null key
                "timestamp": {"$lt": cutoff},
            }
            if self._fallback_skip:
                fallback["_id"] = {"$nin": list(self._fallback_skip)}
            documents += await (
                collection.find(fallback, max_time_ms=_RECOPY_MAX_TIME_MS)
                .sort("timestamp", 1)
                .batch_size(room)
                .limit(room)
                .to_list(length=room)
            )
        self._last_read = len(documents)
        self._received_at = {str(d["_id"]): d.get("received_at") for d in documents}
        self._merged = {str(d["_id"]) for d in documents if d.get("close_merged")}
        keyed: list[tuple[str, ExecutionEvent]] = []
        invalid: list[tuple[str, Exception]] = []
        for document in documents:
            key = str(document["_id"])
            try:
                keyed.append((key, _event_of(document)))
            except Exception as exc:
                invalid.append((key, exc))
        copied = await self._copy(keyed) if keyed else 0
        for key, exc in invalid:
            self._poison(key, "invalid_document", exc)
        self._commit_poison()
        return copied

    async def start(self) -> None:
        self.running = True
        await ensure_recopy_index(self.db_manager)
        while self.running:
            if self._is_leader():
                try:
                    await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    metrics.MYSQL_PERSIST_FAILURES.labels(
                        collection=EXECUTION_EVENTS_COLLECTION
                    ).inc()
                    logger.error(
                        "execution_events recopy failed: %s: %s",
                        type(exc).__name__,
                        exc,
                    )
            await asyncio.sleep(
                RECOPY_BACKLOG_PAUSE_SECONDS
                if self._last_read >= RECOPY_BATCH
                else RECOPY_INTERVAL_SECONDS
            )
