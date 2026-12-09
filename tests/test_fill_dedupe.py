"""Order-level and per-trade fills of one order are booked once by every reader (#1034)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from data_manager.api.routes.analysis import (
    _calculate_strategy_performance,
    _leg_aware_pnl,
)
from data_manager.services.fill_dedupe import drop_order_level_fills
from data_manager.services.pnl_calculator import PnlCalculator
from data_manager.services.round_book import replay_book

T0 = datetime(2026, 12, 1, 12, tzinfo=UTC)


def _row(order_id: str, side: str, qty: float, price: float, seconds: int, **kw: Any):
    row = {
        "strategy_id": "S1",
        "symbol": "BTCUSDT",
        "order_id": order_id,
        "event_type": "filled",
        "side": side,
        "fill_qty": qty,
        "fill_price": price,
        "price": price,
        "timestamp": T0 + timedelta(seconds=seconds),
        "reason": "binance_filled",
        "payload": {},
    }
    row.update(kw)
    return row


def _mixed_rows() -> list[dict[str, Any]]:
    # The order-level row is earlier and at a different price, so booking it shows in the realized P&L.
    return [
        _row("E1", "buy", 3.0, 90.0, 0),
        *(
            _row(
                "E1",
                "buy",
                1.0,
                100.0,
                i,
                reason="user_data_stream_fill",
                payload={"trade_id": str(i)},
            )
            for i in (1, 2, 3)
        ),
        _row("X1", "sell", 3.0, 110.0, 10, payload={"reduce_only": True}),
    ]


def test_drop_order_level_fills_keeps_per_trade_rows_only_for_that_order():
    rows = _mixed_rows() + [_row("E2", "buy", 1.0, 100.0, 20)]
    kept = drop_order_level_fills(rows)
    assert [(r["order_id"], r["reason"]) for r in kept] == [
        ("E1", "user_data_stream_fill"),
        ("E1", "user_data_stream_fill"),
        ("E1", "user_data_stream_fill"),
        ("X1", "binance_filled"),
        ("E2", "binance_filled"),
    ]


def test_round_book_replay_books_each_fill_once():
    book = replay_book(_mixed_rows())
    assert book.realized_total("S1") == pytest.approx(30.0)


def test_pnl_calculator_reader_books_each_fill_once():
    result = _calculate_strategy_performance(_mixed_rows())
    assert result["breakdown"].realized == pytest.approx(30.0)
    calc = PnlCalculator()
    for row in _mixed_rows():
        calc.apply_fill(row)
    # Without the dedupe the order is booked twice and the earlier 90.0 lot is the one sold.
    assert calc.strategy_pnl("S1").realized == pytest.approx(60.0)


def test_leg_aware_pnl_books_each_fill_once():
    result = _leg_aware_pnl(_mixed_rows(), None, "S1")
    assert result["realized"] == pytest.approx(30.0)
