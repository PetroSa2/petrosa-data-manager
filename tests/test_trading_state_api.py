import asyncio
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from data_manager.api.routes import trading_state as module


class FakeRepo:
    def __init__(self):
        self.position = {"position_id": "p1", "status": "open"}

    async def create_position(self, document):
        assert document["position_id"] == "p1"

    async def get_position(self, position_id):
        return self.position if position_id == "p1" else None

    async def update_position(self, position_id, data, *, upsert=False):
        self.position.update(data)
        return 1

    async def patch_open_position(self, position_id, data):
        if position_id != "p1" or self.position["status"] not in {
            "open",
            "partially_closed",
        }:
            return False
        self.position.update(data)
        return True

    async def close_position(self, position_id, data):
        self.position.update(data, status="closed")
        return position_id == "p1"

    async def close_by_side(self, symbol, side, data):
        return "p1"

    async def list_positions(self, filters, limit):
        return [self.position]

    async def get_daily_pnl(self, value):
        return {"date": value, "daily_pnl": 1.0}

    async def put_daily_pnl(self, value, data):
        return data

    async def pending_copy_count(self):
        return 0

    async def pending_copy_summary(self):
        return {"positions": 0, "daily_pnl": 0, "oldest_attempted_at": None}


@pytest.fixture
def fake_repo(monkeypatch):
    repo = FakeRepo()
    monkeypatch.setattr(module, "_repo", lambda: repo)
    monkeypatch.setattr(module, "_schedule_mysql_copy", lambda *args: None)
    return repo


@pytest.mark.asyncio
async def test_create_duplicate_and_required_id(fake_repo):
    result = await module.create_position(module.TradingDocument(position_id="p1"))
    assert result["created"] is True
    with pytest.raises(HTTPException) as error:
        await module.create_position(module.TradingDocument())
    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_put_reopen_is_rejected(fake_repo):
    fake_repo.position["status"] = "closed"
    with pytest.raises(HTTPException) as error:
        await module.replace_position("p1", module.TradingDocument(status="open"))
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_patch_and_get_missing(fake_repo):
    result = await module.patch_position(
        "p1", module.TradingDocument(risk_order_id="o1")
    )
    assert result["risk_order_id"] == "o1"
    with pytest.raises(HTTPException) as error:
        await module.get_position("missing")
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_close_and_close_by_side(fake_repo):
    assert (await module.close_position("p1", module.TradingDocument(exit_price=2)))[
        "closed"
    ]
    result = await module.close_by_side(
        module.TradingDocument(symbol="BTCUSDT", position_side="long", update={})
    )
    assert result == {"closed": True, "position_id": "p1"}


@pytest.mark.asyncio
async def test_list_and_daily_pnl(fake_repo):
    result = await module.list_positions(status="open,partially_closed", limit=2)
    assert result["count"] == 1
    assert (await module.get_daily_pnl(date(2026, 1, 1)))["daily_pnl"] == 1.0
    written = await module.put_daily_pnl(
        date(2026, 1, 1), module.DailyPnlRequest(daily_pnl=2)
    )
    assert written["daily_pnl"] == 2


@pytest.mark.asyncio
async def test_database_failures_are_503(monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError("mongo down")

    monkeypatch.setattr(module, "_repo", lambda: SimpleNamespace(get_position=fail))
    with pytest.raises(HTTPException) as error:
        await module.get_position("p1")
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_mysql_copy_status_exposes_durable_state(fake_repo):
    result = await module.mysql_copy_status()
    assert "pending" in result
    assert result["retry_state"] == "mongo_pending_version; restart_resumable"
    assert result["durable_pending"] == 0
    assert result["durable_pending_by_table"] == {"positions": 0, "daily_pnl": 0}
    assert result["durable_oldest_attempted_at"] is None


@pytest.mark.asyncio
async def test_scheduled_replay_failure_is_retrieved_without_loop_error(monkeypatch):
    class Repo:
        async def pending_copies(self, table, limit):
            raise RuntimeError("temporary Mongo failure")

    loop_errors = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda loop, context: loop_errors.append(context))
    monkeypatch.setattr(module, "_repo", lambda: Repo())
    before = module._copy_state["task_failed"]

    module._schedule_mysql_copy()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert loop_errors == []
    assert module._copy_state["task_failed"] == before + 1
    assert module._copy_state["pending"] == 0
    assert module._copy_state["last_failure_reason"] == "replay_error"


