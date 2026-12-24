"""petrosa-data-manager#1124: one missing entry fill can be added once, by a verified caller only."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from data_manager.api import (
    app as api_module,
    gateway_auth,
)
from data_manager.consumer.execution_events_consumer import (
    ExecutionEventsConsumer,
    ExecutionEventsRecopy,
)
from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.models.execution_event import ExecutionEvent
from data_manager.services.fill_dedupe import drop_order_level_fills

URL = "/api/v1/admin/execution-events/backfill-fill"
TE = {"X-Petrosa-Service": "tradeengine", "Authorization": "Bearer te-secret"}
WHEN = datetime.now(UTC).replace(microsecond=0) - timedelta(days=2)
BODY: dict[str, Any] = {
    "order_id": "16906815077",
    "symbol": "BTCUSDT",
    "side": "BUY",
    "fill_qty": 0.02,
    "price": 100.5,
    "fee": 0.001,
    "fee_asset": "USDT",
    "timestamp": WHEN.isoformat(),
    "decision_id": "dec-1",
    "strategy_id": "ema_alignment_bullish",
    "trade_ids": ["12", "11"],
    "position_side": "LONG",
}
EVENT_ID = "BTCUSDT:16906815077:filled"


class FakeMySQL:
    """Rows by event_key, with the two adapter calls the route and the copy job make."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.error: Exception | None = None

    def find_paginated(self, collection, *, filter_dict, limit, include_total):
        assert collection == "execution_events"
        if self.error:
            raise self.error
        keys = filter_dict["event_key"]
        return [self.rows[k] for k in keys if k in self.rows][:limit], 0

    def write(self, rows, collection, *, insert_only, natural_key, **_):
        assert insert_only and natural_key == "event_key"
        for row in rows:
            self.rows.setdefault(row.event_key, row.model_dump())
        return SimpleNamespace(failed=0)


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("DM_AUTH_MODE", "enforce")
    tokens = {"tradeengine": "te-secret", "operator": "op-secret", "cio": "cio-secret"}
    monkeypatch.setenv("DM_SERVICE_TOKENS", json.dumps(tokens))
    gateway_auth._settings.cache_clear()
    mongo: Any = SimpleNamespace(
        db=AsyncMongoMockClient().backfill,
        _prepare_for_bson=MongoDBAdapter._prepare_for_bson,
    )
    manager: Any = SimpleNamespace(mongodb_adapter=mongo, mysql_adapter=FakeMySQL())
    monkeypatch.setattr(api_module, "db_manager", manager)
    yield manager
    gateway_auth._settings.cache_clear()


@pytest.fixture
def client(store):
    return TestClient(api_module.create_app())


def _post(client, query="?dry_run=false", headers=TE, **change):
    return client.post(f"{URL}{query}", json={**BODY, **change}, headers=headers)


async def _rows(store) -> list[dict[str, Any]]:
    rows = await store.mongodb_adapter.db.execution_events.find({}).to_list(length=50)
    return list(rows)


@pytest.mark.asyncio
async def test_dry_run_is_the_default_and_writes_nothing(store, client):
    response = _post(client, query="")
    assert response.status_code == 200
    assert response.json()["verdict"] == "would_apply"
    assert response.json()["dry_run"] is True
    assert response.json()["event_id"] == EVENT_ID
    assert await _rows(store) == []


@pytest.mark.asyncio
async def test_fill_is_stored_once_with_the_consumer_shape(store, client):
    first = _post(client)
    again = _post(client, trade_ids=["11", "12"])
    assert (first.json()["verdict"], again.json()["verdict"]) == ("applied", "noop")
    (row,) = await _rows(store)
    assert row["_id"] == EVENT_ID
    assert row["event_type"] == "filled"
    assert row["decision_id"] == "dec-1"
    assert row["strategy_id"] == "ema_alignment_bullish"
    assert row["fill_qty"] == row["fill_quantity"] == row["qty"] == 0.02
    assert row["price"] == row["fill_price"] == 100.5
    assert row["fee"] == 0.001
    assert row["payload"]["idempotency_key"] == "entry_fill:16906815077"
    assert row["payload"]["position_side"] == "LONG"
    assert row["payload"]["backfill_caller"] == "tradeengine"
    assert "mysql_copied_at" not in row


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "?dry_run=false"])
async def test_same_order_with_other_values_is_refused(store, client, query):
    assert _post(client).status_code == 200
    assert _post(client, query=query, price=101.0).status_code == 409
    (row,) = await _rows(store)
    assert row["price"] == 100.5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [
        {"_id": EVENT_ID, "symbol": "BTCUSDT"},
        {
            "_id": "BTCUSDT:16906815077:11:filled",
            "symbol": "BTCUSDT",
            "reason": "user_data_stream_fill",
            "payload": {"trade_id": "11"},
        },
        {"_id": "BTCUSDT:16906815077:partial_fill", "event_type": "partial_fill"},
        {"_id": "16906815077:filled"},
    ],
    ids=["order-level", "per-trade", "partial", "legacy-no-symbol"],
)
async def test_refused_when_a_fill_is_already_stored(store, client, stored):
    await store.mongodb_adapter.db.execution_events.insert_one(
        {"order_id": BODY["order_id"], "event_type": "filled", **stored}
    )
    for query in ("", "?dry_run=false"):
        assert _post(client, query=query).status_code == 409
    assert len(await _rows(store)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", [EVENT_ID, "BTCUSDT:16906815077:12:filled", "16906815077:filled"]
)
async def test_refused_when_only_mysql_still_has_the_fill(store, client, key):
    store.mysql_adapter.rows[key] = {"symbol": "BTCUSDT", "payload": "{}"}
    assert _post(client).status_code == 409
    assert await _rows(store) == []


