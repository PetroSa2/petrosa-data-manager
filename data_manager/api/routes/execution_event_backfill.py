"""Backfill of one missing entry fill (petrosa-data-manager#1124, for petrosa-tradeengine#961).

``POST /api/v1/admin/execution-events/backfill-fill`` stores one order-level ``filled`` event that the live
consumer rejected. ``dry_run`` is true unless the caller turns it off. It refuses when any fill of the order is
already stored, so an order is never booked twice. The row keeps the ``_id`` the consumer gives an order-level
fill; the unique ``_id`` settles concurrent calls, and ``ExecutionEventsRecopy`` copies the row to MySQL with
that ``_id`` as ``event_key``.

The reply lists ``warnings`` about the order's ``placed`` event (#1126). They never refuse a call: that event may
have expired.

The live P&L book of a running pod does not see the row; it is read when the pod seeds itself at the next start.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)
from pymongo.errors import DuplicateKeyError

import constants
import data_manager.api.app as api_module
from data_manager.api.routes.position_corrections import TRADEENGINE_SERVICE_NAMES
from data_manager.api.routes.trading_state import _database_errors_as_503
from data_manager.models.execution_event import ExecutionEvent
from data_manager.services.fill_dedupe import FILL_EVENT_TYPES, execution_event_id

logger = logging.getLogger(__name__)

COLLECTION = "execution_events"
REASON = "admin_backfill"
# "operator" works only once an operator token exists in DM_SERVICE_TOKENS.
ALLOWED_SERVICES = TRADEENGINE_SERVICE_NAMES | {"operator"}

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
TradeId = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,32}$")]


def require_backfill_caller(request: Request) -> str:
    """Only a verified tradeengine or operator caller, in every auth mode that checks tokens."""
    verified = getattr(request.state, "gateway_auth_verified", False)
    service = getattr(request.state, "gateway_service", "none")
    if not verified or service not in ALLOWED_SERVICES:
        raise HTTPException(
            status_code=403, detail="verified tradeengine or operator service required"
        )
    return str(service)


class FillBackfill(BaseModel):
    """The whole order as one fill: total quantity, average price, summed fee."""

    model_config = ConfigDict(extra="forbid")

    order_id: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,32}$")]
    symbol: Annotated[str, StringConstraints(pattern=r"^[A-Z0-9_]{1,32}$")]
    side: Literal["BUY", "SELL"]
    fill_qty: float = Field(..., gt=0, allow_inf_nan=False)
    price: float = Field(..., gt=0, allow_inf_nan=False)
    fee: float = Field(..., allow_inf_nan=False)
    timestamp: AwareDatetime
    decision_id: Identifier
    strategy_id: Identifier
    trade_ids: list[TradeId] = Field(..., min_length=1, max_length=500)
    fee_asset: Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{1,16}$")] | None = (
        None
    )
    # Hedge mode: without it the round book nets the fill instead of adding it to its leg.
    position_side: Literal["LONG", "SHORT"] | None = None

    @field_validator("timestamp")
    @classmethod
    def _past_utc(cls, value: datetime) -> datetime:
        value = value.astimezone(UTC)
        if value > datetime.now(UTC):
            raise ValueError("timestamp is in the future")
        return value

    @field_validator("decision_id", "strategy_id")
    @classmethod
    def _known(cls, value: str) -> str:
        if value.lower() in {"unknown", "none", "null"}:
            raise ValueError("a real identifier is required")
        return value

    @field_validator("trade_ids")
    @classmethod
    def _unique_sorted(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("trade_ids must be unique")
        return sorted(value)

    def digest(self) -> str:
        """Equal for the same fill, whatever the order of the trade ids or the time zone sent."""
        body = json.dumps(self.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()

    def event(self, caller: str) -> ExecutionEvent:
        payload: dict[str, Any] = {
            "idempotency_key": f"entry_fill:{self.order_id}",
            "trade_ids": self.trade_ids,
            "backfill_digest": self.digest(),
            "backfill_caller": caller,
        }
        if self.position_side:
            payload["position_side"] = self.position_side
        return ExecutionEvent(
            decision_id=self.decision_id,
            strategy_id=self.strategy_id,
            order_id=self.order_id,
            event_type="filled",
            timestamp=self.timestamp,
            reason=REASON,
            symbol=self.symbol,
            side=self.side,
            qty=self.fill_qty,
            fill_qty=self.fill_qty,
            fill_quantity=self.fill_qty,
            price=self.price,
            fill_price=self.price,
            fill_time=self.timestamp,
            fee=self.fee,
            fee_asset=self.fee_asset,
            payload=payload,
        )


def _adapters() -> tuple[Any, Any]:
    manager = api_module.db_manager
    mongodb = getattr(manager, "mongodb_adapter", None) if manager else None
    if mongodb is None or getattr(mongodb, "db", None) is None:
        raise HTTPException(status_code=503, detail="Database not available")
    return mongodb, getattr(manager, "mysql_adapter", None)


async def _stored_fills(
    mongodb: Any, mysql: Any, body: FillBackfill
) -> list[dict[str, Any]]:
    """Every stored fill of this order. Mongo by order id; MySQL by primary key, for rows Mongo has expired."""
    rows: list[dict[str, Any]] = (
        await mongodb.db[COLLECTION]
        .find(
            {
                "order_id": body.order_id,
                "event_type": {"$in": sorted(FILL_EVENT_TYPES)},
                # An old row without a symbol may be this order: refuse rather than guess.
                "symbol": {"$in": [body.symbol, None, ""]},
            }
        )
        .limit(10)
        .to_list(length=10)
    )
    if rows:
        return rows
    if mysql is None:
        ttl = timedelta(seconds=constants.EXECUTION_EVENTS_TTL_SECONDS)
        if body.timestamp < datetime.now(UTC) - ttl:
            raise HTTPException(
                status_code=503,
                detail="MySQL is needed to check a fill older than the Mongo retention",
            )
        return []
    # MySQL has no index on order_id, so look up the ids a fill of this order can have (see fill_dedupe).
    scoped = f"{body.symbol}:{body.order_id}"
    keys = [
        f"{prefix}:{event_type}"
        for event_type in sorted(FILL_EVENT_TYPES)
        for prefix in (
            scoped,
            body.order_id,
            *(f"{scoped}:{trade_id}" for trade_id in body.trade_ids),
        )
    ]
    found, _ = await asyncio.to_thread(
        mysql.find_paginated,
        COLLECTION,
        filter_dict={"event_key": keys},
        limit=10,
        include_total=False,
    )
    # The older ids carry no symbol: another symbol's order with the same number is not this order.
    return [row for row in found if row.get("symbol") in (body.symbol, None, "")]


async def _placed_event_warnings(
    mongodb: Any, mysql: Any, body: FillBackfill
) -> list[str]:
    """What the order's ``placed`` event says against the body. Warnings only, so a MySQL error is one too."""
    symbols = [body.symbol, None, ""]
    rows: list[dict[str, Any]] = (
        await mongodb.db[COLLECTION]
        .find(
            {
                "order_id": body.order_id,
                "event_type": "placed",
                "symbol": {"$in": symbols},
            }
        )
        .limit(10)
        .to_list(length=10)
    )
    if not rows and mysql is not None:
        try:
            # By primary key: only fills have the symbol or a trade id in their id (see fill_dedupe).
            found, _ = await asyncio.to_thread(
                mysql.find_paginated,
                COLLECTION,
                filter_dict={"event_key": [f"{body.order_id}:placed"]},
                limit=1,
                include_total=False,
            )
        except Exception:
            logger.warning(
                "placed event of order %s not checked in MySQL",
                body.order_id,
                exc_info=True,
            )
            return ["placed_event_not_checked"]
        rows = [row for row in found if row.get("symbol") in symbols]
    if not rows:
        return ["no_placed_event"]
    if all(row.get("strategy_id") != body.strategy_id for row in rows):
        return ["strategy_mismatch"]
    return []


