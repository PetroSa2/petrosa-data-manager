"""Pending position writes API (petrosa-data-manager#1055, tradeengine#920 part 1).

``POST /pending-writes`` inserts a row if absent; ``/claim`` leases rows for 60 s with a fencing token;
``/{key}/ack`` and ``/{key}/fail`` check owner and token. Every route needs a verified tradeengine identity.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

import data_manager.api.app as api_module
from data_manager.api.routes.decision_log import _check_keys
from data_manager.api.routes.position_corrections import require_tradeengine
from data_manager.db.repositories.pending_write_repository import (
    PendingWriteConflict,
    PendingWriteNotFound,
    PendingWriteRepository,
    PendingWriteStaleToken,
)

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/api/v1/trading/pending-writes", dependencies=[Depends(require_tradeengine)]
)
_ID = r"^[A-Za-z0-9_.:-]{1,128}$"
_KEY = Path(..., pattern=r"^[0-9a-f]{64}$")
MAX_PAYLOAD_BYTES = 16_384


class PendingWriteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: str = Field(..., pattern=_ID)
    position_id: str = Field(..., pattern=_ID)
    # Assigned by the caller: one counter per position, persisted with the position, so replicas and restarts
    # produce the same seq for the same logical write.
    seq: int = Field(..., ge=0, le=2**53)
    payload: dict[str, Any]


class ClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner: str = Field(..., pattern=_ID)
    limit: int = Field(1, ge=1, le=50)


class AckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner: str = Field(..., pattern=_ID)
    fencing_token: int = Field(..., ge=1)


class FailRequest(AckRequest):
    reason: str = Field(..., min_length=1, max_length=500)
    retry: bool = True


def _repo() -> PendingWriteRepository:
    manager = api_module.db_manager
    if not manager or not manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")
    return PendingWriteRepository(manager.mysql_adapter, manager.mongodb_adapter)


async def _guard(call):
    try:
        return await call
    except HTTPException:
        raise
    except PendingWriteNotFound as exc:
        raise HTTPException(status_code=404, detail="pending write not found") from exc
    except PendingWriteConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PendingWriteStaleToken as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("pending_writes_database_error")
        raise HTTPException(
            status_code=503, detail="Pending writes database unavailable"
        ) from exc


@router.post("")
async def create_pending_write(
    response: Response, body: PendingWriteCreate = Body(...)
):
    try:
        _check_keys(body.payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if len(repr(body.payload)) > MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=422, detail="payload too large")
    row, created = await _guard(
        _repo().insert(body.op, body.position_id, body.seq, body.payload)
    )
    response.status_code = 201 if created else 200
    return jsonable_encoder({"created": created, "write": row})


MAX_OPEN_POSITIONS = 5000


@router.get("/open")
async def open_pending_writes():
    """Open (pending or claimed) rows per position. ``truncated`` is true when more positions exist."""
    counts, truncated = await _guard(_repo().open_counts(MAX_OPEN_POSITIONS))
    return {"positions": counts, "truncated": truncated}


@router.post("/claim")
async def claim_pending_writes(body: ClaimRequest = Body(...)):
    rows = await _guard(_repo().claim(body.owner, body.limit))
    return jsonable_encoder({"writes": rows, "count": len(rows)})


@router.post("/{key}/ack")
async def ack_pending_write(key: str = _KEY, body: AckRequest = Body(...)):
    row = await _guard(_repo().ack(key, body.owner, body.fencing_token))
    return jsonable_encoder({"write": row})


@router.post("/{key}/fail")
async def fail_pending_write(key: str = _KEY, body: FailRequest = Body(...)):
    row = await _guard(
        _repo().fail(key, body.owner, body.fencing_token, body.reason, body.retry)
    )
    if row["status"] == "failed":
        # Permanent failure: the position write was never applied. Alert on this line until a reconciler exists.
        logger.error(
            "pending_write_failed key=%s op=%s position_id=%s attempts=%s",
            key,
            row.get("op"),
            row.get("position_id"),
            row.get("attempts"),
        )
    return jsonable_encoder({"write": row})
