"""dm#1046: CIO gate decision log route, collection registry and TTL index."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import data_manager.api.app as api_module
from data_manager.api import gateway_auth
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


TOKEN = "cio-secret"
CIO = {"X-Petrosa-Service": "cio", "Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DM_AUTH_MODE", "audit")
    monkeypatch.setenv(
        "DM_SERVICE_TOKENS", json.dumps({"cio": TOKEN, "tradeengine": "te-secret"})
    )
    gateway_auth._settings.cache_clear()
    yield TestClient(create_app())
    gateway_auth._settings.cache_clear()


def _post(client, headers=CIO, **change):
    return client.post("/api/v1/decision-log", json={**BODY, **change}, headers=headers)


def test_route_registered_in_full_app():
    # openapi() lists included routers on every FastAPI version; app.routes does not.
    operations = create_app().openapi()["paths"]["/api/v1/decision-log"]
    assert "post" in operations


def test_upsert_is_idempotent_on_decision_id(adapter, client):
    first = _post(client)
    again = _post(client, decision="admit")
    assert first.status_code == 200
    assert first.json() == {"decision_id": "dec-1", "created": True}
    assert again.json() == {"decision_id": "dec-1", "created": False}
    assert len(adapter.docs) == 1
    assert adapter.docs["dec-1"]["decision"] == "admit"
    assert adapter.docs["dec-1"]["decided_at"].tzinfo is not None
    adapter.ensure_indexes.assert_awaited_once_with("cio_gate_decisions")


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Petrosa-Service": "cio"},
        {"X-Petrosa-Service": "cio", "Authorization": "Bearer wrong"},
        {"X-Petrosa-Service": "tradeengine", "Authorization": "Bearer te-secret"},
    ],
)
def test_unverified_or_non_cio_callers_are_refused_in_audit_mode(
    adapter, client, headers
):
    response = _post(client, headers=headers)
    assert response.status_code == 403
    assert adapter.docs == {}


def test_enforce_mode_rejects_missing_credentials(adapter, client, monkeypatch):
    monkeypatch.setenv("DM_AUTH_MODE", "enforce")
    gateway_auth._settings.cache_clear()
    assert _post(client, headers={}).status_code == 401
    assert _post(client).status_code == 200
    assert len(adapter.docs) == 1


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
    assert _post(client, **change).status_code == 422
    assert adapter.docs == {}


def test_missing_required_field_is_rejected(adapter, client):
    body = {k: v for k, v in BODY.items() if k != "context"}
    response = client.post("/api/v1/decision-log", json=body, headers=CIO)
    assert response.status_code == 422
    assert adapter.docs == {}


@pytest.mark.asyncio
async def test_write_failure_answers_503(monkeypatch):
    fake = FakeAdapter()
    monkeypatch.setattr(api_module, "db_manager", SimpleNamespace(mongodb_adapter=fake))
    monkeypatch.setattr(route, "_indexes_ready", True)
    with (
        patch.object(fake, "upsert_one", AsyncMock(side_effect=DatabaseError("down"))),
        pytest.raises(route.HTTPException) as caught,
    ):
        await route.record_decision(route.DecisionLogEntry(**BODY))
    assert caught.value.status_code == 503


def test_registry_and_ttl_are_seven_days():
    entry = entry_for_collection("cio_gate_decisions")
    policy = ttl_policy_for_collection("cio_gate_decisions")
    assert entry is not None and entry.classification == "operational"
    assert policy is not None
    assert (policy.field, policy.seconds) == ("decided_at", 604800)
    # cio_decisions keeps its own 1-day policy.
    legacy = ttl_policy_for_collection("cio_decisions")
    assert legacy is not None and legacy.seconds == 86400


@pytest.mark.asyncio
async def test_ensure_indexes_creates_ascending_ttl_on_decided_at():
    adapter = MongoDBAdapter.__new__(MongoDBAdapter)
    adapter._connected = True
    coll = MagicMock()
    coll.index_information = AsyncMock(return_value={})
    coll.create_index = AsyncMock()
    coll.create_indexes = AsyncMock()
    adapter.db = cast(Any, {"cio_gate_decisions": coll})
    adapter.lease_db = None

    await adapter.ensure_indexes("cio_gate_decisions")

    assert coll.create_indexes.await_args is not None
    created = coll.create_indexes.await_args.args[0]
    docs = [dict(i.document) for i in created]
    ttl = [d for d in docs if "expireAfterSeconds" in d]
    assert len(ttl) == 1
    assert dict(ttl[0]["key"]) == {"decided_at": 1}
    assert ttl[0]["expireAfterSeconds"] == 604800
    assert any(dict(d["key"]) == {"decision_id": 1} and d.get("unique") for d in docs)
