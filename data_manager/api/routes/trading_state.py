"""Typed Mongo-backed positions and daily P&L API."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, date, datetime, timezone
from functools import wraps
from typing import Any, ParamSpec, TypeVar

from fastapi import APIRouter, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pymongo.errors import DuplicateKeyError

import data_manager.api.app as api_module
from data_manager.db.repositories.trading_state_repository import (
    QUARANTINE_COOLOFF_SECONDS,
    TradingStateConflictError,
    TradingStateRepository,
)
from data_manager.observability_metrics import (
    TRADING_STATE_DEAD_LETTER_COUNT,
    TRADING_STATE_MYSQL_COPY_FAILED,
    TRADING_STATE_MYSQL_FIELDS_DROPPED,
    TRADING_STATE_QUARANTINED_DOCUMENTS,
    TRADING_STATE_RECOVERY_EVENTS,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/trading")
_copy_tasks: set[asyncio.Task] = set()
_copy_state: dict[str, Any] = {
    "pending": 0,
    "failed": 0,
    "dead_lettered": 0,
    "fallback_failed": 0,
    "replayed": 0,
    "task_failed": 0,
    "quarantined": 0,
    "last_failure_time": None,
}
_COPY_RETRIES = 3
_COPY_BACKOFF_SECONDS = 0.01
_COPY_BATCH_SIZE = 25
_COPY_POLL_SECONDS = 5
_COPY_MAX_ATTEMPTS = 5
_COPY_BACKOFF_MAX_SECONDS = 300
_VALID_POSITION_STATUSES = frozenset(
    {"open", "partially_closed", "closed", "superseded"}
)
# PetroSa2/petrosa-data-manager#880: tradeengine sends these fields alongside the MySQL column that already holds the
# same value (checked against production rows, 2026-11-07). They are not lost when that column exists and the
# document carries it, so they are not counted as dropped. Without the target value they are dropped and counted.
_ALIASED_FIELDS: dict[str, str] = {
    "order_id": "entry_order_id",
    "trade_id": "entry_trade_ids",
    "commission": "commission_total",
    "fee_asset": "commission_asset",
    "avg_price": "entry_price",
    "last_update": "updated_at",
}
# Every dropped field is named on the counter (#880: no hiding place), with a cap on distinct names so a producer
# sending arbitrary keys cannot exhaust the Grafana series budget. Labelled fallback, env-overridable.
_DROPPED_FIELD_NAME_CAP = int(os.getenv("TRADING_STATE_DROPPED_FIELD_NAME_CAP", "32"))
_DROPPED_FIELD_NAMES: set[str] = set()
_FIELD_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _dropped_field_label(field: str) -> str:
    if field in _DROPPED_FIELD_NAMES:
        return field
    if _FIELD_NAME.match(field) and len(_DROPPED_FIELD_NAMES) < _DROPPED_FIELD_NAME_CAP:
        _DROPPED_FIELD_NAMES.add(field)
        return field
    return "other_overflow"


def _dropped_fields(document: dict[str, Any], allowed: set[str]) -> set[str]:
    """Fields of the document MySQL cannot store: no column, and not an alias whose target value is copied."""
    dropped = set()
    for field in set(TradingStateRepository._public(document)) - allowed:
        target = _ALIASED_FIELDS.get(field)
        if (
            target is not None
            and target in allowed
            and document.get(target) is not None
        ):
            continue
        dropped.add(field)
    return dropped


class TradingDocument(BaseModel):
    model_config = ConfigDict(extra="allow")
    position_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_internal_fields(cls, value):
        if isinstance(value, dict) and any(
            key == "_id" or key.startswith("_mysql_copy_") for key in value
        ):
            raise ValueError("reserved trading state metadata")
        return value


class DailyPnlRequest(BaseModel):
    daily_pnl: float
    daily_loss_base: float | None = None


def _repo() -> TradingStateRepository:
    manager = api_module.db_manager
    if not manager or not manager.mongodb_adapter:
        raise HTTPException(status_code=503, detail="Database not available")
    return TradingStateRepository(manager.mysql_adapter, manager.mongodb_adapter)


_P = ParamSpec("_P")
_T = TypeVar("_T")


def _database_errors_as_503(
    handler: Callable[_P, Awaitable[_T]],
) -> Callable[_P, Coroutine[Any, Any, _T]]:
    @wraps(handler)
    async def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return await handler(*args, **kwargs)
        except HTTPException:
            raise
        except TradingStateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("trading_state_database_error")
            raise HTTPException(
                status_code=503, detail="Trading state database unavailable"
            ) from exc

    return wrapped


def _schedule_mysql_copy() -> None:
    if os.getenv("PETROSA_TRADING_MYSQL_COPY_ENABLED", "true").lower() != "true":
        return
    if _copy_tasks:
        return
    _copy_state["pending"] += 1
    task = asyncio.create_task(_run_mysql_copy())
    _copy_tasks.add(task)

    def _complete(done: asyncio.Task) -> None:
        _copy_tasks.discard(done)
        _copy_state["pending"] = max(0, _copy_state["pending"] - 1)
        if not done.cancelled() and done.exception() is not None:
            _record_task_failure("task_exception")

    task.add_done_callback(_complete)


def _record_task_failure(reason: str = "replay_error") -> None:
    _copy_state["task_failed"] += 1
    _copy_state["last_failure_reason"] = reason
    try:
        TRADING_STATE_RECOVERY_EVENTS.add(
            1, {"outcome": "task_failed", "reason": reason}
        )
    except Exception:
        logger.exception("trading_state_mysql_recovery_observability_failed")
    logger.error(
        "trading_state_mysql_replay_task_failed",
        extra={"reason": reason},
    )


# petrosa-data-manager#881: quarantined copies are released back to the queue in bounded batches, at most once per
# interval. If anything was quarantined again since the last release, releasing pauses for the cool-off, so a recurring
# error re-quarantines one batch instead of the whole backlog. Labelled fallbacks, env-overridable.
_RELEASE_BATCH = int(os.getenv("TRADING_STATE_QUARANTINE_RELEASE_BATCH", "100"))
_RELEASE_INTERVAL_SECONDS = float(
    os.getenv("TRADING_STATE_QUARANTINE_RELEASE_INTERVAL_SECONDS", "60")
)
_release_state: dict[str, Any] = {
    "last_release_at": -math.inf,
    "quarantined_at_release": None,
    "paused_until": 0.0,
}


async def _release_quarantines(repo: TradingStateRepository) -> None:
    now = asyncio.get_running_loop().time()
    if now - _release_state["last_release_at"] < _RELEASE_INTERVAL_SECONDS:
        return
    _release_state["last_release_at"] = now
    seen = _release_state["quarantined_at_release"]
    if seen is not None and _copy_state.get("quarantined", 0) > seen:
        _release_state["paused_until"] = now + QUARANTINE_COOLOFF_SECONDS
        _release_state["quarantined_at_release"] = None
        logger.warning(
            "trading_state_mysql_quarantine_release_paused: copies were quarantined again after the last "
            "release; next release in %.0f s",
            QUARANTINE_COOLOFF_SECONDS,
        )
    for table in ("positions", "daily_pnl"):
        quarantined = await repo.quarantined_count(table)
        if quarantined and now >= _release_state["paused_until"]:
            released = await repo.release_due_quarantines(table, _RELEASE_BATCH)
            if released:
                _release_state["quarantined_at_release"] = _copy_state.get(
                    "quarantined", 0
                )
                TRADING_STATE_RECOVERY_EVENTS.add(
                    released, {"outcome": "released", "operation": table}
                )
                logger.info(
                    "trading_state_mysql_quarantine_released table=%s released=%d remaining=%d",
                    table,
                    released,
                    quarantined - released,
                )
                quarantined -= released
        TRADING_STATE_QUARANTINED_DOCUMENTS.set(quarantined, {"table": table})


async def _replay_mysql_copies() -> None:
    repo = _repo()
    await _release_quarantines(repo)
    for table in ("positions", "daily_pnl"):
        for document in await repo.pending_copies(table, _COPY_BATCH_SIZE):
            if await asyncio.to_thread(_copy_to_mysql, table, document):
                await repo.acknowledge_copy(table, document)
                _copy_state["replayed"] += 1
                TRADING_STATE_RECOVERY_EVENTS.add(1, {"outcome": "replayed"})
            else:
                quarantined = await repo.defer_copy(table, document)
                if quarantined:
                    manager = api_module.db_manager
                    adapter = (
                        getattr(manager, "mysql_adapter", None) if manager else None
                    )
                    if _dead_letter(adapter, table, document, "quarantined"):
                        _copy_state["quarantined"] = (
                            _copy_state.get("quarantined", 0) + 1
                        )
                        TRADING_STATE_RECOVERY_EVENTS.add(
                            1, {"outcome": "quarantined", "operation": table}
                        )
                        logger.error(
                            "trading_state_mysql_copy_quarantined",
                            extra={"operation": table, "reason": "retry_limit"},
                        )
                    else:
                        await repo.release_quarantine(table, document)


async def _run_mysql_copy() -> None:
    try:
        await _replay_mysql_copies()
    except asyncio.CancelledError:
        raise
    except Exception:
        _record_task_failure("replay_error")


async def mysql_copy_worker() -> None:
    # The API lifespan starts this before main.py has an initialized manager; copying or
    # dead-lettering before then wrote into a missing MySQL adapter (#829). Shutdown cancels the wait.
    await api_module.wait_for_database()
    try:
        while True:
            _schedule_mysql_copy()
            if _copy_tasks:
                await asyncio.gather(*_copy_tasks, return_exceptions=True)
            await asyncio.sleep(_COPY_POLL_SECONDS)
    finally:
        if _copy_tasks:
            await asyncio.gather(*_copy_tasks, return_exceptions=True)


def _record_failure(operation: str, reason: str) -> None:
    _copy_state["failed"] += 1
    _copy_state["last_failure_time"] = datetime.now(UTC).isoformat()
    TRADING_STATE_MYSQL_COPY_FAILED.add(1, {"operation": operation, "reason": reason})


def _dead_letter(
    adapter: Any, operation: str, document: dict[str, Any], reason: str
) -> bool:
    if adapter is None:
        # Dead letters live in MySQL; without an adapter the fallback fails by definition. Count it
        # as before, but never attempt a write on None (#829: AttributeError ERROR lines at startup).
        _copy_state["fallback_failed"] += 1
        _copy_state["last_failure_reason"] = "adapter_missing"
        TRADING_STATE_RECOVERY_EVENTS.add(1, {"outcome": "fallback_failed"})
        logger.warning(
            "trading_state_mysql_dead_letter_skipped operation=%s reason=adapter_missing",
            operation,
        )
        return False
    payload = {
        "operation": operation,
        "reason": reason,
        "payload": document,
        "created_at": datetime.now(UTC),
    }
    try:
        from pydantic import create_model

        row = create_model(
            "TradingStateDeadLetter",
            operation=(str, operation),
            reason=(str, reason),
            payload=(
                dict[str, Any],
                jsonable_encoder({k: v for k, v in document.items() if k != "_id"}),
            ),
            created_at=(datetime, payload["created_at"]),
        )()
        result = adapter.write([row], "trading_state_mysql_dead_letters")
        if result != 1 or getattr(result, "failed", 0):
            raise RuntimeError("dead-letter persistence not confirmed")
        _copy_state["dead_lettered"] += 1
        TRADING_STATE_DEAD_LETTER_COUNT.set(_copy_state["dead_lettered"])
        return True
    except Exception as exc:
        _copy_state["fallback_failed"] += 1
        _copy_state["last_failure_reason"] = type(exc).__name__
        TRADING_STATE_RECOVERY_EVENTS.add(1, {"outcome": "fallback_failed"})
        logger.error(
            "trading_state_mysql_dead_letter_failed operation=%s reason=%s "
            "error_class=%s error_message=%s",
            operation,
            "write_error",
            type(exc).__name__,
            str(exc)[:200],
            extra={
                "operation": operation,
                "reason": "write_error",
                "error_class": type(exc).__name__,
                "error_message": str(exc)[:200],
            },
        )
        return False


def _copy_to_mysql(operation: str, document: dict[str, Any]) -> bool:
    manager = api_module.db_manager
    adapter = getattr(manager, "mysql_adapter", None) if manager else None
    if adapter is None:
        _record_failure(operation, "adapter_missing")
        _dead_letter(adapter, operation, document, "adapter_missing")
        return False
    table = "daily_pnl" if operation == "daily_pnl" else "positions"
    if table == "positions" and document.get("status") not in (
        None,
        *_VALID_POSITION_STATUSES,
    ):
        _record_failure(operation, "invalid_value")
        _dead_letter(adapter, operation, document, "invalid_value")
        return False
    if (
        table == "positions"
        and document.get("created_at") is None
        and document.get("entry_time") is not None
    ):
        # petrosa-data-manager#881: MySQL positions.created_at defaults to CURRENT_TIMESTAMP, so a historic position
        # without created_at (pre-#464 documents) would read as created on the day it is copied. Its entry time is
        # when it was created.
        document = {**document, "created_at": document["entry_time"]}
    for attempt in range(_COPY_RETRIES):
        try:
            allowed = set(adapter.get_column_names(table))
            for field in _dropped_fields(document, allowed):
                TRADING_STATE_MYSQL_FIELDS_DROPPED.add(
                    1, {"table": table, "field": _dropped_field_label(field)}
                )
            data = {k: v for k, v in document.items() if k in allowed}
            key = "date" if table == "daily_pnl" else "position_id"
            if key not in data:
                raise ValueError("missing logical key")
            adapter.persist_trading_state(table, data, document["_mysql_copy_version"])
            return True
        except Exception as exc:
            logger.warning(
                "trading_state_mysql_copy_attempt_failed operation=%s attempt=%s "
                "error_class=%s error_message=%s",
                operation,
                attempt + 1,
                type(exc).__name__,
                str(exc)[:200],
                extra={
                    "operation": operation,
                    "attempt": attempt + 1,
                    "error_class": type(exc).__name__,
                    "error_message": str(exc)[:200],
                },
            )
            if attempt + 1 < _COPY_RETRIES:
                time.sleep(_COPY_BACKOFF_SECONDS * (2**attempt))
                continue
            _record_failure(operation, "copy_error")
            logger.error(
                "trading_state_mysql_copy_failed operation=%s reason=%s "
                "error_class=%s error_message=%s",
                operation,
                "copy_error",
                type(exc).__name__,
                str(exc)[:200],
                extra={
                    "operation": operation,
                    "reason": "copy_error",
                    "error_class": type(exc).__name__,
                    "error_message": str(exc)[:200],
                },
            )
            _dead_letter(adapter, operation, document, "copy_error")
    return False


@router.get("/mysql-copy/status")
async def mysql_copy_status():
    repo = _repo()
    pending_summary = await repo.pending_copy_summary()
    return {
        **_copy_state,
        "durable_pending": pending_summary["positions"] + pending_summary["daily_pnl"],
        "durable_pending_by_table": {
            "positions": pending_summary["positions"],
            "daily_pnl": pending_summary["daily_pnl"],
        },
        "durable_oldest_attempted_at": pending_summary["oldest_attempted_at"],
        "retry_state": "mongo_pending_version; restart_resumable",
        "batch_size_per_table": _COPY_BATCH_SIZE,
        "concurrency": 1,
        "attempts_per_copy": _COPY_RETRIES,
        "max_deferred_attempts": _COPY_MAX_ATTEMPTS,
        "backoff_max_seconds": _COPY_BACKOFF_MAX_SECONDS,
    }


@router.post("/positions", status_code=201)
@_database_errors_as_503
async def create_position(body: TradingDocument):
    if not body.position_id:
        raise HTTPException(status_code=422, detail="position_id is required")
    document = body.model_dump(exclude_none=True)
    repo = _repo()
    try:
        await repo.create_position(document)
    except DuplicateKeyError:
        return {"position_id": body.position_id, "created": False, "duplicate": True}
    _schedule_mysql_copy()
    return {"position_id": body.position_id, "created": True}


@router.put("/positions/{position_id}")
@_database_errors_as_503
async def replace_position(position_id: str, body: TradingDocument):
    """Set the given fields on an existing position. A missing id is a 404: only POST creates a row (#1122)."""
    repo = _repo()
    current = await repo.get_position(position_id)
    if current is None:
        raise HTTPException(status_code=404, detail="position not found")
    data = body.model_dump(exclude_none=True)
    if current.get("status") == "closed" and data.get("status") == "open":
        raise HTTPException(status_code=409, detail="cannot reopen closed position")
    await repo.update_position(position_id, data)
    _schedule_mysql_copy()
    return {**data, "position_id": position_id}


@router.patch("/positions/{position_id}")
@_database_errors_as_503
async def patch_position(
    position_id: str, body: TradingDocument, expected_version: int | None = None
):
    """Patch an open position. With expected_version (te#931 replay) the write is a compare-and-set:
    a stale version is a 409 and nothing is written. Without it the behaviour is unchanged."""
    if expected_version is not None and expected_version < 0:
        raise HTTPException(status_code=422, detail="expected_version must be >= 0")
    repo = _repo()
    data = body.model_dump(exclude_none=True)
    if expected_version is None:
        if not await repo.patch_open_position(position_id, data):
            raise HTTPException(status_code=404, detail="open position not found")
        _schedule_mysql_copy()
        return {"position_id": position_id, **data}
    matched, version = await repo.patch_open_position_cas(
        position_id, data, expected_version=expected_version
    )
    if not matched:
        raise HTTPException(status_code=404, detail="open position not found")
    _schedule_mysql_copy()
    # The version this write set, not a re-read that could return a later writer's version.
    return {"position_id": position_id, "version": version, **data}


@router.post("/positions/{position_id}/close")
@_database_errors_as_503
async def close_position(position_id: str, body: TradingDocument):
    repo = _repo()
    data = body.model_dump(exclude_none=True)
    if not await repo.close_position(position_id, data):
        raise HTTPException(status_code=409, detail="position is not open")
    _schedule_mysql_copy()
    return {"closed": True}


@router.post("/positions/close-by-side")
@_database_errors_as_503
async def close_by_side(body: TradingDocument):
    data = body.model_dump(exclude_none=True)
    symbol, side, update = (
        data.pop("symbol", None),
        data.pop("position_side", None),
        data.pop("update", {}),
    )
    if not symbol or not side:
        raise HTTPException(
            status_code=422, detail="symbol and position_side are required"
        )
    repo = _repo()
    position_id = await repo.close_by_side(symbol, side, update)
    if position_id:
        _schedule_mysql_copy()
    return {"closed": bool(position_id), "position_id": position_id}


@router.get("/positions/{position_id}")
@_database_errors_as_503
async def get_position(position_id: str, include_version: bool = False):
    repo = _repo()
    if include_version:
        # One read, so the document and the version a PATCH ?expected_version= compares against agree (te#931).
        found = await repo.get_position_with_version(position_id)
        if not found:
            raise HTTPException(status_code=404, detail="position not found")
        return {**found[0], "version": found[1]}
    doc = await repo.get_position(position_id)
    if not doc:
        raise HTTPException(status_code=404, detail="position not found")
    return doc


@router.get("/positions")
@_database_errors_as_503
async def list_positions(
    status: str | None = None,
    strategy_id: str | None = None,
    symbol: str | None = None,
    limit: int = Query(500, le=500),
):
    filters: dict[str, Any] = {}
    if status:
        values = [item.strip() for item in status.split(",") if item.strip()]
        filters["status"] = values[0] if len(values) == 1 else {"$in": values}
    if strategy_id:
        filters["strategy_id"] = strategy_id
    if symbol:
        filters["symbol"] = symbol
    rows = await _repo().list_positions(filters, limit)
    return {"data": rows, "count": len(rows)}


@router.get("/daily-pnl/{date_value}")
@_database_errors_as_503
async def get_daily_pnl(date_value: date):
    doc = await _repo().get_daily_pnl(date_value.isoformat())
    if not doc:
        raise HTTPException(status_code=404, detail="daily P&L not found")
    return doc


@router.put("/daily-pnl/{date_value}")
@_database_errors_as_503
async def put_daily_pnl(date_value: date, body: DailyPnlRequest):
    data = {
        "date": date_value.isoformat(),
        "daily_pnl": body.daily_pnl,
        "updated_at": datetime.now(UTC),
    }
    if body.daily_loss_base is not None:
        # Omitted or null keeps the stored base: $set only touches present keys.
        data["daily_loss_base"] = body.daily_loss_base
    result = await _repo().put_daily_pnl(date_value.isoformat(), data)
    _schedule_mysql_copy()
    return result
