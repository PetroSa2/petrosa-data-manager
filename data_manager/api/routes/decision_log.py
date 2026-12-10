"""CIO gate decision log (petrosa-data-manager#1046, petrosa-cio#410).

``POST /api/v1/decision-log`` stores one compact record per CIO gate decision in the
``cio_gate_decisions`` collection, upserted on ``decision_id`` so a retry never duplicates.
The collection keeps 7 days (Mongo TTL on ``decided_at``). Mongo removes expired documents
in a background pass, so cleanup is eventual: a document may stay readable for a little
longer than 7 days. The collection is deliberately absent from the generic gateway policy.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

import data_manager.api.app as api_module
from data_manager.db.base_adapter import DatabaseError

COLLECTION = "cio_gate_decisions"
MAX_CONTEXT_BYTES = 16_384
MAX_CONTEXT_DEPTH = 6
MAX_FUTURE_SKEW = timedelta(days=1)

CIO_SERVICE_NAMES = frozenset({"cio", "petrosa-cio"})


async def require_cio(request: Request) -> None:
    """Only a verified CIO caller may write; audit mode alone is not enough here."""
    verified = getattr(request.state, "gateway_auth_verified", False)
    service = getattr(request.state, "gateway_service", "none")
    if not verified or service not in CIO_SERVICE_NAMES:
        raise HTTPException(status_code=403, detail="verified CIO service required")


router = APIRouter(
    prefix="/api/v1/decision-log",
    tags=["Decision Log"],
    dependencies=[Depends(require_cio)],
)
_indexes_ready = False


def _check_keys(value: Any, depth: int = 0) -> None:
    if depth > MAX_CONTEXT_DEPTH:
        raise ValueError("context nested too deeply")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not key or "$" in key or "." in key:
                raise ValueError(
                    "context keys must be non-empty strings without '$' or '.'"
                )
            _check_keys(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_keys(item, depth + 1)


class DecisionLogEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: str = Field(..., pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    decided_at: datetime
    decision: str = Field(..., pattern=r"^[A-Za-z0-9_.:-]{1,64}$")
    context: dict[str, Any]

    @field_validator("decided_at")
    @classmethod
    def _utc_not_far_future(cls, value: datetime) -> datetime:
        value = (
            value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        )
        # A far-future TTL field would keep the document long past 7 days.
        if value > datetime.now(UTC) + MAX_FUTURE_SKEW:
            raise ValueError("decided_at is in the future")
        return value

    @field_validator("context")
    @classmethod
    def _bounded_context(cls, value: dict[str, Any]) -> dict[str, Any]:
        _check_keys(value)
        try:
            size = len(json.dumps(value, default=str))
        except (TypeError, ValueError) as exc:
            raise ValueError("context must be JSON-serialisable") from exc
        if size > MAX_CONTEXT_BYTES:
            raise ValueError(f"context larger than {MAX_CONTEXT_BYTES} bytes")
        return value


@router.post("")
async def record_decision(entry: DecisionLogEntry) -> dict[str, Any]:
    global _indexes_ready
    manager = api_module.db_manager
    adapter = getattr(manager, "mongodb_adapter", None) if manager else None
    if adapter is None:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        if not _indexes_ready:
            await adapter.ensure_indexes(COLLECTION)
            _indexes_ready = True
        result = await adapter.upsert_one(
            COLLECTION,
            {"decision_id": entry.decision_id},
            entry.model_dump(mode="python"),
        )
    except DatabaseError as exc:
        raise HTTPException(
            status_code=503, detail="Decision log write failed"
        ) from exc
    return {
        "decision_id": entry.decision_id,
        "created": result.get("upserted_id") is not None,
    }
