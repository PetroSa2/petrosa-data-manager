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


def test_stream_gap_keeps_the_unbooked_rest_of_the_order_level_row():
    rows = [
        _row("E1", "buy", 3.0, 90.0, 0, pnl=3.0),
        _row(
            "E1",
            "buy",
            1.0,
            100.0,
            1,
            reason="user_data_stream_fill",
            payload={"trade_id": "1"},
        ),
    ]
    kept = drop_order_level_fills(rows)
    assert [(r["reason"], r["fill_qty"]) for r in kept] == [
        ("binance_filled", 2.0),
        ("user_data_stream_fill", 1.0),
    ]
    assert kept[0]["pnl"] == pytest.approx(2.0)
    assert rows[0]["fill_qty"] == 3.0  # the stored row is not changed


def test_realized_live_sum_counts_an_order_once():
    from data_manager.services.strategy_realized_live import _sum_fills

    rows = [
        _row("X1", "sell", 2.0, 110.0, 0, pnl=4.0),
        *(
            _row(
                "X1",
                "sell",
                1.0,
                110.0,
                i,
                pnl=2.0,
                reason="user_data_stream_fill",
                payload={"trade_id": str(i)},
            )
            for i in (1, 2)
        ),
    ]
    assert _sum_fills(rows)["delta"] == pytest.approx(4.0)


def _event(reason: str, qty: float, trade_id: str | None = None):
    from data_manager.models.execution_event import ExecutionEvent

    return ExecutionEvent(
        decision_id="D",
        strategy_id="S1",
        order_id="E1",
        event_type="filled",
        timestamp=T0,
        reason=reason,
        symbol="BTCUSDT",
        side="buy",
        fill_qty=qty,
        price=100.0,
        payload={"trade_id": trade_id} if trade_id else {},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("order_level_first", [True, False])
@pytest.mark.parametrize("stream_trades", [3, 2])
async def test_live_publisher_books_an_order_once(order_level_first, stream_trades):
    from unittest.mock import AsyncMock, MagicMock

    from data_manager.services.pnl_publisher import PnlEventPublisher

    pub = PnlEventPublisher(nats_client=MagicMock(publish=AsyncMock()))
    order_level = _event("binance_filled", 3.0)
    trades = [
        _event("user_data_stream_fill", 1.0, str(i))
        for i in range(1, stream_trades + 1)
    ]
    for event in (
        [order_level, *trades] if order_level_first else [*trades, order_level]
    ):
        await pub.on_persisted(event)
    position = pub.calculator.position_summary()
    assert [p["long_qty"] for p in position] == [pytest.approx(3.0)]
    exit_fill = _event("oco_exit_take_profit", 3.0)
    exit_fill.order_id, exit_fill.side, exit_fill.price = "X1", "sell", 110.0
    exit_fill.payload = {"reduce_only": True}
    await pub.on_persisted(exit_fill)
    assert pub.calculator.strategy_pnl("S1").realized == pytest.approx(30.0)
    assert pub.calculator.position_summary()[0]["long_qty"] == pytest.approx(0.0)
