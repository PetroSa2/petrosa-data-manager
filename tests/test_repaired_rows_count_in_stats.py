"""A repaired position row counts in the strategy stats on the next refresh (petrosa-data-manager#1138).

Row shapes follow LTCUSDT 93561b50 (petrosa-tradeengine#961): a closed ``positions`` row with
``strategy_id="unknown"``, repaired through the trading-state repository that serves ``PUT /positions/{id}``.
Every test runs the real refresh twice, 15 minutes apart, with the repair in between.
"""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mongomock_motor import AsyncMongoMockClient

from data_manager.db.repositories.trading_state_repository import TradingStateRepository
from data_manager.maintenance.strategy_stats_refresh import StrategyStatsRefresh
from data_manager.services import exchange_ground_truth_inputs as module
from tests.test_exchange_ground_truth_inputs_844 import NOW, _event, _MySQL

pytestmark = pytest.mark.asyncio

ORDER = "1627332147"
OPENED = NOW - timedelta(days=2)
STRATEGY = "range_break_pop"
PLACED = [_event(ORDER, STRATEGY, "placed", symbol="LTCUSDT")]
# Another order of the symbol, so its history is read while ORDER has no journal entry.
OTHER_ORDER = [_event("5", STRATEGY, "placed", symbol="LTCUSDT")]


def _fill(fill_id: int, order: int, side: str, realized: str) -> dict[str, Any]:
    return {
        "id": fill_id,
        "orderId": order,
        "symbol": "LTCUSDT",
        "positionSide": "LONG",
        "side": side,
        "price": "80",
        "qty": "1",
        "realizedPnl": realized,
        "commission": "0.03",
        "commissionAsset": "USDT",
        "time": int(OPENED.timestamp() * 1000) + fill_id * 60_000,
    }


class _World:
    """One closed LTCUSDT win on the exchange, with its rows in an in-memory Mongo."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, journal: list[dict]) -> None:
        self.monkeypatch = monkeypatch
        self.db: Any = AsyncMongoMockClient(tz_aware=True).stats
        mongo: Any = SimpleNamespace(db=self.db, _prepare_for_bson=lambda value: value)
        self.repo = TradingStateRepository(None, mongo)
        self.manager = SimpleNamespace(
            mongodb_adapter=mongo, mysql_adapter=_MySQL(journal)
        )
        self.client = AsyncMock()
        self.client.fills.return_value = [
            _fill(1, int(ORDER), "BUY", "0"),
            _fill(2, 999, "SELL", "2"),
        ]
        self.client.orders.return_value = []
        monkeypatch.setattr(module, "POSITION_CACHE", module.PositionRowCache())

    async def add(self, collection: str, **fields: Any) -> None:
        await self.db[collection].insert_one(
            {
                "symbol": "LTCUSDT",
                "status": "closed",
                "entry_order_id": ORDER,
                "entry_time": OPENED,
                "exit_time": OPENED,
                "timestamp": OPENED,
                "_updated_at": OPENED,
                **fields,
            }
        )

    async def refresh(self, minutes: int = 0) -> dict[str, Any]:
        now = NOW + timedelta(minutes=minutes)
        self.monkeypatch.setattr(module, "_now", lambda: now)
        reports = []

        async def compute(manager: Any, days: float) -> dict[str, Any]:
            report = await module.compute_ground_truth(
                manager, days, client=self.client, now=now
            )
            reports.append(report)
            return report

        store: Any = SimpleNamespace(save=AsyncMock())
        snapshot = await StrategyStatsRefresh(
            self.manager, compute=compute, store=store
        ).run_once()
        self.metadata = reports[0]["metadata"]
        return {
            name: (entry["performance"]["wins"], entry["performance"]["losses"])
            for name, entry in snapshot["strategies"].items()
        }


async def test_a_repaired_positions_row_counts_on_the_next_refresh(monkeypatch):
    world = _World(monkeypatch, OTHER_ORDER)
    await world.add("positions", position_id="93561b50", strategy_id="unknown")
    assert await world.refresh() == {}

    await world.repo.update_position("93561b50", {"strategy_id": STRATEGY})

    assert await world.refresh(15) == {STRATEGY: (1, 0)}
    assert world.metadata["orders_mapped_by_positions"] == 1


async def test_a_second_repair_moves_the_close_to_the_new_strategy(monkeypatch):
    world = _World(monkeypatch, OTHER_ORDER)
    await world.add("positions", position_id="93561b50", strategy_id="doji_reversal")
    assert await world.refresh() == {"doji_reversal": (1, 0)}

    await world.repo.update_position("93561b50", {"strategy_id": STRATEGY})

    assert await world.refresh(15) == {STRATEGY: (1, 0)}


async def test_an_unknown_row_does_not_hide_the_strategy_in_the_journal(monkeypatch):
    world = _World(monkeypatch, PLACED)
    await world.add(
        "strategy_positions", strategy_position_id="s", strategy_id="unknown"
    )
    assert await world.refresh() == {STRATEGY: (1, 0)}
    assert world.metadata["order_strategy_conflicts"] == []


async def test_unknown_is_never_reported_as_a_strategy(monkeypatch):
    world = _World(monkeypatch, OTHER_ORDER)
    await world.add(
        "strategy_positions", strategy_position_id="s", strategy_id="unknown"
    )
    assert await world.refresh() == {}


async def test_an_integer_order_id_is_found(monkeypatch):
    world = _World(monkeypatch, OTHER_ORDER)
    await world.add(
        "positions", position_id="p", strategy_id=STRATEGY, entry_order_id=int(ORDER)
    )
    assert await world.refresh() == {STRATEGY: (1, 0)}


# -- Guards: these also hold without the change ---------------------------------------------------


async def test_repairs_of_an_already_counted_close_change_nothing(monkeypatch):
    """The journal names the strategy and the exchange fill gives the P&L, so the close counted before."""
    world = _World(monkeypatch, PLACED)
    await world.add(
        "positions", position_id="93561b50", strategy_id="unknown", pnl=None
    )
    assert await world.refresh() == {STRATEGY: (1, 0)}
    await world.repo.update_position(
        "93561b50", {"strategy_id": STRATEGY, "pnl": -9.0, "pnl_unknown": False}
    )
    assert await world.refresh(15) == {STRATEGY: (1, 0)}


async def test_the_journal_wins_over_a_positions_row(monkeypatch):
    world = _World(monkeypatch, PLACED)
    await world.add("positions", position_id="p", strategy_id="doji_reversal")
    assert await world.refresh() == {STRATEGY: (1, 0)}


async def test_two_positions_rows_that_disagree_leave_the_order_unmapped(monkeypatch):
    world = _World(monkeypatch, OTHER_ORDER)
    await world.add("positions", position_id="p", strategy_id="doji_reversal")
    await world.add("positions", position_id="q", strategy_id=STRATEGY)
    assert await world.refresh() == {}


async def test_an_order_the_journal_gives_to_two_strategies_stays_unmapped(monkeypatch):
    world = _World(
        monkeypatch,
        PLACED + [_event(ORDER, "doji_reversal", "filled", symbol="LTCUSDT")],
    )
    await world.add("positions", position_id="p", strategy_id=STRATEGY)
    assert await world.refresh() == {}


async def test_a_failed_positions_read_does_not_fail_the_refresh(monkeypatch):
    world = _World(monkeypatch, PLACED)
    failing = AsyncMock(side_effect=TimeoutError("atlas"))
    monkeypatch.setattr(module, "read_position_strategies", failing, raising=False)
    assert await world.refresh() == {STRATEGY: (1, 0)}
