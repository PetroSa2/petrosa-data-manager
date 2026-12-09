"""Pnl-events NATS consumer that persists into `pnl_events` (P0.2d).

Mirrors `ExecutionEventsConsumer` / `DecisionConsumer` / `IntentConsumer`
exactly so that operational behaviour (queue sizing, worker concurrency,
OTel context propagation, DuplicateKeyError tolerance) stays uniform
across the four audit-trail subscribers (P0.2a/b/c/d).

The publisher side is owned by P4.1 (P&L computation) — this subscriber
lands ahead per the operator decision on the P0.2 umbrella (#140) so the
subscription, collection, and indexes exist as soon as the publisher
ships. Until then, the consumer no-ops (no messages arrive) without
disrupting the other three subscribers.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace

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
from data_manager.consumer.execution_events_consumer import LEGACY_LOOKUP_RETRY_DELAYS
from data_manager.consumer.nats_client import NATSClient
from data_manager.consumer.nats_metrics import record_latency, record_received
from data_manager.models.pnl_event import KeyedPnlEvent, PnlEvent
from data_manager.utils.nats_trace_propagator import NATSTracePropagator

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

PNL_EVENTS_COLLECTION = "pnl_events"

_meter = get_meter(__name__)
_METRIC_ATTRS = {"service": constants.OTEL_SERVICE_NAME, "consumer": "pnl"}

pnl_messages_received = _meter.create_counter(
    "data_manager_pnl_messages_received_total",
    description="Total pnl-event messages received from NATS",
)
pnl_messages_persisted = _meter.create_counter(
    "data_manager_pnl_messages_persisted_total",
    description="Total pnl-event messages successfully persisted",
)
pnl_messages_failed = _meter.create_counter(
    "data_manager_pnl_messages_failed_total",
    description="Total pnl-event messages that failed processing",
)
pnl_processing_time = _meter.create_histogram(
    "data_manager_pnl_processing_seconds",
    description="Pnl-event message processing time in seconds",
    unit="s",
)


pnl_legacy_ambiguous = _meter.create_counter(
    "data_manager_pnl_legacy_ambiguous_total",
    description=(
        "Pnl events stored next to a doc of the other id form that could not be proven the same (#1034)"
    ),
)
#: Docs of the other id form, for one decision, kind and instant, read for the comparison.
_OTHER_FORM_MAX_DOCS = 50
#: Outcomes of the other-form lookup.
OTHER_FORM_NONE = "none"
OTHER_FORM_DUPLICATE = "duplicate"
OTHER_FORM_AMBIGUOUS = "ambiguous"
OTHER_FORM_LOOKUP_FAILED = "lookup_failed"


def other_form_verdict(candidates: list[Any], doc: dict[str, Any]) -> str:
    """How ``doc`` relates to stored docs of the other id form (#1034).

    Only an equal ``execution_event_id`` proves the same event (a duplicate). Any other doc under the shared
    decision, kind and instant may be another fill, so the event is kept and flagged as ambiguous.
    """
    ours = (doc.get("payload") or {}).get("execution_event_id")
    found = [c for c in candidates if isinstance(c, dict)]
    if not found:
        return OTHER_FORM_NONE
    for stored in found:
        theirs = (stored.get("payload") or {}).get("execution_event_id")
        if ours and theirs and ours == theirs:
            return OTHER_FORM_DUPLICATE
    return OTHER_FORM_AMBIGUOUS


class PnlConsumer:
    """Subscribes to `pnl.events.>` and persists each event to MongoDB `pnl_events`.

    The persistence path uses an `_id` composed of `decision_id` + `pnl_kind` +
    timestamp microseconds so that repeated mark-to-market snapshots for the
    same decision do not collide while still being deduplicated when the
    publisher resends the exact same event (DuplicateKeyError is tolerated
    silently).
    """

    def __init__(
        self,
        nats_client: NATSClient | None = None,
        db_manager: Any | None = None,
        subject: str | None = None,
    ) -> None:
        self.nats_client = nats_client or NATSClient()
        self.db_manager = db_manager
        self.subject = subject or constants.NATS_PNL_EVENTS_SUBJECT
        self.running = False
        self.subscription: Any = None
        self._message_queue: asyncio.Queue = asyncio.Queue(
            maxsize=constants.MESSAGE_QUEUE_SIZE
        )
        self._processing_tasks: list[asyncio.Task] = []
        self._owns_nats_client = nats_client is None
        self._mysql_persist_tasks: set[asyncio.Task[Any]] = set()

    async def start(self) -> bool:
        try:
            logger.info("Starting pnl consumer", extra={"subject": self.subject})

            if self._owns_nats_client and not await self.nats_client.connect():
                logger.error("Failed to connect to NATS for pnl consumer")
                return False

            await self._ensure_indexes()

            self.subscription = await self.nats_client.subscribe(
                subject=self.subject,
                callback=self._on_message,
            )
            if not self.subscription:
                logger.error(
                    "Failed to subscribe to pnl subject",
                    extra={"subject": self.subject},
                )
                return False

            self.running = True
            workers = min(constants.MAX_CONCURRENT_TASKS, 5)
            for i in range(workers):
                self._processing_tasks.append(asyncio.create_task(self._worker(i)))

            logger.info(
                "Pnl consumer started",
                extra={"subject": self.subject, "workers": workers},
            )
            return True
        except Exception as e:
            logger.error(f"Failed to start pnl consumer: {e}", exc_info=True)
            return False

    async def stop(self) -> None:
        logger.info("Stopping pnl consumer")
        self.running = False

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
                logger.warning(f"Error unsubscribing pnl consumer: {e}")

        if self._owns_nats_client:
            await self.nats_client.disconnect()

        logger.info("Pnl consumer stopped")

    async def _ensure_indexes(self) -> None:
        if not self.db_manager or not getattr(self.db_manager, "mongodb_adapter", None):
            logger.warning("Pnl consumer: MongoDB unavailable; persistence will no-op")
            return
        try:
            await self.db_manager.mongodb_adapter.ensure_indexes(PNL_EVENTS_COLLECTION)
        except Exception as e:
            logger.warning(f"Failed to ensure indexes for {PNL_EVENTS_COLLECTION}: {e}")

    async def _on_message(self, msg: Any) -> None:
        subject = getattr(msg, "subject", self.subject)
        receipt = record_received(msg, subject)
        try:
            await self._message_queue.put((msg, receipt))
        except asyncio.QueueFull:
            logger.warning("Pnl queue full; dropping message")
            pnl_messages_failed.add(1, {**_METRIC_ATTRS, "error_type": "queue_full"})

    async def _worker(self, worker_id: int) -> None:
        logger.info(f"Pnl worker {worker_id} started")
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
                    logger.error(f"Error in pnl worker {worker_id}: {e}", exc_info=True)
                    pnl_messages_failed.add(
                        1, {**_METRIC_ATTRS, "error_type": "processing"}
                    )
        except asyncio.CancelledError:
            pass
        logger.info(f"Pnl worker {worker_id} stopped")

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
            logger.error(f"Failed to decode pnl message: {e}")
            pnl_messages_failed.add(1, {**_METRIC_ATTRS, "error_type": "json_decode"})
            return

        pnl_messages_received.add(1, {**_METRIC_ATTRS, "subject": subject})

        with NATSTracePropagator.create_span_from_message(
            tracer,
            data,
            "persist_pnl_event",
            span_kind=trace.SpanKind.CONSUMER,
        ) as span:
            span.set_attribute("messaging.destination", subject)

            event = PnlEvent.from_nats_message(data, subject=subject)
            if event is None:
                span.set_attribute("message.invalid", True)
                logger.warning(
                    "invalid_pnl_event_received",
                    extra={"subject": subject, "raw_data": data},
                )
                pnl_messages_failed.add(
                    1, {**_METRIC_ATTRS, "error_type": "invalid_payload"}
                )
                return

            # Span attribute names match the cross-service identifier contract.
            span.set_attribute("decision.decision_id", event.decision_id)
            span.set_attribute("pnl.kind", event.pnl_kind)
            if event.order_id:
                span.set_attribute("execution.order_id", event.order_id)

            decision_attrs: dict[str, Any] = {
                "decision_id": event.decision_id,
                "strategy_id": event.strategy_id,
            }
            embedded_ctx = extract_decision_context_from_nats(data)
            for k, v in embedded_ctx.items():
                decision_attrs.setdefault(k, v)
            set_decision_context(span, **decision_attrs)

            log_extra = {
                "subject": subject,
                "decision_id": event.decision_id,
                "strategy_id": event.strategy_id,
                "pnl_kind": event.pnl_kind,
            }

            persisted = await self._persist(event)
            if persisted:
                pnl_messages_persisted.add(1, _METRIC_ATTRS)
                logger.info("pnl_event_persisted", extra=log_extra)
                span.set_status(trace.Status(trace.StatusCode.OK))
            else:
                pnl_messages_failed.add(
                    1, {**_METRIC_ATTRS, "error_type": "persistence"}
                )
                logger.warning("pnl_event_persistence_skipped", extra=log_extra)
                span.set_attribute("persistence.skipped", True)

        pnl_processing_time.record(time.perf_counter() - start_time, _METRIC_ATTRS)

    async def _persist(self, event: PnlEvent) -> bool:
        adapter = (
            getattr(self.db_manager, "mongodb_adapter", None)
            if self.db_manager
            else None
        )
        if adapter is None or getattr(adapter, "db", None) is None:
            return False

        try:
            doc = event.model_dump(exclude_none=True)
            # `_id` composes decision_id + pnl_kind + timestamp microseconds so
            # repeated mark-to-market snapshots for the same decision can coexist
            # while genuine duplicates (same kind + same instant) deduplicate.
            ts_micro = int(event.timestamp.timestamp() * 1_000_000)
            doc["_id"] = f"{event.decision_id}:{event.pnl_kind}:{ts_micro}"
            # Two fills of one decision at one instant are two rows; the same fill published by two pods is
            # one. Hashed so the key fits MySQL's event_key String(191) (#1034).
            source_id = event.payload.get("execution_event_id")
            if source_id:
                digest = hashlib.sha256(str(source_id).encode()).hexdigest()[:16]
                doc["_id"] = f"{doc['_id']}:{digest}"
            doc = adapter._prepare_for_bson(doc)
            try:
                from pymongo.errors import DuplicateKeyError
            except ImportError:  # pragma: no cover - pymongo ships with motor
                DuplicateKeyError = Exception  # type: ignore[assignment, misc]
            collection = adapter.db[PNL_EVENTS_COLLECTION]
            legacy_key = f"{event.decision_id}:{event.pnl_kind}:{ts_micro}"
            verdict = await self._other_form(collection, legacy_key, doc)
            if verdict == OTHER_FORM_DUPLICATE:
                # The same source fill is already stored under the other id form (#1034).
                logger.info(
                    "pnl_event_stored_under_legacy_id",
                    extra={
                        "decision_id": event.decision_id,
                        "pnl_kind": event.pnl_kind,
                    },
                )
                return True
            flagged = verdict in (OTHER_FORM_AMBIGUOUS, OTHER_FORM_LOOKUP_FAILED)
            if flagged:
                # A doc of the other id form shares the decision, kind and instant but cannot be proven the
                # same fill, or the lookup itself failed. Never lose a fill: store it, flagged with the reason,
                # and count it (#1034).
                for target in (doc.setdefault("payload", {}), event.payload):
                    target["legacy_ambiguous"] = True
                    target["legacy_ambiguous_reason"] = verdict
                logger.warning(
                    "pnl_event_legacy_ambiguous",
                    extra={
                        "decision_id": event.decision_id,
                        "pnl_kind": event.pnl_kind,
                        "reason": verdict,
                    },
                )
            try:
                await collection.insert_one(doc)
                if flagged:  # fresh inserts only
                    pnl_legacy_ambiguous.add(1, {**_METRIC_ATTRS, "reason": verdict})
                self._schedule_mysql_persist(event, doc["_id"])
                return True
            except DuplicateKeyError:
                logger.debug(
                    "pnl_event_already_persisted",
                    extra={
                        "decision_id": event.decision_id,
                        "pnl_kind": event.pnl_kind,
                    },
                )
                self._schedule_mysql_persist(event, doc["_id"])
                return True
        except Exception as e:
            logger.error(
                f"Failed to persist pnl event {event.decision_id}:{event.pnl_kind}: {e}"
            )
            return False

    @staticmethod
    async def _other_form(collection: Any, legacy_key: str, doc: dict[str, Any]) -> str:
        """Look for this pnl event under the other `_id` form (#1034); see ``other_form_verdict``.

        A source-linked event looks at the old ``decision:kind:timestamp_micros`` doc; an event without a
        source id looks at the source-linked docs of that same decision, kind and instant. A lookup that keeps
        failing gives ``lookup_failed``: the event is stored, flagged, so a P&L row is never lost or hidden.
        shortcut: one extra read per pnl event; drop once no pod runs the old form.
        """
        linked = bool((doc.get("payload") or {}).get("execution_event_id"))
        for attempt, delay in enumerate((0.0, *LEGACY_LOOKUP_RETRY_DELAYS)):
            if delay:
                await asyncio.sleep(delay)
            try:
                if linked:
                    found = await collection.find_one({"_id": legacy_key})
                    candidates = [found] if found else []
                else:
                    candidates = await collection.find(
                        {"_id": {"$regex": f"^{re.escape(legacy_key)}:"}}
                    ).to_list(length=_OTHER_FORM_MAX_DOCS)
                return other_form_verdict(candidates, doc)
            except Exception:
                logger.warning(
                    "pnl legacy id lookup failed (attempt %d)",
                    attempt + 1,
                    exc_info=True,
                )
        return OTHER_FORM_LOOKUP_FAILED

    def _schedule_mysql_persist(self, event: PnlEvent, doc_id: str) -> None:
        if (
            os.environ.get("PETROSA_PNL_EVENTS_MYSQL_PERSIST_ENABLED", "true").lower()
            == "true"
        ):
            task = asyncio.create_task(self._dual_write_mysql(event, doc_id))
            self._mysql_persist_tasks.add(task)
            task.add_done_callback(self._mysql_persist_tasks.discard)

    async def _dual_write_mysql(self, event: PnlEvent, doc_id: str) -> None:
        mysql_adapter = (
            getattr(self.db_manager, "mysql_adapter", None) if self.db_manager else None
        )
        if mysql_adapter is None:
            return
        try:
            # Keyed by the Mongo _id: two fills of one decision at one instant are two MySQL rows (#1034).
            keyed = KeyedPnlEvent(**event.model_dump(), event_key=doc_id)
            result = await asyncio.to_thread(
                mysql_adapter.write, [keyed], PNL_EVENTS_COLLECTION
            )
            if getattr(result, "failed", 0):
                raise RuntimeError(f"MySQL write failed for {result.failed} rows")
            # The Mongo TTL only applies once this stamp exists; a failure leaves it to the re-copy job.
            await self.db_manager.mongodb_adapter.db[PNL_EVENTS_COLLECTION].update_one(
                {"_id": doc_id, "mysql_copied_at": {"$exists": False}},
                {"$set": {"mysql_copied_at": datetime.now(UTC)}},
            )
        except Exception:
            metrics.MYSQL_PERSIST_FAILURES.labels(
                collection=PNL_EVENTS_COLLECTION
            ).inc()
            logger.error(
                "MySQL pnl_events dual-write failed for %s:%s",
                event.decision_id,
                event.pnl_kind,
                exc_info=True,
            )