def _is_same_backfill(rows: list[dict[str, Any]], body: FillBackfill) -> bool:
    """True when the only stored fill is this very backfill; 409 when any other fill is stored."""
    if not rows:
        return False
    payload = rows[0].get("payload")
    if isinstance(payload, str):
        payload = json.loads(payload)
    if (
        len(rows) == 1
        and isinstance(payload, dict)
        and payload.get("backfill_digest") == body.digest()
    ):
        return True
    raise HTTPException(
        status_code=409, detail="a different fill event is already stored for the order"
    )


router = APIRouter(prefix="/api/v1/admin/execution-events", tags=["Admin"])


@router.post("/backfill-fill")
@_database_errors_as_503
async def backfill_fill(
    body: FillBackfill,
    dry_run: bool = True,
    caller: str = Depends(require_backfill_caller),
) -> dict[str, Any]:
    mongodb, mysql = _adapters()
    event = body.event(caller)
    event_id = execution_event_id(event)

    def result(verdict: str) -> dict[str, Any]:
        return {
            "event_id": event_id,
            "idempotency_key": event.payload["idempotency_key"],
            "verdict": verdict,
            "dry_run": dry_run,
            "warnings": warnings,
            "event": event.model_dump(mode="json", exclude_none=True),
        }

    same = _is_same_backfill(await _stored_fills(mongodb, mysql, body), body)
    # Read before the write: nothing may fail between a stored fill and its reply.
    warnings = await _placed_event_warnings(mongodb, mysql, body)
    if same:
        return result("noop")
    if dry_run:
        return result("would_apply")
    document = mongodb._prepare_for_bson(
        {**event.model_dump(exclude_none=True), "_id": event_id}
    )
    try:
        await mongodb.db[COLLECTION].insert_one(document)
    except DuplicateKeyError as exc:
        # Another call stored this order since the check: the same values are a no-op, others a 409.
        if _is_same_backfill(await _stored_fills(mongodb, mysql, body), body):
            return result("noop")
        raise HTTPException(status_code=409, detail="concurrent write; retry") from exc
    logger.info(
        "execution_event_backfilled event_id=%s decision_id=%s strategy_id=%s caller=%s warnings=%s",
        event_id,
        body.decision_id,
        body.strategy_id,
        caller,
        ",".join(warnings) or "none",
    )
    return result("applied")
