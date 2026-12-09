"""Pending SL/TP entries API (petrosa-tradeengine#915): a fill after a restart still gets protective legs."""

from __future__ import annotations

import logging
import math
import re
from typing import Any, Literal

from fastapi import APIRouter, Body, HTTPException, Path, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

import data_manager.api.app as api_module
from data_manager.db.repositories.pending_entry_repository import (
    PendingEntryConflict,
    PendingEntryIllegalTransition,
    PendingEntryNotFound,
    PendingEntryRepository,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/trading/pending-entries")
_ID = Path(..., pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
_FIELD = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
Status = Literal[
    "submitting", "pending", "placing", "needs_protection", "done", "dropped"
]


class PendingEntryCreate(BaseModel):
    status: Literal["submitting", "pending"] = "submitting"
    data: dict[str, Any] = Field(default_factory=dict)


class PendingEntryPatch(BaseModel):
    expected_status: Status
    status: Status
    # Required: a status-only guard lets two stale-lease recoveries (placing -> placing) both win.
    expected_version: int = Field(..., ge=1)
    fields: dict[str, Any] = Field(default_factory=dict)


def _repo() -> PendingEntryRepository:
    manager = api_module.db_manager
    if not manager or not manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")
    return PendingEntryRepository(manager.mysql_adapter, manager.mongodb_adapter)


_PRICE_FIELDS = ("stop_loss", "take_profit", "stop_loss_pct", "take_profit_pct")
_MAX_DEPTH = 8


def _check_keys(value: Any, depth: int = 0) -> None:
    """Every key at every depth: a string without '$', '.' or NUL (Mongo operators and paths)."""
    if depth > _MAX_DEPTH:
        raise HTTPException(status_code=422, detail="payload nested too deeply")
    if isinstance(value, dict):
        for key, item in value.items():
            if (
                not isinstance(key, str)
                or not key
                or key.startswith("$")
                or "." in key
                or "\x00" in key
            ):
                raise HTTPException(status_code=422, detail="invalid field name")
            _check_keys(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_keys(item, depth + 1)


def _check_fields(fields: dict[str, Any]) -> None:
    # Top-level names become Mongo dotted paths (plain snake_case only); nested keys are checked too, and the
    # stored order's stop and target must be numbers, since they size the protective legs.
    if any(not _FIELD.match(key) for key in fields):
        raise HTTPException(status_code=422, detail="invalid field name")
    _check_keys(fields)
    order = fields.get("order")
    if "order" in fields and not isinstance(order, dict):
        # Recovery rebuilds the entry from this object to size its legs.
        raise HTTPException(status_code=422, detail="order must be an object")
    if isinstance(order, dict):
        for name in _PRICE_FIELDS:
            value = order.get(name)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
                or value < 0
            ):
                raise HTTPException(status_code=422, detail=f"invalid {name}")


async def _guard(call):
    try:
        return await call
    except HTTPException:
        raise
    except PendingEntryNotFound as exc:
        raise HTTPException(status_code=404, detail="pending entry not found") from exc
    except PendingEntryIllegalTransition as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PendingEntryConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("pending_entries_database_error")
        raise HTTPException(
            status_code=503, detail="Pending entries database unavailable"
        ) from exc


@router.put("/{client_order_id}")
async def create_pending_entry(
    client_order_id: str = _ID, body: PendingEntryCreate = Body(...)
):
    _check_fields(body.data)
    entry, created = await _guard(
        _repo().create(client_order_id, body.status, body.data)
    )
    return jsonable_encoder({"created": created, "entry": entry})


@router.patch("/{client_order_id}")
async def patch_pending_entry(
    client_order_id: str = _ID, body: PendingEntryPatch = Body(...)
):
    _check_fields(body.fields)
    entry = await _guard(
        _repo().transition(
            client_order_id,
            body.expected_status,
            body.status,
            body.fields,
            body.expected_version,
        )
    )
    return jsonable_encoder({"entry": entry})


@router.get("")
async def list_pending_entries(
    status: Literal[
        "open",
        "submitting",
        "pending",
        "placing",
        "needs_protection",
        "done",
        "dropped",
    ] = Query("open"),
    limit: int = Query(1000, ge=1, le=5000),
    after: str | None = Query(None, max_length=128),
):
    entries, truncated = await _guard(_repo().list_by_status(status, limit, after))
    return jsonable_encoder(
        {
            "entries": entries,
            "count": len(entries),
            "truncated": truncated,
            "next_after": entries[-1]["client_order_id"] if truncated else None,
        }
    )


@router.get("/{client_order_id}")
async def get_pending_entry(client_order_id: str = _ID):
    entry = await _guard(_repo().get(client_order_id))
    if entry is None:
        raise HTTPException(status_code=404, detail="pending entry not found")
    return jsonable_encoder({"entry": entry})