@pytest.mark.asyncio
async def test_other_events_and_other_symbols_do_not_block(store, client):
    await store.mongodb_adapter.db.execution_events.insert_many(
        [
            {"_id": "a", "order_id": BODY["order_id"], "event_type": "placed"},
            {
                "_id": "b",
                "order_id": BODY["order_id"],
                "event_type": "filled",
                "symbol": "ETHUSDT",
            },
        ]
    )
    store.mysql_adapter.rows["16906815077:filled"] = {"symbol": "ETHUSDT"}
    assert _post(client).json()["verdict"] == "applied"


@pytest.mark.asyncio
async def test_copy_job_uses_the_mongo_id_and_a_rerun_after_expiry_is_a_noop(
    store, client
):
    assert _post(client).json()["verdict"] == "applied"
    copied = await ExecutionEventsRecopy(store).run_once(
        now=datetime.now(UTC) + timedelta(hours=1)
    )
    assert copied == 1
    assert list(store.mysql_adapter.rows) == [EVENT_ID]
    (row,) = await _rows(store)
    assert row["mysql_copied_at"]
    await store.mongodb_adapter.db.execution_events.delete_many({})  # the TTL
    assert _post(client).json()["verdict"] == "noop"
    assert _post(client, fee=9.0).status_code == 409
    assert await _rows(store) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("other_price,code", [(100.5, 200), (99.0, 409)])
async def test_a_call_that_loses_the_race_never_adds_a_row(
    store, client, monkeypatch, other_price, code
):
    from data_manager.api.routes import execution_event_backfill as module

    real = module._stored_fills
    calls: list[int] = []

    async def first_check_sees_nothing(mongodb, mysql, body):
        calls.append(1)
        if len(calls) == 1:
            winner = body.model_copy(update={"price": other_price}).event("tradeengine")
            await mongodb.db.execution_events.insert_one(
                {**winner.model_dump(exclude_none=True), "_id": EVENT_ID}
            )
            return []
        return await real(mongodb, mysql, body)

    monkeypatch.setattr(module, "_stored_fills", first_check_sees_nothing)
    response = _post(client)
    assert response.status_code == code
    if code == 200:
        assert response.json()["verdict"] == "noop"
    assert len(await _rows(store)) == 1


@pytest.mark.asyncio
async def test_a_late_live_fill_of_the_order_is_still_booked_once(store, client):
    assert _post(client).status_code == 200
    consumer = ExecutionEventsConsumer(nats_client=SimpleNamespace(), db_manager=store)  # type: ignore[arg-type]
    for trade_id, qty in (("11", 0.015), ("12", 0.005)):
        event = ExecutionEvent.from_nats_message(
            {
                **{k: BODY[k] for k in ("order_id", "symbol", "side", "price")},
                "decision_id": "dec-1",
                "strategy_id": BODY["strategy_id"],
                "event_type": "filled",
                "timestamp": BODY["timestamp"],
                "reason": "user_data_stream_fill",
                "trade_id": trade_id,
                "fill_qty": qty,
            }
        )
        assert event is not None
        assert await consumer._persist(event)
    await asyncio.gather(*consumer._mysql_persist_tasks)
    booked = drop_order_level_fills(await _rows(store))
    assert sum(row["fill_qty"] for row in booked) == pytest.approx(0.02)


@pytest.mark.asyncio
async def test_mysql_failure_fails_closed(store, client):
    store.mysql_adapter.error = RuntimeError("mysql down")
    assert _post(client).status_code == 503
    assert await _rows(store) == []


@pytest.mark.asyncio
async def test_without_mysql_only_a_fill_inside_the_mongo_retention_is_accepted(
    store, client
):
    store.mysql_adapter = None
    assert _post(client, timestamp="2020-01-02T00:00:00Z").status_code == 503
    assert _post(client).json()["verdict"] == "applied"


def test_without_mongo_is_503(store, client):
    store.mongodb_adapter = None
    assert _post(client).status_code == 503


