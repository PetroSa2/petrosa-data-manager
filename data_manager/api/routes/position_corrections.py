"""Audited P&L corrections (petrosa-data-manager#1050, follow-up to tradeengine#927).

``POST /api/v1/trading/positions/{id}/pnl-correction`` sets the P&L of a CLOSED row whose P&L is still unknown.
``POST /api/v1/trading/daily-pnl/{date}/adjustment`` moves a past day's daily_pnl by a delta, compare-and-set.
Both need a verified tradeengine identity, support ``dry_run``, and write one insert-only audit record
(``position_corrections`` / ``daily_pnl_adjustments``) plus one log line with the before and after values.
The open-only rule of ``PATCH /positions/{id}`` (#1032) is untouched.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from pymongo.errors import DuplicateKeyError

from data_manager.api.routes.decision_log import _check_keys
from data_manager.api.routes.trading_state import (
    _database_errors_as_503,
    _repo,
    _schedule_mysql_copy,
)

logger = logging.getLogger(__name__)

TRADEENGINE_SERVICE_NAMES = frozenset({"tradeengine", "petrosa-tradeengine"})
POSITION_AUDIT = "position_corrections"
DAILY_AUDIT = "daily_pnl_adjustments"
MAX_EVIDENCE_BYTES = 16_384
FEE_TOLERANCE = 1e-8
_ID = r"^[A-Za-z0-9_.:-]{1,128}$"
_BEFORE_FIELDS = (
    "exit_price",
    "pnl",
    "pnl_after_fees",
    "final_commission",
    "fee_status",
    "fee_asset",
    "pnl_unknown",
)


def require_tradeengine(request: Request) -> str:
    """Only a verified tradeengine caller may correct money fields; no token configured fails closed."""
    verified = getattr(request.state, "gateway_auth_verified", False)
    service = getattr(request.state, "gateway_service", "none")
    if not verified or service not in TRADEENGINE_SERVICE_NAMES:
        raise HTTPException(
            status_code=403, detail="verified tradeengine service required"
        )
    return str(service)


def _check_evidence(value: dict[str, Any]) -> dict[str, Any]:
    _check_keys(value)
    if len(json.dumps(value, default=str)) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence too large")
    return value


Evidence = Annotated[dict[str, Any], AfterValidator(_check_evidence)]


class PnlCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exit_price: float = Field(..., gt=0, allow_inf_nan=False)
    pnl: float = Field(..., allow_inf_nan=False)
    pnl_after_fees: float | None = Field(None, allow_inf_nan=False)
    final_commission: float | None = Field(None, allow_inf_nan=False)
    fee_status: str | None = Field(None, max_length=64)
    fee_asset: str | None = Field(None, max_length=32)
    correction_source: str = Field(..., pattern=_ID)
    evidence: Evidence

    @model_validator(mode="after")
    def _fees_add_up(self) -> PnlCorrection:
        if self.pnl_after_fees is not None:
            if self.final_commission is None:
                raise ValueError("pnl_after_fees needs final_commission")
            if not math.isclose(
                self.pnl_after_fees,
                self.pnl - self.final_commission,
                rel_tol=0,
                abs_tol=FEE_TOLERANCE,
            ):
                raise ValueError("pnl_after_fees must equal pnl - final_commission")
        return self

    def after_values(self) -> dict[str, Any]:
        values = self.model_dump(
            exclude={"correction_source", "evidence"}, exclude_none=True
        )
        values["pnl_unknown"] = False
        return values


class DailyPnlAdjustment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adjustment_id: str = Field(..., pattern=_ID)
    delta: float = Field(..., allow_inf_nan=False)
    expected_current: float = Field(..., allow_inf_nan=False)
    reason: str = Field(..., min_length=1, max_length=512)
    evidence: Evidence


def _pnl_unknown(row: dict[str, Any]) -> bool:
    """P&L is unknown when flagged so or missing. Known P&L is never eligible, whatever exit_price says."""
    return row.get("pnl_unknown") is True or row.get("pnl") is None


def _log(kind: str, **fields: Any) -> None:
    logger.info(
        "%s %s", kind, " ".join(f"{k}={v}" for k, v in fields.items()), extra=fields
    )


router = APIRouter(prefix="/api/v1/trading", tags=["Trading State Corrections"])


@router.post("/positions/{position_id}/pnl-correction")
@_database_errors_as_503
async def correct_position_pnl(
    position_id: str,
    body: PnlCorrection,
    dry_run: bool = False,
    caller: str = Depends(require_tradeengine),
):
    repo = _repo()
    row = await repo.get_position(position_id)
    if row is None:
        raise HTTPException(status_code=404, detail="position not found")
    if row.get("status") != "closed":
        raise HTTPException(status_code=409, detail="position is not closed")
    after = body.after_values()
    before = {name: row.get(name) for name in _BEFORE_FIELDS}
    audit_id = f"{position_id}:{body.correction_source}"
    prior = await repo.get_audit(POSITION_AUDIT, audit_id)
    eligible = _pnl_unknown(row)
    applied_before = False
    if prior is not None:
        # Same source seen before: same values is a safe re-run, different values never overwrites.
        if prior.get("after") != after or prior.get("evidence") != body.evidence:
            raise HTTPException(
                status_code=409,
                detail="correction_source already used with different values",
            )
        if not eligible:
            # A no-op is true only while the row still holds the audited values.
            if any(row.get(name) != value for name, value in after.items()):
                raise HTTPException(
                    status_code=409,
                    detail="row no longer matches the audited correction",
                )
            return _position_result(
                position_id, "noop", dry_run, prior["before"], after
            )
        applied_before = True  # audit written, row write lost: finish the write
    elif not eligible:
        raise HTTPException(status_code=409, detail="position P&L is already known")
    if dry_run:
        return _position_result(position_id, "would_apply", True, before, after)

    if not applied_before:
        record = {
            "_id": audit_id,
            "position_id": position_id,
            "correction_source": body.correction_source,
            "caller": caller,
            "evidence": body.evidence,
            "before": before,
            "after": after,
            "applied_at": datetime.now(UTC),
        }
        try:
            await repo.insert_audit(POSITION_AUDIT, record)
        except DuplicateKeyError as exc:
            raise HTTPException(
                status_code=409, detail="concurrent correction; retry"
            ) from exc
    audited_before = prior["before"] if prior is not None else before
    if not await repo.correct_closed_position(position_id, after, audited_before):
        if not applied_before:
            await repo.delete_audit(POSITION_AUDIT, audit_id)
        raise HTTPException(
            status_code=409, detail="position changed or P&L is already known"
        )
    _schedule_mysql_copy()
    _log(
        "position_pnl_correction",
        position_id=position_id,
        source=body.correction_source,
        caller=caller,
        before=before,
        after=after,
    )
    return _position_result(position_id, "applied", False, before, after)


def _position_result(
    position_id: str,
    verdict: str,
    dry_run: bool,
    before: dict[str, Any],
    after: dict[str, Any],
) -> dict[str, Any]:
    return {
        "position_id": position_id,
        "verdict": verdict,
        "dry_run": dry_run,
        "before": before,
        "after": after,
    }


@router.post("/daily-pnl/{date_value}/adjustment")
@_database_errors_as_503
async def adjust_daily_pnl(
    date_value: date,
    body: DailyPnlAdjustment,
    dry_run: bool = False,
    caller: str = Depends(require_tradeengine),
):
    today = datetime.now(UTC).date()
    if date_value >= today:
        raise HTTPException(
            status_code=422, detail="only days before the current UTC day"
        )
    repo = _repo()
    day = date_value.isoformat()
    doc = await repo.get_daily_pnl(day)
    if doc is None:
        raise HTTPException(status_code=404, detail="daily P&L not found")
    current = doc.get("daily_pnl")
    after = body.expected_current + body.delta
    prior = await repo.get_audit(DAILY_AUDIT, body.adjustment_id)
    resume = False
    if prior is not None:
        same = (
            prior.get("date") == day
            and prior.get("delta") == body.delta
            and prior.get("expected_current") == body.expected_current
            and prior.get("reason") == body.reason
            and prior.get("evidence") == body.evidence
        )
        if not same:
            raise HTTPException(
                status_code=409, detail="adjustment_id already used with other values"
            )
        if current == after:
            return _daily_result(day, "noop", dry_run, body.expected_current, after)
        resume = True  # audit written, daily_pnl write lost: finish it
    if current != body.expected_current:
        raise HTTPException(
            status_code=409, detail="daily_pnl changed since read; re-read and retry"
        )
    if dry_run:
        return _daily_result(day, "would_apply", True, current, after)
    if not resume:
        record = {
            "_id": body.adjustment_id,
            "date": day,
            "delta": body.delta,
            "expected_current": body.expected_current,
            "after": after,
            "reason": body.reason,
            "evidence": body.evidence,
            "caller": caller,
            "applied_at": datetime.now(UTC),
        }
        try:
            await repo.insert_audit(DAILY_AUDIT, record)
        except DuplicateKeyError as exc:
            raise HTTPException(
                status_code=409, detail="concurrent adjustment; retry"
            ) from exc
    if not await repo.adjust_daily_pnl(day, body.expected_current, after):
        if not resume:
            await repo.delete_audit(DAILY_AUDIT, body.adjustment_id)
        raise HTTPException(
            status_code=409, detail="daily_pnl changed since read; re-read and retry"
        )
    _schedule_mysql_copy()
    _log(
        "daily_pnl_adjustment",
        date=day,
        adjustment_id=body.adjustment_id,
        caller=caller,
        before=current,
        after=after,
        reason=body.reason,
    )
    return _daily_result(day, "applied", False, current, after)


def _daily_result(
    day: str, verdict: str, dry_run: bool, before: float, after: float
) -> dict[str, Any]:
    return {
        "date": day,
        "verdict": verdict,
        "dry_run": dry_run,
        "before": before,
        "after": after,
    }
