"""A pnl event stored in both id forms during a rollout counts once in every reader (#1034)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from data_manager.db.repositories.lifecycle_repository import _lifecycle_summary
from data_manager.portfolio.drawdown_service import DrawdownService
from data_manager.services.pnl_dedupe import drop_rollout_duplicates

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)


def _row(realized: float, *, source: str | None = None, **payload: Any) -> dict:
    if source:
        payload["execution_event_id"] = source
    return {
        "decision_id": "D",
        "strategy_id": "S1",
        "pnl_kind": "closed",
        "timestamp": NOW,
        "order_id": "O1",
        "position_id": "P1",
        "realized_pnl_usd": realized,
        "unrealized_pnl_usd": None,
        "payload": payload,
    }


@pytest.mark.parametrize("legacy_first", [True, False])
def test_legacy_and_linked_rows_of_one_fill_count_once(legacy_first):
    legacy = _row(-40.0)
    linked = _row(-40.0, source="BTCUSDT:O1:1:filled")
    rows = [legacy, linked] if legacy_first else [linked, legacy]
    assert drop_rollout_duplicates(rows) == [linked]


def test_different_pnl_under_one_key_counts_twice():
    rows = [_row(-40.0), _row(-15.0, source="BTCUSDT:O1:2:filled")]
    assert drop_rollout_duplicates(rows) == rows


def test_one_legacy_row_pairs_with_one_linked_row_only():
    legacy = _row(-40.0)
    first = _row(-40.0, source="BTCUSDT:O1:1:filled")
    second = _row(-40.0, source="BTCUSDT:O1:2:filled")
    assert drop_rollout_duplicates([legacy, first, second]) == [first, second]
    assert drop_rollout_duplicates([legacy, _row(-40.0)]) == [legacy, _row(-40.0)]


def test_lookup_failed_rows_never_pair():
    legacy = _row(-40.0)
    flagged = _row(
        -40.0,
        source="BTCUSDT:O1:1:filled",
        legacy_ambiguous=True,
        legacy_ambiguous_reason="lookup_failed",
    )
    assert drop_rollout_duplicates([legacy, flagged]) == [legacy, flagged]


def test_another_instant_is_another_event():
    legacy = _row(-40.0)
    linked = {**_row(-40.0, source="x"), "timestamp": NOW + timedelta(microseconds=1)}
    assert drop_rollout_duplicates([legacy, linked]) == [legacy, linked]


@pytest.mark.asyncio
async def test_drawdown_counts_a_doubled_loss_once():
    rows = [
        {**_row(100.0), "decision_id": "D0", "timestamp": NOW - timedelta(seconds=5)},
        _row(-40.0),
        _row(-40.0, source="BTCUSDT:O1:1:filled"),
    ]
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.to_list = AsyncMock(return_value=rows)
    adapter = MagicMock(_connected=True)
    adapter.db.__getitem__.return_value.find.return_value = cursor
    repo = AsyncMock()
    repo.get_latest = AsyncMock(return_value=None)
    svc = DrawdownService(mongodb_adapter=adapter, characterization_repository=repo)

    result = await svc.compute("S1")
    assert result.events_evaluated == 2
    assert result.current_equity_usd == pytest.approx(60.0)
    assert result.current_drawdown_pct == pytest.approx(40.0)


def test_lifecycle_summary_counts_a_doubled_fill_once():
    rows = [_row(-40.0), _row(-40.0, source="BTCUSDT:O1:1:filled")]
    summary = _lifecycle_summary({"action": "close"}, [], rows)
    assert summary["realized_pnl_usd"] == pytest.approx(-40.0)


@pytest.mark.parametrize("reason", ["lookup_failed", "ambiguous"])
def test_flagged_unlinked_row_is_never_dropped(reason):
    """#1034: an unlinked row stored flagged next to a possible twin is a real fill until proven otherwise."""
    flagged = _row(-40.0, legacy_ambiguous=True, legacy_ambiguous_reason=reason)
    linked = _row(-40.0, source="BTCUSDT:O1:1:filled")
    assert drop_rollout_duplicates([flagged, linked]) == [flagged, linked]


@pytest.mark.parametrize("reason", ["ambiguous", "lookup_failed", None])
def test_flagged_linked_row_never_pairs(reason):
    """#1034: a linked row stored flagged next to an old row keeps both; only unflagged pairs dedupe."""
    legacy = _row(-40.0)
    flags = {"legacy_ambiguous": True}
    if reason:
        flags["legacy_ambiguous_reason"] = reason
    linked = _row(-40.0, source="BTCUSDT:O1:1:filled", **flags)
    assert drop_rollout_duplicates([legacy, linked]) == [legacy, linked]
