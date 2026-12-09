"""petrosa-data-manager#1029: daily_loss_base is stored with the daily P&L record."""

from datetime import date
from types import SimpleNamespace

import pytest
from mongomock_motor import AsyncMongoMockClient

from data_manager.api.routes import trading_state as module
from data_manager.db.repositories.trading_state_repository import TradingStateRepository

DAY = date(2026, 1, 1)


@pytest.fixture
def repo(monkeypatch):
    monkeypatch.setenv("PETROSA_TRADING_MYSQL_COPY_ENABLED", "true")
    mongo = SimpleNamespace(
        db=AsyncMongoMockClient().d1029, _prepare_for_bson=lambda value: value
    )
    real = TradingStateRepository(None, mongo)
    monkeypatch.setattr(module, "_repo", lambda: real)
    monkeypatch.setattr(module, "_schedule_mysql_copy", lambda *args: None)
    return real


@pytest.mark.asyncio
async def test_put_stores_and_get_returns_daily_loss_base(repo):
    await module.put_daily_pnl(
        DAY, module.DailyPnlRequest(daily_pnl=-1.5, daily_loss_base=1000.0)
    )
    got = await module.get_daily_pnl(DAY)
    assert got["daily_loss_base"] == 1000.0
    assert got["daily_pnl"] == -1.5


@pytest.mark.asyncio
async def test_put_without_base_keeps_stored_base(repo):
    await module.put_daily_pnl(
        DAY, module.DailyPnlRequest(daily_pnl=-1.5, daily_loss_base=1000.0)
    )
    await module.put_daily_pnl(DAY, module.DailyPnlRequest(daily_pnl=-2.0))
    await module.put_daily_pnl(
        DAY, module.DailyPnlRequest(daily_pnl=-3.0, daily_loss_base=None)
    )
    got = await module.get_daily_pnl(DAY)
    assert got["daily_pnl"] == -3.0
    assert got["daily_loss_base"] == 1000.0


@pytest.mark.asyncio
async def test_put_without_base_on_new_day_has_no_base(repo):
    await module.put_daily_pnl(DAY, module.DailyPnlRequest(daily_pnl=1.0))
    assert "daily_loss_base" not in await module.get_daily_pnl(DAY)
