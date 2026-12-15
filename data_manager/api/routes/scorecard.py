"""Cost-aware strategy scorecard routes (petrosa-data-manager#468). Read-only.

``GET /analysis/scorecard`` (also under ``/api/v1/analysis``), ``/scorecard/evaluate`` and the keep/kill input of
the CIO, ``/strategy-net-r`` (petrosa-cio#299). Computed from the round book over ``execution_events``; the stop a
position carried comes from its ``positions`` row, the CIO mode from ``cio_decisions`` (a decision older than that
collection's retention reads as mode ``unknown``). Each round's net also carries its funding share and the
response reconciles with the ledger of the period (petrosa-data-manager#556).
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, HTTPException, Query

import constants
import data_manager.api.app as api_module
from data_manager.api.routes.analysis import _run_heavy
from data_manager.db.repositories.ledger_repository import LedgerRepository
from data_manager.services.fill_dedupe import drop_order_level_fills
from data_manager.services.round_book import (
    FILL_EVENT_TYPES,
    OpenRound,
    RoundBook,
    _when,
)
from data_manager.services.scorecard import (
    GROUP_BYS,
    ScoredRound,
    evaluate,
    in_period,
    s as dec_str,
    score_rounds,
    scorecard,
    stop_fraction_of,
    strategy_net_r,
)
from data_manager.services.scorecard_funding import (
    MARK_HOURS,
    Exposure,
    FundingAllocation,
    allocate_funding,
)
from data_manager.services.scorecard_ledger import period_ledger

logger = logging.getLogger(__name__)

router = APIRouter()

_MAX_FILLS = 200_000


def _source_cause(exc: BaseException) -> str:
    """A non-empty cause for a failed source read: the message if present, else the timeout budget or type."""
    message = str(exc)
    if message:
        return message
    if isinstance(exc, TimeoutError):
        return f"timed out after {constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS:g}s"
    return type(exc).__name__


async def _load_fills(end: datetime | None) -> list[dict[str, Any]]:
    from data_manager.api.routes import strategy_net_r

    return await strategy_net_r._load_fills(end)


async def _load_stops(position_ids: list[str]) -> dict[str, Decimal]:
    """position id -> the stop fraction the position carried, from its row."""
    from data_manager.api.routes import strategy_net_r

    return await strategy_net_r._load_stops(position_ids)


async def _load_decisions(decision_ids: list[str]) -> dict[str, dict[str, Any]]:
    """decision id -> {"source", "stop_fraction"} from ``cio_decisions``."""
    from data_manager.api.routes import strategy_net_r

    return await strategy_net_r._load_decisions(decision_ids)


@dataclass
class Scored:
    """The scored closed rounds with what the funding allocation and the ledger reconciliation need."""

    rounds: list[ScoredRound]
    book: RoundBook
    open_rounds: list[OpenRound]
    funding_income: dict[tuple[str, date], Decimal] | None
    allocation: FundingAllocation | None
    days_missing: list[str]
    funding_error: str | None
    status: str = "complete"
    source_errors: dict[str, str] | None = None
    source: str = "execution_events"
    as_of: str | None = None


async def _load_funding(
    first: date, last: date
) -> tuple[dict[tuple[str, date], Decimal], set[date]]:
    """Exchange funding income per (symbol, day) and the days that have a ledger revision."""
    manager = api_module.db_manager
    if not manager or not getattr(manager, "mysql_adapter", None):
        raise RuntimeError("MySQL is unavailable")
    repository = LedgerRepository(manager.mysql_adapter, None)
    return await asyncio.to_thread(repository.funding_by_symbol_day, first, last)


# petrosa-data-manager#820: the book over every cached fill (up to 200k rows) was rebuilt on the event
# loop for each request. It is built in the analytics executor and kept per fill-cache load (and
# `end`), so a request only filters by period. shortcut: one entry, keyed on the process-local
# fill-cache load time, so a scorecard with a different `to` rebuilds; upgrade if that gets common.
_Built = tuple[RoundBook, datetime | None, bool]  # book, latest fill time, any fills
_BookKey = tuple[float, datetime | None]
_book_cache: tuple[_BookKey, _Built] | None = None


def _fill_cache_key(end: datetime | None) -> _BookKey | None:
    from data_manager.api.routes import strategy_net_r

    loaded_at = strategy_net_r._fill_loaded_at
    return (loaded_at, end) if loaded_at else None


def _build_book(fills: list[dict[str, Any]]) -> _Built:
    """Sort the fills and apply them to a fresh book; runs off the event loop."""
    fills.sort(key=lambda row: _when(row) or datetime.min.replace(tzinfo=UTC))
    book = RoundBook()
    for row in drop_order_level_fills(fills):
        book.apply(row)
    times = [_when(row) for row in fills]
    latest = max((t for t in times if t is not None), default=None)
    return book, latest, bool(fills)


async def _scored(start: datetime | None, end: datetime | None) -> Scored:
    manager = api_module.db_manager
    from data_manager.services.historic_analytics import get_mysql_adapter

    mysql = get_mysql_adapter(manager)
    mongodb = getattr(manager, "mongodb_adapter", None) if manager is not None else None
    if mongodb is None and mysql is None:
        raise HTTPException(status_code=503, detail="MongoDB is unavailable")
    source_errors: dict[str, str] = {}
    try:
        before = _fill_cache_key(end)
        fills = await asyncio.wait_for(
            _load_fills(end), constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS
        )
        key = _fill_cache_key(end)
        if before is not None and before != key:
            key = None  # the fill cache refreshed during the read: do not pair the old rows with the new key
        global _book_cache
        if key is not None and _book_cache is not None and _book_cache[0] == key:
            built = _book_cache[1]
        else:
            built = await _run_heavy(_build_book, fills)
            if key is not None:
                _book_cache = (key, built)
        book, latest, has_fills = built
        if not has_fills:
            return Scored(
                [],
                RoundBook(),
                [],
                None,
                None,
                [],
                "execution_events returned no usable rows",
                "incomplete",
                {"execution_events": "no usable rows"},
                "execution_events_mysql" if mysql is not None else "execution_events",
                None,
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("scorecard: read failed: %s", exc, exc_info=True)
        return Scored(
            [],
            RoundBook(),
            [],
            None,
            None,
            [],
            _source_cause(exc),
            "unavailable",
            {"execution_events": _source_cause(exc)},
        )
    position_ids = sorted({p for r in book.closed for p in r.position_ids})
    decision_ids = sorted({d for r in book.closed for d in r.decision_ids})
    try:
        stops = await asyncio.wait_for(
            _load_stops(position_ids), constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS
        )
    except Exception as exc:
        logger.error("scorecard: positions read failed: %s", exc, exc_info=True)
        stops = {}
        source_errors["positions"] = _source_cause(exc)
    try:
        decisions = await asyncio.wait_for(
            _load_decisions(decision_ids),
            constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.error("scorecard: decisions read failed: %s", exc, exc_info=True)
        decisions = {}
        source_errors["cio_decisions"] = _source_cause(exc)
    open_rounds = book.open_cycles()
    exposures = [
        Exposure(
            i, r.symbol, r.opened_at, r.closed_at, r.entry_notional, r.position_side
        )
        for i, r in enumerate(book.closed)
    ] + [
        Exposure(
            len(book.closed) + j,
            o.symbol,
            o.opened_at,
            None,
            o.entry_notional,
            o.position_side,
        )
        for j, o in enumerate(open_rounds)
    ]
    funding_income: dict[tuple[str, date], Decimal] | None = None
    allocation: FundingAllocation | None = None
    days_missing: list[str] = []
    funding_error: str | None = None
    opened = [e.opened_at for e in exposures] + ([start] if start else [])
    if opened:
        first = min(opened).astimezone(UTC).date()
        last = (end or datetime.now(UTC)).astimezone(UTC).date()
        try:
            funding_income, present = await asyncio.wait_for(
                _load_funding(first, last),
                constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS,
            )
            allocation = allocate_funding(exposures, funding_income)
            days_missing = [
                (first + timedelta(days=i)).isoformat()
                for i in range((last - first).days + 1)
                if (first + timedelta(days=i)) not in present
            ]
        except Exception as exc:  # the scorecard still serves, without funding
            logger.warning("scorecard: funding unavailable: %s", exc)
            funding_error = _source_cause(exc)
            source_errors["funding"] = funding_error
    else:
        funding_income, allocation = {}, FundingAllocation()
    income = allocation.income_by_round() if allocation else {}
    funding_cost = {i: -income.get(i, Decimal(0)) for i in range(len(book.closed))}
    scored = score_rounds(
        book.closed, stops=stops, decisions=decisions, funding_cost=funding_cost
    )
    return Scored(
        scored,
        book,
        open_rounds,
        funding_income,
        allocation,
        days_missing,
        funding_error,
        "incomplete" if source_errors else "complete",
        source_errors,
        "execution_events_mysql" if mysql is not None else "execution_events",
        latest.isoformat() if latest is not None else None,
    )


def _funding_block(data: Scored, ledger: dict[str, Any]) -> dict[str, Any]:
    block: dict[str, Any] = {
        "status": ledger["funding"]["status"],
        "source": "ledger_exchange_daily, latest revision of each day",
        "method": (
            "funding is charged to rounds open at the 00:00/08:00/16:00 UTC marks, pro rata by entry notional x "
            "marks held, per symbol and day; what no known round held is unallocated"
        ),
        "marks_utc": list(MARK_HOURS),
        "days_missing": data.days_missing,
        "hedged_symbol_days": len(data.allocation.hedged_symbol_days)
        if data.allocation
        else None,
        **{k: v for k, v in ledger["funding"].items() if k != "status"},
    }
    if data.funding_error:
        block["error"] = data.funding_error
    return block


def _decimal_env(name: str) -> Decimal | None:
    try:
        return Decimal(os.environ[name])
    except (KeyError, InvalidOperation):
        return None


def _int_env(name: str) -> int | None:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return None


def _open_counts(book: RoundBook, group_by: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for strategy_id, symbol in book.open_rounds():
        key = (
            f"{strategy_id}/{symbol}" if group_by == "strategy_symbol" else strategy_id
        )
        if group_by != "cio_mode":
            counts[key] = counts.get(key, 0) + 1
    return counts


@router.get("/scorecard")
async def get_scorecard(
    from_: datetime | None = Query(
        None, alias="from", description="Rounds closed at or after this time (UTC)"
    ),
    to: datetime | None = Query(
        None, description="Rounds closed before this time (UTC)"
    ),
    group_by: str = Query("strategy", pattern="^(strategy|strategy_symbol|cio_mode)$"),
) -> dict[str, Any]:
    """Metrics per group, net of fees, by the close time of each round. Open rounds are counted apart."""
    assert group_by in GROUP_BYS
    data = await _scored(from_, to)
    if data.status == "unavailable":
        return {
            "status": data.status,
            "reason": "required scorecard source is unavailable",
            "groups": {},
            "source_errors": data.source_errors or {},
            "period": {
                "from": from_.isoformat() if from_ else None,
                "to": to.isoformat() if to else None,
            },
        }
    selected = in_period(data.rounds, from_, to)
    body = scorecard(
        selected,
        group_by,
        _int_env("SCORECARD_MIN_TRADES"),
        _open_counts(data.book, group_by),
    )
    ledger = period_ledger(
        closed=data.rounds,
        selected=selected,
        open_rounds=data.open_rounds,
        unattributed=data.book.unattributed_fills,
        start=from_,
        end=to,
        funding_income=data.funding_income,
        allocation=data.allocation,
    )
    group = ledger.pop("unattributed_group")
    body["groups_net"] = body["total_net"]
    body["unattributed"] = group
    body["total_net"] = ledger["total_net"]
    body["total_fees"] = dec_str(Decimal(body["total_fees"]) + Decimal(group["fees"]))
    body["total_funding"] = ledger["funding"]["exchange_total_cost"]
    body["open_entry_fee_delta"] = ledger["open_entry_fee_delta"]
    body["funding"] = _funding_block(data, ledger)
    ledger.pop("funding")
    body["conservation"] = ledger
    body["status"] = data.status
    body["source_errors"] = data.source_errors or {}
    body["source"] = data.source
    body["as_of"] = data.as_of
    body["period"] = {
        "from": from_.isoformat() if from_ else None,
        "to": to.isoformat() if to else None,
    }
    return body


@router.get("/scorecard/evaluate")
async def get_scorecard_evaluation(
    from_: datetime | None = Query(None, alias="from"),
    to: datetime | None = Query(None),
    group_by: str = Query("strategy", pattern="^(strategy|strategy_symbol|cio_mode)$"),
    capital: Decimal | None = Query(
        None, description="Capital the drawdown fraction is measured against"
    ),
) -> dict[str, Any]:
    """keep / watch / disable per group against configured thresholds; only reports, never changes state."""
    data = await _scored(from_, to)
    minimum = _int_env("SCORECARD_MIN_TRADES")
    card = scorecard(
        in_period(data.rounds, from_, to),
        group_by,
        minimum,
        _open_counts(data.book, group_by),
    )
    if data.status != "complete":
        return {
            "status": data.status,
            "reason": "scorecard sources are incomplete",
            "groups": {},
            "source_errors": data.source_errors or {},
            "writes": 0,
        }
    return evaluate(
        card["groups"],
        min_trades=minimum,
        min_expectancy_net=_decimal_env("SCORECARD_MIN_EXPECTANCY_NET"),
        max_dd_fraction=_decimal_env("SCORECARD_MAX_DD_FRACTION"),
        capital=capital,
    )


@router.get("/strategy-net-r")
async def get_strategy_net_r() -> dict[str, Any]:
    """Per strategy: net R per closed round (oldest first), the cumulative net loss and the closed-round count:
    the keep/kill input of the CIO (petrosa-cio#299).

    This is the handler that serves the path (this router is registered before ``strategy_net_r``'s). With
    ``strategy_stats_source=ground_truth`` (petrosa-data-manager#842) it is served from the exchange-truth
    snapshot under the same switch as the performance and rounds contracts."""
    from data_manager.api.routes import analysis
    from data_manager.services import strategy_stats_source

    if await strategy_stats_source.get_source(api_module.db_manager) == (
        strategy_stats_source.GROUND_TRUTH
    ):
        return strategy_stats_source.net_r_from_snapshot(
            await analysis._ground_truth_snapshot()
        )
    data = await _scored(None, None)
    if data.status != "complete":
        return {
            "status": data.status,
            "strategies": {},
            "source_errors": data.source_errors or {},
        }
    return strategy_net_r(data.rounds)