@pytest.mark.parametrize(
    "mode,service,token,code",
    [
        ("enforce", "tradeengine", "te-secret", 200),
        ("enforce", "operator", "op-secret", 200),
        ("enforce", "cio", "cio-secret", 403),
        ("enforce", "tradeengine", "wrong", 401),
        ("audit", "tradeengine", "te-secret", 200),
        ("audit", "tradeengine", "wrong", 403),
        ("audit", "operator", "", 403),
    ],
)
def test_only_verified_tradeengine_or_operator(
    client, monkeypatch, mode, service, token, code
):
    monkeypatch.setenv("DM_AUTH_MODE", mode)
    gateway_auth._settings.cache_clear()
    headers = {"X-Petrosa-Service": service, "Authorization": f"Bearer {token}"}
    assert _post(client, query="", headers=headers).status_code == code


@pytest.mark.parametrize(
    "change",
    [
        {"fill_qty": 0},
        {"price": -1},
        {"side": "LONG"},
        {"decision_id": ""},
        {"decision_id": "unknown"},
        {"strategy_id": "Unknown"},
        {"order_id": "1:2"},
        {"trade_ids": []},
        {"trade_ids": ["1", "1"]},
        {"timestamp": "2026-01-02T00:00:00"},
        {"timestamp": "2999-01-01T00:00:00Z"},
        {"event_type": "rejected"},
    ],
    ids=str,
)
def test_invalid_body_is_422(client, change):
    assert _post(client, **change).status_code == 422


# Warnings about the order's `placed` event (#1126): they inform, they never refuse.

PLACED: dict[str, Any] = {
    "_id": "16906815077:placed",
    "order_id": "16906815077",
    "event_type": "placed",
    "symbol": "BTCUSDT",
    "side": "buy",
    "qty": 0.02,
    "reason": "order_accepted",
    "decision_id": "dec-1",
    "strategy_id": "ema_alignment_bullish",
}


async def _store_placed(store, where: str, **change: Any) -> None:
    row = {**PLACED, **change}
    if where == "mongo":
        await store.mongodb_adapter.db.execution_events.insert_one(row)
    else:
        store.mysql_adapter.rows[row.pop("_id")] = row


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["mongo", "mysql"])
@pytest.mark.parametrize("query", ["", "?dry_run=false"])
@pytest.mark.parametrize(
    "change,warnings",
    [
        ({}, []),
        ({"symbol": None}, []),
        ({"strategy_id": "rsi_reversal"}, ["strategy_mismatch"]),
        ({"strategy_id": "unknown"}, ["strategy_mismatch"]),
        ({"symbol": "ETHUSDT"}, ["no_placed_event"]),
    ],
    ids=["same", "no-symbol", "other-strategy", "unknown-strategy", "other-symbol"],
)
async def test_reply_warns_about_the_placed_event(
    store, client, where, query, change, warnings
):
    await _store_placed(store, where, **change)
    response = _post(client, query=query)
    assert response.status_code == 200
    assert response.json()["verdict"] == ("applied" if query else "would_apply")
    assert response.json()["warnings"] == warnings


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "?dry_run=false"])
async def test_no_placed_event_is_a_warning_not_a_refusal(store, client, query):
    response = _post(client, query=query)
    assert response.status_code == 200
    assert response.json()["warnings"] == ["no_placed_event"]
    assert len(await _rows(store)) == (1 if query else 0)


def test_no_placed_event_without_mysql(store, client):
    store.mysql_adapter = None
    assert _post(client).json()["warnings"] == ["no_placed_event"]


@pytest.mark.asyncio
async def test_a_repeated_backfill_warns_the_same(store, client):
    await _store_placed(store, "mongo", strategy_id="rsi_reversal")
    replies = [_post(client).json() for _ in range(2)]
    assert [r["verdict"] for r in replies] == ["applied", "noop"]
    assert [r["warnings"] for r in replies] == [["strategy_mismatch"]] * 2


@pytest.mark.asyncio
async def test_warnings_are_not_stored_on_the_event(store, client):
    response = _post(client)
    assert "warnings" not in response.json()["event"]
    (row,) = await _rows(store)
    assert "warnings" not in row
    assert "warnings" not in row["payload"]


def test_mysql_failure_in_the_warning_lookup_does_not_refuse_a_noop(store, client):
    """The first fill check stops at Mongo on a repeat, so MySQL is asked for the warning only."""
    assert _post(client).json()["verdict"] == "applied"
    store.mysql_adapter.error = RuntimeError("mysql down")
    response = _post(client)
    assert response.status_code == 200
    assert response.json()["verdict"] == "noop"
    assert response.json()["warnings"] == ["placed_event_not_checked"]


@pytest.mark.asyncio
async def test_a_stored_fill_is_still_refused_before_any_warning(store, client):
    await _store_placed(store, "mongo", strategy_id="rsi_reversal")
    assert _post(client).status_code == 200
    assert _post(client, price=101.0).status_code == 409
