"""data-manager#1055: pending position writes, idempotency, leases and fencing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from data_manager.api.routes import pending_writes as routes
from data_manager.db.repositories.pending_write_repository import (
    MAX_ATTEMPTS,
    PendingWriteRepository,
    idempotency_key,
)
from data_manager.persistence_registry import (
    entry_for_collection,
    ttl_policy_for_collection,
)

BASE = "/api/v1/trading/pending-writes"
BODY = {"op": "open", "position_id": "p1", "seq": 1, "payload": {"qty": 1.5}}


@pytest_asyncio.fixture
async def stack(monkeypatch):
    db: Any = AsyncMongoMockClient()["dm"]
    await db["pending_writes"].create_index("idempotency_key", unique=True)
    repo = PendingWriteRepository(None, cast(Any, SimpleNamespace(db=db)))
    monkeypatch.setattr(routes, "_repo", lambda: repo)
    identity = {"verified": True, "service": "tradeengine"}
    app = FastAPI()

    @app.middleware("http")
    async def _identity(request, call_next):
        request.state.gateway_auth_verified = identity["verified"]
        request.state.gateway_service = identity["service"]
        return await call_next(request)

    app.include_router(routes.router)
    return SimpleNamespace(client=TestClient(app), db=db, repo=repo, identity=identity)


def _key(body=BODY):
    return idempotency_key(body["op"], body["position_id"], body["seq"])


async def _expire(stack, key):
    await stack.db["pending_writes"].update_one(
        {"idempotency_key": key},
        {"$set": {"lease_expires_at": datetime.now(UTC) - timedelta(seconds=1)}},
    )


async def _claim(stack, owner="a"):
    resp = stack.client.post(f"{BASE}/claim", json={"owner": owner})
    assert resp.status_code == 200
    return resp.json()["writes"]


@pytest.mark.asyncio
async def test_insert_is_one_row_per_key_and_replay_is_a_noop(stack):
    first = stack.client.post(BASE, json=BODY)
    again = stack.client.post(BASE, json=BODY)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["created"] is False
    assert first.json()["write"]["idempotency_key"] == _key()
    assert await stack.db["pending_writes"].count_documents({}) == 1


@pytest.mark.asyncio
async def test_same_key_different_payload_is_409(stack):
    stack.client.post(BASE, json=BODY)
    other = {**BODY, "payload": {"qty": 2}}
    assert stack.client.post(BASE, json=other).status_code == 409
    assert await stack.db["pending_writes"].count_documents({}) == 1


@pytest.mark.asyncio
async def test_payload_key_order_does_not_change_the_hash(stack):
    stack.client.post(BASE, json={**BODY, "payload": {"a": 1, "b": 2}})
    again = stack.client.post(BASE, json={**BODY, "payload": {"b": 2, "a": 1}})
    assert again.status_code == 200


@pytest.mark.asyncio
async def test_key_is_canonical_over_op_position_seq():
    assert idempotency_key("a", "b", 1) != idempotency_key("a", "b", 2)
    assert idempotency_key("a,b", "c", 1) != idempotency_key("a", "b,c", 1)


@pytest.mark.asyncio
async def test_claim_leases_once_and_ack_checks_token(stack):
    stack.client.post(BASE, json=BODY)
    (row,) = await _claim(stack)
    assert row["fencing_token"] == 1 and row["status"] == "claimed"
    assert await _claim(stack, "b") == []
    key = _key()
    wrong = stack.client.post(
        f"{BASE}/{key}/ack", json={"owner": "a", "fencing_token": 2}
    )
    assert wrong.status_code == 409
    other_owner = stack.client.post(
        f"{BASE}/{key}/ack", json={"owner": "b", "fencing_token": 1}
    )
    assert other_owner.status_code == 409
    ok = stack.client.post(f"{BASE}/{key}/ack", json={"owner": "a", "fencing_token": 1})
    assert ok.status_code == 200 and ok.json()["write"]["status"] == "acked"
    assert (
        stack.client.post(
            f"{BASE}/{key}/ack", json={"owner": "a", "fencing_token": 1}
        ).status_code
        == 409
    )


@pytest.mark.asyncio
async def test_expired_lease_is_reclaimed_and_stale_holder_is_refused(stack):
    stack.client.post(BASE, json=BODY)
    key = _key()
    (old,) = await _claim(stack, "a")
    await _expire(stack, key)
    (new,) = await _claim(stack, "b")
    assert new["fencing_token"] == old["fencing_token"] + 1
    stale = stack.client.post(
        f"{BASE}/{key}/ack", json={"owner": "a", "fencing_token": old["fencing_token"]}
    )
    assert stale.status_code == 409
    stale_fail = stack.client.post(
        f"{BASE}/{key}/fail",
        json={"owner": "a", "fencing_token": old["fencing_token"], "reason": "x"},
    )
    assert stale_fail.status_code == 409
    fresh = stack.client.post(
        f"{BASE}/{key}/ack", json={"owner": "b", "fencing_token": new["fencing_token"]}
    )
    assert fresh.status_code == 200


@pytest.mark.asyncio
async def test_fail_retry_returns_to_pending_and_permanent_parks(stack):
    stack.client.post(BASE, json=BODY)
    key = _key()
    await _claim(stack)
    retry = stack.client.post(
        f"{BASE}/{key}/fail",
        json={"owner": "a", "fencing_token": 1, "reason": "boom"},
    )
    assert retry.json()["write"]["status"] == "pending"
    assert "_ttl_done_at" not in await _raw(stack, key)
    (row,) = await _claim(stack)
    perm = stack.client.post(
        f"{BASE}/{key}/fail",
        json={
            "owner": "a",
            "fencing_token": row["fencing_token"],
            "reason": "bad",
            "retry": False,
        },
    )
    assert perm.json()["write"]["status"] == "failed"
    assert "_ttl_done_at" in await _raw(stack, key)
    assert await _claim(stack) == []


@pytest.mark.asyncio
async def test_attempt_cap_parks_row_as_failed(stack):
    stack.client.post(BASE, json=BODY)
    key = _key()
    await stack.db["pending_writes"].update_one(
        {"idempotency_key": key}, {"$set": {"attempts": MAX_ATTEMPTS - 1}}
    )
    (row,) = await _claim(stack)
    done = stack.client.post(
        f"{BASE}/{key}/fail",
        json={"owner": "a", "fencing_token": row["fencing_token"], "reason": "x"},
    )
    assert done.json()["write"]["status"] == "failed"


@pytest.mark.asyncio
async def test_worker_crash_at_the_cap_parks_row_on_next_claim(stack, caplog):
    stack.client.post(BASE, json=BODY)
    key = _key()
    await stack.db["pending_writes"].update_one(
        {"idempotency_key": key}, {"$set": {"attempts": MAX_ATTEMPTS - 1}}
    )
    (row,) = await _claim(stack)
    assert row["attempts"] == MAX_ATTEMPTS
    assert await _claim(stack, "b") == []  # lease still live: untouched
    assert (await _raw(stack, key))["status"] == "claimed"
    await _expire(stack, key)  # the worker crashed: no ack, no fail
    with caplog.at_level("ERROR"):
        assert await _claim(stack, "b") == []
    parked = await _raw(stack, key)
    assert parked["status"] == "failed"
    assert "_ttl_done_at" in parked
    assert parked["fencing_token"] == row["fencing_token"] + 1
    assert "pending_write_failed" in caplog.text
    stale = stack.client.post(
        f"{BASE}/{key}/ack", json={"owner": "a", "fencing_token": row["fencing_token"]}
    )
    assert stale.status_code == 409


@pytest.mark.asyncio
async def test_ack_of_unknown_key_is_404(stack):
    resp = stack.client.post(
        f"{BASE}/{'0' * 64}/ack", json={"owner": "a", "fencing_token": 1}
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verified", "service"),
    [(False, "tradeengine"), (True, "petrosa-cio"), (True, "none")],
)
async def test_unverified_or_wrong_service_is_403_on_every_route(
    stack, verified, service
):
    stack.identity.update(verified=verified, service=service)
    key = "0" * 64
    ack = {"owner": "a", "fencing_token": 1}
    calls = [
        stack.client.post(BASE, json=BODY),
        stack.client.post(f"{BASE}/claim", json={"owner": "a"}),
        stack.client.post(f"{BASE}/{key}/ack", json=ack),
        stack.client.post(f"{BASE}/{key}/fail", json={**ack, "reason": "x"}),
    ]
    assert [c.status_code for c in calls] == [403] * 4
    assert await stack.db["pending_writes"].count_documents({}) == 0


@pytest.mark.asyncio
async def test_bad_input_is_422(stack):
    bad = [
        {**BODY, "seq": -1},
        {**BODY, "op": "a b"},
        {**BODY, "payload": {"$set": 1}},
    ]
    assert [stack.client.post(BASE, json=b).status_code for b in bad] == [422] * 3


async def _raw(stack, key):
    return await stack.db["pending_writes"].find_one({"idempotency_key": key})


def test_registry_and_ttl_cover_only_terminal_rows():
    entry = entry_for_collection("pending_writes")
    assert entry is not None
    assert entry.classification == "operational"
    policy = ttl_policy_for_collection("pending_writes")
    assert policy is not None
    assert policy.field == "_ttl_done_at"
    assert policy.partial_filter_expression == {"_ttl_done_at": {"$exists": True}}


def _body(position_id, seq, op="update_position"):
    return {"op": op, "position_id": position_id, "seq": seq, "payload": {"n": seq}}


@pytest.mark.asyncio
async def test_claim_gives_one_row_per_position_and_later_rows_wait(stack):
    for seq in (1, 2, 3):
        assert stack.client.post(BASE, json=_body("p1", seq)).status_code == 201
    stack.client.post(BASE, json=_body("p2", 1))
    first = stack.client.post(f"{BASE}/claim", json={"owner": "a", "limit": 10}).json()[
        "writes"
    ]
    assert sorted((w["position_id"], w["seq"]) for w in first) == [("p1", 1), ("p2", 1)]
    again = stack.client.post(f"{BASE}/claim", json={"owner": "b", "limit": 10}).json()[
        "writes"
    ]
    assert again == []  # p1 seq 1 is leased, so seq 2 and 3 wait


@pytest.mark.asyncio
async def test_later_row_waits_while_the_head_retries_then_follows_it(stack):
    for seq in (1, 2):
        stack.client.post(BASE, json=_body("p1", seq))
    head = (await _claim(stack))[0]
    body = {"owner": "a", "fencing_token": head["fencing_token"]}
    key = head["idempotency_key"]
    retry = stack.client.post(
        f"{BASE}/{key}/fail", json={**body, "reason": "5xx", "retry": True}
    )
    assert retry.status_code == 200
    again = await _claim(stack)
    assert [(w["seq"], w["fencing_token"]) for w in again] == [
        (1, 2)
    ]  # seq 2 still waits
    stack.client.post(f"{BASE}/{key}/ack", json={"owner": "a", "fencing_token": 2})
    assert [w["seq"] for w in await _claim(stack)] == [2]


@pytest.mark.asyncio
async def test_a_failed_head_does_not_block_the_rows_after_it(stack):
    for seq in (1, 2):
        stack.client.post(BASE, json=_body("p1", seq))
    head = (await _claim(stack))[0]
    stack.client.post(
        f"{BASE}/{head['idempotency_key']}/fail",
        json={
            "owner": "a",
            "fencing_token": head["fencing_token"],
            "reason": "gone",
            "retry": False,
        },
    )
    assert [w["seq"] for w in await _claim(stack)] == [2]


@pytest.mark.asyncio
async def test_expired_head_lease_is_reclaimed_before_its_followers(stack):
    for seq in (1, 2):
        stack.client.post(BASE, json=_body("p1", seq))
    head = (await _claim(stack))[0]
    await _expire(stack, head["idempotency_key"])
    assert [w["seq"] for w in await _claim(stack, "b")] == [1]


@pytest.mark.asyncio
async def test_open_counts_per_position_follow_the_row_lifecycle(stack):
    for pid, seq in (("p1", 1), ("p1", 2), ("p2", 1)):
        stack.client.post(BASE, json=_body(pid, seq))
    assert stack.client.get(f"{BASE}/open").json() == {
        "positions": {"p1": 2, "p2": 1},
        "truncated": False,
    }
    claim = {"owner": "a", "limit": 10}
    rows = stack.client.post(f"{BASE}/claim", json=claim).json()[
        "writes"
    ]  # leased rows are still open
    assert stack.client.get(f"{BASE}/open").json()["positions"] == {"p1": 2, "p2": 1}
    p2 = next(w for w in rows if w["position_id"] == "p2")
    ack = {"owner": "a", "fencing_token": p2["fencing_token"]}
    stack.client.post(f"{BASE}/{p2['idempotency_key']}/ack", json=ack)
    assert stack.client.get(f"{BASE}/open").json()["positions"] == {"p1": 2}


@pytest.mark.asyncio
async def test_open_counts_drop_rows_parked_at_the_attempt_cap(stack):
    stack.client.post(BASE, json=_body("p1", 1))
    key = _key(_body("p1", 1))
    await stack.db["pending_writes"].update_one(
        {"idempotency_key": key},
        {
            "$set": {
                "status": "claimed",
                "attempts": MAX_ATTEMPTS,
                "lease_expires_at": datetime.now(UTC) - timedelta(seconds=1),
            }
        },
    )
    assert stack.client.get(f"{BASE}/open").json()["positions"] == {}


@pytest.mark.asyncio
async def test_open_counts_report_truncation(stack, monkeypatch):
    monkeypatch.setattr(routes, "MAX_OPEN_POSITIONS", 1)
    for pid in ("p1", "p2"):
        stack.client.post(BASE, json=_body(pid, 1))
    body = stack.client.get(f"{BASE}/open").json()
    assert body["truncated"] is True
    assert len(body["positions"]) == 1


@pytest.mark.asyncio
async def test_open_counts_get_writes_nothing(stack):
    for seq in (1, 2):
        stack.client.post(BASE, json=_body("p1", seq))
    head = _key(_body("p1", 1))
    await stack.db["pending_writes"].update_one(
        {"idempotency_key": head},
        {
            "$set": {
                "status": "claimed",
                "attempts": MAX_ATTEMPTS,
                "lease_expires_at": datetime.now(UTC) - timedelta(seconds=1),
            }
        },
    )
    before = [doc async for doc in stack.db["pending_writes"].find({}).sort("seq", 1)]
    body = stack.client.get(f"{BASE}/open").json()
    after = [doc async for doc in stack.db["pending_writes"].find({}).sort("seq", 1)]
    assert (
        after == before
    )  # no row changed: the exhausted head is still claimed, not parked
    assert after[0]["status"] == "claimed"
    assert body["positions"] == {"p1": 1}  # but it is not counted as open


@pytest.mark.asyncio
async def test_open_counts_keep_a_capped_row_whose_lease_is_still_live(stack):
    stack.client.post(BASE, json=_body("p1", 1))
    await stack.db["pending_writes"].update_one(
        {"idempotency_key": _key(_body("p1", 1))},
        {
            "$set": {
                "status": "claimed",
                "attempts": MAX_ATTEMPTS,
                "lease_expires_at": datetime.now(UTC) + timedelta(seconds=30),
            }
        },
    )
    assert stack.client.get(f"{BASE}/open").json()["positions"] == {"p1": 1}
