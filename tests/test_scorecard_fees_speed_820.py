"""petrosa-data-manager#820: scorecard fees come from the MySQL columns, and the book is built once, off the loop."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from data_manager.api.routes import (
    scorecard as route,
    strategy_net_r,
)
from data_manager.services.historic_analytics import (
    EXECUTION_EVENT_ANALYTICS_COLUMNS,
    read_execution_events,
)

T0 = datetime(2026, 12, 14, 12, 0)


def _mysql_row(side: str, price: str, minutes: int, fee: str) -> dict:
    """A row as MySQL returns it: fee in its own column, none in the payload."""
    when = T0 + timedelta(minutes=minutes)
    return {
        "timestamp": when,
        "decision_id": "d1",
        "order_id": f"o{minutes}",
        "strategy_id": "s1",
        "event_type": "filled",
        "symbol": "BTCUSDT",
        "side": side,
        "qty": Decimal("1"),
        "fill_qty": Decimal("1"),
        "fill_quantity": Decimal("1"),
        "price": Decimal(price),
        "fill_price": Decimal(price),
        "fill_time": when,
        "reason": None,
        "fee": Decimal(fee),
        "fee_asset": "USDT",
        "pnl": None,
        "payload": {"strategy_id": "s1"},
    }


class _FakeMysql:
    """find_paginated honours ``columns`` like the real adapter: other columns are not returned."""

    def __init__(self, rows: list[dict]):
        self.rows = rows

    def query_range(self, *a, **k):
        return []

    def find_paginated(self, table, *, columns=None, **kwargs):
        keep = columns or tuple(self.rows[0])
        return [{c: r[c] for c in keep if c in r} for r in self.rows], None


def _rows() -> list[dict]:
    return [_mysql_row("buy", "100", 0, "0.01"), _mysql_row("sell", "110", 5, "0")]


def test_analytics_columns_include_fee_fee_asset_and_pnl_but_not_fee_status():
    assert {"fee", "fee_asset", "pnl"} <= set(EXECUTION_EVENT_ANALYTICS_COLUMNS)
    assert "fee_status" not in EXECUTION_EVENT_ANALYTICS_COLUMNS


@pytest.fixture(autouse=True)
def _fresh():
    strategy_net_r._reset_fill_cache()
    route._book_cache = None
    yield
    strategy_net_r._reset_fill_cache()
    route._book_cache = None


def _patched(rows: list[dict], build=None):
    mysql = _FakeMysql(rows)
    return (
        patch.object(
            route.api_module, "db_manager", SimpleNamespace(mysql_adapter=mysql)
        ),
        patch.object(
            strategy_net_r.api_module,
            "db_manager",
            SimpleNamespace(mysql_adapter=mysql),
        ),
        patch.object(route, "_load_stops", AsyncMock(return_value={})),
        patch.object(route, "_load_decisions", AsyncMock(return_value={})),
        patch.object(route, "_load_funding", AsyncMock(return_value=({}, set()))),
    )


def _enter(patches):
    from contextlib import ExitStack

    stack = ExitStack()
    for p in patches:
        stack.enter_context(p)
    return stack


@pytest.mark.asyncio
async def test_mysql_fill_fee_reaches_the_round_fees():
    rows, _ = read_execution_events(_FakeMysql(_rows()))
    assert rows[0]["fee"] == Decimal("0.01")
    with _enter(_patched(_rows())):
        data = await route._scored(None, None)
    assert [r.fees for r in data.book.closed] == [Decimal("0.01")]


@pytest.mark.asyncio
async def test_book_is_built_once_per_fill_cache_load_and_off_the_loop():
    loop_thread = threading.get_ident()
    seen: list[int] = []
    real = route._build_book

    def spy(fills):
        seen.append(threading.get_ident())
        return real(fills)

    with _enter(_patched(_rows())), patch.object(route, "_build_book", spy):
        first = await route._scored(None, None)
        second = await route._scored(None, None)
        assert second.book is first.book
        assert len(seen) == 1
        assert seen[0] != loop_thread
        strategy_net_r._fill_loaded_at += 1  # a new fill-cache load
        third = await route._scored(None, None)
    assert len(seen) == 2
    assert third.book is not first.book
