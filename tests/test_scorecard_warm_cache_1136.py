"""petrosa-data-manager#1136: the first scorecard request of a process must not pay for the full fills read."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

import data_manager.api.app as api_module
from data_manager.api.routes import (
    analysis,
    scorecard as route,
    strategy_net_r,
)
from data_manager.services import performance_snapshots

NOW = datetime.now(UTC).replace(tzinfo=None)  # MySQL returns naive UTC times
BUDGET = 0.2


def _row(order: int, side: str, price: str, when: datetime) -> dict[str, Any]:
    """A fill as the MySQL copy returns it: Decimals, a naive time, the fee in its own column."""
    return {
        "timestamp": when,
        "decision_id": f"d{order}",
        "order_id": f"o{order}",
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
        "fee": Decimal("0.01"),
        "fee_asset": "USDT",
        "pnl": None,
        "payload": {"strategy_id": "s1"},
    }


def _rounds() -> list[dict[str, Any]]:
    """One round closed three days ago, one closed eight hours ago."""
    return [
        _row(1, "buy", "100", NOW - timedelta(days=4)),
        _row(2, "sell", "110", NOW - timedelta(days=3)),
        _row(3, "buy", "100", NOW - timedelta(hours=9)),
        _row(4, "sell", "90", NOW - timedelta(hours=8)),
    ]


class _SlowMysql:
    """The full fills read takes longer than the request budget, as it does live."""

    def __init__(self, *, seconds: float = BUDGET * 3, failures: int = 0) -> None:
        self.rows = _rounds()
        self.seconds = seconds
        self.failures = failures
        self.reads = 0
        self.lock = threading.Lock()

    def query_range(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    def find_paginated(
        self, table: str, *, columns: tuple[str, ...], **kwargs: Any
    ) -> tuple[list[dict[str, Any]], None]:
        assert table == "execution_events"
        with self.lock:
            self.reads += 1
            fail = self.reads <= self.failures
        time.sleep(self.seconds)
        if fail:
            raise RuntimeError("Lost connection to MySQL server during query")
        return [{c: r[c] for c in columns} for r in self.rows], None


@pytest.fixture(autouse=True)
def _service(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def idle(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(api_module, "db_manager", None)
    monkeypatch.setattr(api_module, "_database_ready", None)
    monkeypatch.setattr(
        api_module, "_configured_strategy_ids", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(analysis, "warm_scoped_rounds", idle)
    monkeypatch.setattr(performance_snapshots, "supervise", idle)
    monkeypatch.setattr(route, "_load_stops", AsyncMock(return_value={}))
    monkeypatch.setattr(route, "_load_decisions", AsyncMock(return_value={}))
    monkeypatch.setattr(route, "_load_funding", AsyncMock(return_value=({}, set())))
    monkeypatch.setattr(route.constants, "ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS", BUDGET)
    route._book_cache = None
    yield
    route._book_cache = None
    api_module.unpublish_database()


async def _until(condition: Any, seconds: float = 5.0) -> bool:
    """Wait for a background effect; False (not an error) when it never comes."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return False


async def _ask(days: int | None) -> dict[str, Any]:
    start = None if days is None else datetime.now(UTC) - timedelta(days=days)
    body: dict[str, Any] = await route.get_scorecard(start, None, "strategy")
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize(("days", "trades"), [(None, 2), (5, 2), (1, 1)])
async def test_first_request_of_a_warmed_process_is_complete_for_any_range(
    days, trades
):
    mysql = _SlowMysql()
    async with api_module.lifespan(FastAPI()):
        assert mysql.reads == 0  # the database is not published yet
        api_module.publish_database(SimpleNamespace(mysql_adapter=mysql))
        await _until(lambda: strategy_net_r._fill_rows is not None, seconds=2)
        body = await _ask(days)
    assert body["source_errors"] == {}
    assert body["status"] == "complete"
    assert body["source"] == "execution_events_mysql"
    assert body["groups"]["s1"]["n_trades"] == trades
    assert mysql.reads == 1  # the request itself read nothing


@pytest.mark.asyncio
async def test_request_during_the_warm_up_shares_its_read() -> None:
    mysql = _SlowMysql()
    async with api_module.lifespan(FastAPI()):
        api_module.publish_database(SimpleNamespace(mysql_adapter=mysql))
        assert await _until(lambda: mysql.reads == 1)
        early = await _ask(5)  # still inside the budget rule: it does not wait longer
        assert await _until(lambda: strategy_net_r._fill_rows is not None)
        later = await _ask(5)
    assert early["status"] == "unavailable"
    assert later["status"] == "complete"
    assert mysql.reads == 1


@pytest.mark.asyncio
async def test_failed_warm_up_read_is_retried_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(strategy_net_r, "_FILL_WARM_RETRY_SECONDS", 0.01)
    mysql = _SlowMysql(seconds=0, failures=2)
    async with api_module.lifespan(FastAPI()):
        api_module.publish_database(SimpleNamespace(mysql_adapter=mysql))
        assert await _until(lambda: strategy_net_r._fill_rows is not None)
        body = await _ask(5)
    assert body["status"] == "complete"
    assert mysql.reads == 3


@pytest.mark.asyncio
async def test_idle_process_picks_up_new_fills_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(strategy_net_r, "_FILL_WARM_SECONDS", 0.01)
    mysql = _SlowMysql(seconds=0)
    async with api_module.lifespan(FastAPI()):
        api_module.publish_database(SimpleNamespace(mysql_adapter=mysql))
        assert await _until(lambda: strategy_net_r._fill_rows is not None)
        mysql.rows = [
            *mysql.rows,
            _row(5, "buy", "100", NOW - timedelta(minutes=9)),
            _row(6, "sell", "120", NOW - timedelta(minutes=5)),
        ]
        assert await _until(lambda: len(strategy_net_r._fill_rows or []) == 6)
        body = await _ask(1)
    assert body["groups"]["s1"]["n_trades"] == 2


@pytest.mark.asyncio
async def test_warm_up_stops_with_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(strategy_net_r, "_FILL_WARM_SECONDS", 0.01)
    mysql = _SlowMysql(seconds=0)
    async with api_module.lifespan(FastAPI()):
        api_module.publish_database(SimpleNamespace(mysql_adapter=mysql))
        assert await _until(lambda: mysql.reads >= 2)
    reads = mysql.reads
    await asyncio.sleep(0.1)
    assert mysql.reads <= reads + 1  # at most the read that was already in its thread
