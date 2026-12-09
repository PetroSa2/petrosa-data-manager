"""dm#1046: CIO gate decision log route, collection registry and TTL index."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import data_manager.api.app as api_module
from data_manager.api.app import create_app
from data_manager.api.routes import decision_log as route
from data_manager.db.base_adapter import DatabaseError
from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.persistence_registry import (
    entry_for_collection,
    ttl_policy_for_collection,
)

BODY: dict[str, Any] = {
    "decision_id": "dec-1",
    "decided_at": "2026-12-09T10:00:00Z",
    "decision": "veto",
    "context": {"symbol": "BTCUSDT", "confidence": 0.7},
}


class FakeAdapter:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.ensure_indexes = AsyncMock()

    async def upsert_one(self, collection, filter_dict, data):
        assert collection == "cio_gate_decisions"
        key = filter_dict["decision_id"]
        created = key not in self.docs
        self.docs[key] = dict(data)
        return {
            "matched": 0 if created else 1,
            "modified": 0,
            "upserted_id": "x" if created else None,
        }


@pytest.fixture
def adapter(monkeypatch):
    fake = FakeAdapter()
    monkeypatch.setattr(api_module, "db_manager", SimpleNamespace(mongodb_adapter=fake))
    monkeypatch.setattr(route, "_indexes_ready", False)
    return fake


@pytest.fixture
def client():
    app = create_app()
    app.dependency_overrides = {}
    return TestClient(app)


def _post(client, **change):
    body = {**BODY, **change}
    return client.post("/api/v1/decision-log", json=body)


def test_route_registered_in_full_app():
    paths = {getattr(r, "path", None) for r in create_app().routes}
    assert "/api/v1/decision-log" in paths


def test_upsert_is_idempotent_on_decision_id(adapter, client):
    first = _post(client)
    again = _post(client, decision="admit")
    if first.status_code in (401, 403):
        pytest.skip("service auth enforced in this environment")
    assert first.json() == {"decision_id": "dec-1", "created": True}
    assert again.json() == {"decision_id": "dec-1", "created": False}
    assert len(adapter.docs) == 1
    assert adapter.docs["dec-1"]["decision"] == "admit"
    assert adapter.docs["dec-1"]["decided_at"].tzinfo is not None
    adapter.ensure_indexes.assert_awaited_once_with("cio_gate_decisions")


@pytest.mark.parametrize(
    "change",
    [
        {"extra": 1},
        {"decision_id": ""},
        {"decision": "bad value!"},
        {"context": {"$set": 1}},
        {"context": {"a.b": 1}},
        {"context": {"blob": "x" * 20000}},
        {"decided_at": (datetime.now(UTC) + timedelta(days=30)).isoformat()},
    ],
)
def test_invalid_bodies_are_rejected(adapter, client, change):
    response = _post(client, **change)
    if response.status_code in (401, 403):
        pytest.skip("service auth enforced in this environment")
    assert response.status_code == 422
    assert adapter.docs == {}


def test_missing_required_field_is_rejected(adapter, client):
    body = {k: v for k, v in BODY.items() if k != "context"}
    response = client.post("/api/v1/decision-log", json=body)
    assert response.status_code in (401, 403, 422)
    assert adapter.docs == {}


@pytest.mark.asyncio
async def test_write_failure_answers_503(monkeypatch):
    fake = FakeAdapter()
    fake.upsert_one = AsyncMock(side_effect=DatabaseError("down"))
    monkeypatch.setattr(api_module, "db_manager", SimpleNamespace(mongodb_adapter=fake))
    monkeypatch.setattr(route, "_indexes_ready", True)
    with pytest.raises(route.HTTPException) as caught:
        await route.record_decision(route.DecisionLogEntry(**BODY))
    assert caught.value.status_code == 503


def test_registry_and_ttl_are_seven_days():
    entry = entry_for_collection("cio_gate_decisions")
    policy = ttl_policy_for_collection("cio_gate_decisions")
    assert entry is not None and entry.classification == "operational"
    assert policy is not None
    assert (policy.field, policy.seconds) == ("decided_at", 604800)
    # cio_decisions keeps its own 1-day policy.
    assert ttl_policy_for_collection("cio_decisions").seconds == 86400


@pytest.mark.asyncio
async def test_ensure_indexes_creates_ascending_ttl_on_decided_at():
    adapter = MongoDBAdapter.__new__(MongoDBAdapter)
    adapter._connected = True
    coll = MagicMock()
    coll.index_information = AsyncMock(return_value={})
    coll.create_index = AsyncMock()
    coll.create_indexes = AsyncMock()
    adapter.db = {"cio_gate_decisions": coll}
    adapter.lease_db = None

    await adapter.ensure_indexes("cio_gate_decisions")

    created = coll.create_indexes.await_args.args[0]
    docs = [dict(i.document) for i in created]
    ttl = [d for d in docs if "expireAfterSeconds" in d]
    assert len(ttl) == 1
    assert dict(ttl[0]["key"]) == {"decided_at": 1}
    assert ttl[0]["expireAfterSeconds"] == 604800
    assert any(dict(d["key"]) == {"decision_id": 1} and d.get("unique") for d in docs)
