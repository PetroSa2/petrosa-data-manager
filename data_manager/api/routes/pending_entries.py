"""Pending SL/TP entries API (petrosa-tradeengine#915): a fill after a restart still gets protective legs."""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

import data_manager.api.app as api_module
from data_manager.db.repositories.pending_entry_repository import (
    PendingEntryConflict,
    PendingEntryNotFound,
    PendingEntryRepository,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/trading/pending-entries")
_ID = Path(..., pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
_FIELD = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
Status = Literal["submitting", "pending", "placing", "done", "dropped"]


class PendingEntryCreate(BaseModel):
    status: Status = "submitting"
    data: dict[str, Any] = Field(default_factory=dict)


class PendingEntryPatch(BaseModel):
    expected_status: Status
    status: Status
    expected_version: int | None = Field(default=None, ge=1)
    fields: dict[str, Any] = Field(default_factory=dict)


def _repo() -> PendingEntryRepository:
    manager = api_module.db_manager
    if not manager or not manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")
    return PendingEntryRepository(manager.mysql_adapter, manager.mongodb_adapter)


def _check_fields(fields: dict[str, Any]) -> None:
    # Field names become Mongo dotted paths: only plain snake_case names, never operators or nested paths.
    if any(not _FIELD.match(key) for key in fields):
        raise HTTPException(status_code=422, detail="invalid field name")


async def _guard(call):  # type: ignore[no-untyped-def]
    try:
        return await call
    except HTTPException:
        raise
    except PendingEntryNotFound as exc:
        raise HTTPException(status_code=404, detail="pending entry not found") from exc
    except PendingEntryConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("pending_entries_database_error")
        raise HTTPException(
            status_code=503, detail="Pending entries database unavailable"
        ) from exc


@router.put("/{client_order_id}")
async def create_pending_entry(
    client_order_id: str = _ID, body: PendingEntryCreate = ...
):  # type: ignore[assignment]
    _check_fields(body.data)
    entry, created = await _guard(
        _repo().create(client_order_id, body.status, body.data)
    )
    return jsonable_encoder({"created": created, "entry": entry})


@router.patch("/{client_order_id}")
async def patch_pending_entry(
    client_order_id: str = _ID, body: PendingEntryPatch = ...
):  # type: ignore[assignment]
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
        "open", "submitting", "pending", "placing", "done", "dropped"
    ] = Query("open"),
    limit: int = Query(1000, ge=1, le=5000),
):
    entries = await _guard(_repo().list_by_status(status, limit))
    return jsonable_encoder({"entries": entries, "count": len(entries)})


@router.get("/{client_order_id}")
async def get_pending_entry(client_order_id: str = _ID):
    entry = await _guard(_repo().get(client_order_id))
    if entry is None:
        raise HTTPException(status_code=404, detail="pending entry not found")
    return jsonable_encoder({"entry": entry})
