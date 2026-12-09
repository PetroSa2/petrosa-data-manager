"""Execution event model persisted to the `execution_events` audit-trail collection (P0.2c)."""

from datetime import datetime
from typing import Any

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017

from pydantic import BaseModel, Field

# `event_type` must match the publisher contract — kept as a constant set so
# we can validate without coupling to an Enum (publishers may add new ones).
KNOWN_EVENT_TYPES = {
    "placed",
    "filled",
    "rejected",
    "partial_fill",
    "position_closed",
    "position_force_closed_no_stops",
    "unattributed_exchange_close",
}

DECISION_BOUND_EVENT_TYPES = {"placed", "filled", "rejected", "partial_fill"}


class ExecutionEvent(BaseModel):
    """An `execution.events.*` NATS message persisted into `execution_events`.

    Publisher is `petrosa-tradeengine`. Aligns with the cross-service
    identifier contract (petrosa_k8s/docs/cross-service-identifier-contract.md):
    Order outcomes require `decision_id` so they can be joined back to the CIO
    decision that produced them. Close notifications may be unattributed and
    therefore carry an empty decision or order identifier.
    """

    decision_id: str = Field(default="", description="CIO decision identifier")
    strategy_id: str = Field(..., description="Strategy that produced the decision")
    order_id: str = Field(..., description="Exchange / engine order identifier")
    event_type: str = Field(
        ..., description="placed | filled | rejected | partial_fill"
    )
    timestamp: datetime = Field(..., description="Event timestamp from publisher")
    reason: str | None = Field(
        default=None, description="Structured reason (esp. for rejected / partial_fill)"
    )
    symbol: str | None = Field(default=None, description="Trading pair symbol")
    side: str | None = Field(default=None, description="buy / sell")
    qty: float | None = Field(default=None, description="Requested order quantity")
    fill_qty: float | None = Field(
        default=None, description="Filled quantity (present on filled / partial_fill)"
    )
    fill_quantity: float | None = Field(
        default=None,
        description="Alias for fill_qty (trade-audit contract #529)",
    )
    price: float | None = Field(default=None, description="Reference / fill price")
    fill_price: float | None = Field(
        default=None, description="Actual execution price (#529)"
    )
    fill_time: datetime | None = Field(
        default=None, description="Fill timestamp from publisher (#529)"
    )
    fee: float | None = Field(default=None, description="Trading fee (#529)")
    fee_asset: str | None = Field(
        default=None, description="Fee currency e.g. BNB/USDT (#529)"
    )
    pnl: float | None = Field(
        default=None, description="Realized PnL when provided by publisher (#529)"
    )
    subject: str | None = Field(default=None, description="Originating NATS subject")
    payload: dict[str, Any] = Field(
        default_factory=dict, description="Full message body (post-trace-strip)"
    )
    received_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="Subscriber persistence timestamp",
    )

    @staticmethod
    def validation_error_field(msg_data: dict[str, Any]) -> str | None:
        """Return the first missing required field for an execution event."""
        if not (msg_data.get("strategy_id") or msg_data.get("strategy")):
            return "strategy_id"
        event_type = msg_data.get("event_type")
        if not isinstance(event_type, str) or not event_type:
            return "event_type"
        if event_type in DECISION_BOUND_EVENT_TYPES:
            if not msg_data.get("decision_id"):
                return "decision_id"
            if not msg_data.get("order_id"):
                return "order_id"
        if not msg_data.get("timestamp"):
            return "timestamp"
        return None

    @staticmethod
    def from_nats_message(
        msg_data: dict[str, Any], subject: str | None = None
    ) -> "ExecutionEvent | None":
        """Parse a NATS JSON body into an ExecutionEvent. Returns None if invalid.

        Order events require `decision_id`, `strategy_id`, `order_id`,
        `event_type`, and `timestamp`. Close notifications may omit the first
        two identifiers because they can be unattributed.
        """
        decision_id = msg_data.get("decision_id")
        strategy_id = msg_data.get("strategy_id") or msg_data.get("strategy")
        order_id = msg_data.get("order_id")
        event_type = msg_data.get("event_type")
        raw_ts = msg_data.get("timestamp")

        if ExecutionEvent.validation_error_field(msg_data):
            return None

        try:
            if isinstance(raw_ts, datetime):
                ts = raw_ts if raw_ts.tzinfo else raw_ts.replace(tzinfo=UTC)
            elif isinstance(raw_ts, int | float):
                ts = datetime.fromtimestamp(float(raw_ts), tz=UTC)
            else:
                ts = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            return None

        def _maybe_float(v: Any) -> float | None:
            if v is None:
                return None
            try:
                return float(v)
            except (ValueError, TypeError):
                return None

        def _maybe_dt(v: Any) -> datetime | None:
            if v is None:
                return None
            try:
                if isinstance(v, datetime):
                    return v if v.tzinfo else v.replace(tzinfo=UTC)
                if isinstance(v, int | float):
                    epoch = float(v)
                    if epoch > 1e12:
                        epoch /= 1000.0
                    return datetime.fromtimestamp(epoch, tz=UTC)
                parsed = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
            except (ValueError, TypeError):
                return None

        fill_qty = _maybe_float(
            msg_data.get("fill_qty") or msg_data.get("fill_quantity")
        )
        fill_price = _maybe_float(msg_data.get("fill_price") or msg_data.get("price"))
        price = _maybe_float(msg_data.get("price") or msg_data.get("fill_price"))

        canonical = {
            "decision_id",
            "strategy_id",
            "strategy",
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
            "_trace_context",
            "_decision_context",
            "_otel_trace_headers",
        }
        payload = {k: v for k, v in msg_data.items() if k not in canonical}

        return ExecutionEvent(
            decision_id=str(decision_id),
            strategy_id=str(strategy_id),
            order_id=str(order_id),
            event_type=str(event_type),
            timestamp=ts,
            reason=(str(msg_data["reason"]) if msg_data.get("reason") else None),
            symbol=(str(msg_data["symbol"]) if msg_data.get("symbol") else None),
            side=(str(msg_data["side"]) if msg_data.get("side") else None),
            qty=_maybe_float(msg_data.get("qty")),
            fill_qty=fill_qty,
            fill_quantity=fill_qty,
            price=price,
            fill_price=fill_price,
            fill_time=_maybe_dt(msg_data.get("fill_time")),
            fee=_maybe_float(
                msg_data.get("fee")
                if msg_data.get("fee") is not None
                else msg_data.get("fees")
            ),
            fee_asset=(
                str(msg_data["fee_asset"]) if msg_data.get("fee_asset") else None
            ),
            pnl=_maybe_float(msg_data.get("pnl")),
            subject=subject,
            payload=payload,
        )


class KeyedExecutionEvent(ExecutionEvent):
    """An event carrying its Mongo `_id`, so the MySQL `event_key` equals it (#914, #1034)."""

    event_key: str