@pytest.mark.asyncio
async def test_escaping_task_failure_is_retrieved_by_completion_callback(monkeypatch):
    async def fail():
        raise RuntimeError("unexpected task failure")

    loop_errors = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda loop, context: loop_errors.append(context))
    monkeypatch.setattr(module, "_run_mysql_copy", fail)
    before = module._copy_state["task_failed"]

    module._schedule_mysql_copy()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert loop_errors == []
    assert module._copy_state["task_failed"] == before + 1
    assert module._copy_state["last_failure_reason"] == "task_exception"


def test_task_failure_metrics_cannot_escape_recovery_accounting(monkeypatch):
    class BrokenMetric:
        def add(self, *args, **kwargs):
            raise RuntimeError("metric unavailable")

    monkeypatch.setattr(module, "TRADING_STATE_RECOVERY_EVENTS", BrokenMetric())
    module._record_task_failure("metric_test")
    assert module._copy_state["last_failure_reason"] == "metric_test"


def test_mysql_copy_is_best_effort(monkeypatch):
    class Adapter:
        def get_column_names(self, table):
            return {"position_id", "status"}

        def persist_trading_state(self, table, data, version):
            assert table == "positions"
            assert data == {"position_id": "p1", "status": "closed"}
            assert version == 1

    monkeypatch.setattr(
        module.api_module, "db_manager", SimpleNamespace(mysql_adapter=Adapter())
    )
    result = module._copy_to_mysql(
        "positions",
        {
            "position_id": "p1",
            "status": "closed",
            "unknown": 1,
            "_mysql_copy_version": 1,
        },
    )
    assert result is True


def test_mysql_copy_missing_adapter_is_observable(monkeypatch):
    monkeypatch.setattr(module.api_module, "db_manager", SimpleNamespace())
    before = module._copy_state["failed"]
    module._copy_to_mysql("positions", {"position_id": "p1"})
    assert module._copy_state["failed"] == before + 1
    assert module._copy_state["last_failure_time"]


def test_mysql_copy_rejects_unknown_status_and_dead_letters(monkeypatch):
    class Adapter:
        def get_column_names(self, table):
            return {"position_id", "status"}

        def persist_trading_state(self, *args):
            raise AssertionError("invalid values must not reach MySQL")

        def write(self, rows, table):
            assert table == "trading_state_mysql_dead_letters"
            assert rows
            return 1

    monkeypatch.setattr(
        module.api_module, "db_manager", SimpleNamespace(mysql_adapter=Adapter())
    )
    before = module._copy_state["dead_lettered"]
    module._copy_to_mysql("positions", {"position_id": "p1", "status": "coerced"})
    assert module._copy_state["dead_lettered"] == before + 1


def test_mysql_copy_retries_and_dead_letters_after_failure(monkeypatch):
    attempts = []

    class Adapter:
        def get_column_names(self, table):
            return {"position_id", "status"}

        def persist_trading_state(self, *args):
            attempts.append(args)
            raise RuntimeError("database unavailable")

        def write(self, rows, table):
            assert table == "trading_state_mysql_dead_letters"
            assert rows
            return 1

    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(
        module.api_module, "db_manager", SimpleNamespace(mysql_adapter=Adapter())
    )
    before = module._copy_state["failed"]
    assert (
        module._copy_to_mysql(
            "positions",
            {"position_id": "p1", "status": "closed", "_mysql_copy_version": 1},
        )
        is False
    )
    assert module._copy_state["failed"] == before + 1
    assert len(attempts) == module._COPY_RETRIES


def test_double_failure_does_not_escape_or_count_success(monkeypatch):
    from data_manager.db.base_adapter import DatabaseError
    from data_manager.utils.circuit_breaker import CircuitBreakerOpenError

    class Adapter:
        def get_column_names(self, table):
            raise CircuitBreakerOpenError("mysql", 60)

        def write(self, rows, table):
            raise DatabaseError("missing dead-letter table")

    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(
        module.api_module, "db_manager", SimpleNamespace(mysql_adapter=Adapter())
    )
    before = module._copy_state["dead_lettered"]
    module._copy_to_mysql("positions", {"position_id": "p1", "status": "closed"})
    assert module._copy_state["dead_lettered"] == before
