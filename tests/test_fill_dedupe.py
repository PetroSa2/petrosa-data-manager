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


@pytest.mark.asyncio
async def test_pnl_rows_one_per_fill_and_one_across_pods(monkeypatch):
    """#1034: two fills of one decision at one instant are two pnl rows; two pods publishing them still two."""
    import json
    from unittest.mock import AsyncMock, MagicMock

    from pymongo.errors import DuplicateKeyError

    from data_manager.consumer.execution_events_consumer import ExecutionEventsConsumer
    from data_manager.consumer.pnl_consumer import PnlConsumer
    from data_manager.services.pnl_publisher import PnlEventPublisher

    def store() -> tuple[MagicMock, dict[str, dict]]:
        docs: dict[str, dict] = {}

        async def insert_one(doc):
            if doc["_id"] in docs:
                raise DuplicateKeyError("dup")
            docs[doc["_id"]] = doc

        collection = MagicMock(
            insert_one=AsyncMock(side_effect=insert_one),
            find_one=AsyncMock(return_value=None),
        )
        manager = MagicMock()
        manager.mongodb_adapter.db.__getitem__.return_value = collection
        manager.mongodb_adapter._prepare_for_bson = lambda d: d
        return manager, docs

    monkeypatch.setenv("PETROSA_EXECUTION_EVENTS_MYSQL_PERSIST_ENABLED", "false")
    monkeypatch.setattr(PnlConsumer, "_schedule_mysql_persist", lambda *a, **k: None)
    events_db, _ = store()
    published: list[bytes] = []

    async def publish(_subject, data):
        published.append(data)

    pods = []
    for _ in range(2):
        publisher = PnlEventPublisher(
            nats_client=MagicMock(publish=AsyncMock(side_effect=publish))
        )
        pods.append(
            ExecutionEventsConsumer(
                db_manager=events_db, on_persisted=publisher.on_persisted
            )
        )
    fills = [
        {
            "decision_id": "D",
            "strategy_id": "S1",
            "order_id": "E1",
            "event_type": "filled",
            "timestamp": T0.isoformat(),
            "reason": "user_data_stream_fill",
            "symbol": "BTCUSDT",
            "side": "buy",
            "fill_qty": 1.0,
            "price": 100.0,
            "trade_id": str(i),
        }
        for i in (1, 2)
    ]
    for body in fills:
        for consumer in pods:
            msg = MagicMock(subject="execution.events.S1")
            msg.data.decode.return_value = json.dumps(body)
            await consumer._process_message(msg)
    assert len(published) == 4  # each pod publishes each fill

    pnl_db, pnl_rows = store()
    pnl_consumer = PnlConsumer(nats_client=MagicMock(), db_manager=pnl_db)
    for data in published:
        msg = MagicMock(subject="pnl.events.S1")
        msg.data.decode.return_value = data.decode()
        await pnl_consumer._process_message(msg)
    assert len(pnl_rows) == 2
    assert {row["decision_id"] for row in pnl_rows.values()} == {"D"}


@pytest.mark.asyncio
async def test_non_fill_events_do_not_evict_booked_fill_ids(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    import data_manager.services.pnl_publisher as pnl_publisher

    monkeypatch.setattr(pnl_publisher, "_ORDER_FILLS_CAP", 1)
    pub = pnl_publisher.PnlEventPublisher(nats_client=MagicMock(publish=AsyncMock()))
    fill = _event("user_data_stream_fill", 1.0, "1")
    await pub.on_persisted(fill)
    for i in range(5):
        placed = _event("binance_accepted", 1.0)
        placed.event_type, placed.order_id = "placed", f"P{i}"
        await pub.on_persisted(placed)
    await pub.on_persisted(fill)  # a redelivery after the non-fill churn
    assert pub.calculator.position_summary()[0]["long_qty"] == pytest.approx(1.0)


def test_slippage_report_counts_a_flagged_legacy_and_trade_pair_once():
    from data_manager.services.slippage_report import build_report

    legacy = _row(
        "E1",
        "buy",
        1.0,
        100.0,
        0,
        reason="user_data_stream_fill",
        slippage_bp=4.0,
        payload={"trade_id": "7", "regime_at_fill": "trend"},
    )
    flagged = {
        **legacy,
        "payload": {**legacy["payload"], "legacy_check_failed": True},
    }
    report = build_report([legacy, flagged], {})
    assert report["fills_considered"] == 1
    assert report["overall"]["count"] == 1


def test_order_level_row_is_not_covered_by_trades_of_another_symbol():
    order_level = _row("E1", "buy", 1.0, 100.0, 0)
    trade_elsewhere = _row(
        "E1",
        "buy",
        1.0,
        100.0,
        1,
        symbol="ETHUSDT",
        reason="user_data_stream_fill",
        payload={"trade_id": "1"},
    )
    assert drop_order_level_fills([order_level, trade_elsewhere]) == [
        order_level,
        trade_elsewhere,
    ]
