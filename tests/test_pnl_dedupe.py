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
    # Two linked rows match one legacy row: it cannot be told which it doubles, so all count.
    assert drop_rollout_duplicates([legacy, first, second]) == [legacy, first, second]
    assert drop_rollout_duplicates([legacy, _row(-40.0)]) == [legacy, _row(-40.0)]


def test_another_instant_is_another_event():
    legacy = _row(-40.0)
    linked = {**_row(-40.0, source="x"), "timestamp": NOW + timedelta(microseconds=1)}
    assert drop_rollout_duplicates([legacy, linked]) == [legacy, linked]


@pytest.mark.asyncio
async def test_drawdown_counts_a_doubled_loss_once():
    rows = [
        {**_row(100.0), "decision_id": "D0", "timestamp": NOW - timedelta(seconds=5)},
        # The new pod stored the linked row first; the old pod stored its legacy row after it, unchecked.
        _row(-40.0, source="BTCUSDT:O1:1:filled"),
        _row(-40.0),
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


def test_distinct_fills_with_identical_match_fields_are_both_kept():
    """#1034: two trades of one order can share every match field; the flagged row is a real fill."""
    legacy = _row(-40.0)  # trade 1, from an old pod
    trade_2 = _row(
        -40.0,
        source="BTCUSDT:O1:2:filled",
        legacy_ambiguous=True,
        legacy_ambiguous_reason="ambiguous",
    )
    assert drop_rollout_duplicates([legacy, trade_2]) == [legacy, trade_2]


@pytest.mark.parametrize("flagged_side", ["linked", "legacy"])
@pytest.mark.parametrize("reason", ["ambiguous", "lookup_failed", None])
def test_flagged_row_never_pairs(flagged_side, reason):
    """#1034: a flagged row is kept as written, on either side, whatever the reason."""
    flags: dict[str, Any] = {"legacy_ambiguous": True}
    if reason:
        flags["legacy_ambiguous_reason"] = reason
    legacy = _row(-40.0, **(flags if flagged_side == "legacy" else {}))
    linked = _row(
        -40.0,
        source="BTCUSDT:O1:1:filled",
        **(flags if flagged_side == "linked" else {}),
    )
    assert drop_rollout_duplicates([legacy, linked]) == [legacy, linked]


def test_flagged_rows_with_different_pnl_both_count():
    flags = {"legacy_ambiguous": True, "legacy_ambiguous_reason": "ambiguous"}
    rows = [_row(-40.0), _row(-15.0, source="BTCUSDT:O1:2:filled", **flags)]
    assert drop_rollout_duplicates(rows) == rows
