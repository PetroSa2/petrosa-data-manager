"""tradeengine#915: pending-entries API, compare-and-set and expiry policy."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from pymongo.errors import DuplicateKeyError

from data_manager.api.routes import pending_entries as routes
from data_manager.db.repositories.pending_entry_repository import (
    PendingEntryRepository,
)
from data_manager.persistence_registry import (
    entry_for_collection,
    ttl_policy_for_collection,
)


class _Cursor:
    def __init__(self, docs):
        self.docs = list(docs)

    def sort(self, key, _direction):
        self.docs.sort(key=lambda d: d[key])
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
        return self

    def __aiter__(self):
        async def gen():
            for doc in self.docs:
                yield dict(doc)

        return gen()


def _match(doc, query):
    for key, want in query.items():
        have = doc.get(key)
        if isinstance(want, dict) and "$in" in want:
            if have not in want["$in"]:
                return False
        elif isinstance(want, dict) and "$gt" in want:
            if not have > want["$gt"]:
                return False
        elif have != want:
            return False
    return True


class FakeCollection:
    def __init__(self):
        self.docs = {}

    async def insert_one(self, doc):
        if doc["client_order_id"] in self.docs:
            raise DuplicateKeyError("dup")
        self.docs[doc["client_order_id"]] = dict(doc)

    async def find_one(self, query):
        for doc in self.docs.values():
            if _match(doc, query):
                return dict(doc)
        return None

    def find(self, query):
        return _Cursor(d for d in self.docs.values() if _match(d, query))

    async def find_one_and_update(self, query, update, return_document=None):
        for doc in self.docs.values():
            if _match(doc, query):
                for key, value in update["$set"].items():
                    if key.startswith("data."):
                        doc["data"][key[5:]] = value
                    else:
                        doc[key] = value
                doc["version"] += update["$inc"]["version"]
                return dict(doc)
        return None


@pytest.fixture
def repo(monkeypatch):
    collection = FakeCollection()
    repository = PendingEntryRepository(
        None,
        cast(Any, SimpleNamespace(db={"pending_entries": collection})),
    )
    monkeypatch.setattr(routes, "_repo", lambda: repository)
    return repository


@pytest.mark.asyncio
async def test_put_is_idempotent_and_never_overwrites(repo):
    first = await routes.create_pending_entry(
        "cid-1", routes.PendingEntryCreate(data={"symbol": "BTCUSDT", "stop_loss": 9})
    )
    again = await routes.create_pending_entry(
        "cid-1",
        routes.PendingEntryCreate(status="pending", data={"symbol": "ETHUSDT"}),
    )
    assert first["created"] is True
    assert again["created"] is False
    assert again["entry"]["status"] == "submitting"
    assert again["entry"]["data"]["symbol"] == "BTCUSDT"


@pytest.mark.asyncio
async def test_patch_guard_returns_409_and_404(repo):
    await routes.create_pending_entry("cid-1", routes.PendingEntryCreate())
    patched = await routes.patch_pending_entry(
        "cid-1",
        routes.PendingEntryPatch(
            expected_status="submitting",
            status="pending",
            expected_version=1,
            fields={"entry_order_id": "77"},
        ),
    )
    assert patched["entry"]["status"] == "pending"
    assert patched["entry"]["version"] == 2
    assert patched["entry"]["data"]["entry_order_id"] == "77"
    with pytest.raises(HTTPException) as conflict:
        await routes.patch_pending_entry(
            "cid-1",
            routes.PendingEntryPatch(
                expected_status="submitting", status="pending", expected_version=1
            ),
        )
    assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        await routes.patch_pending_entry(
            "nope",
            routes.PendingEntryPatch(
                expected_status="pending", status="placing", expected_version=1
            ),
        )
    assert missing.value.status_code == 404


@pytest.mark.asyncio
async def test_claim_race_has_one_winner_with_version_guard(repo):
    await routes.create_pending_entry(
        "cid-1", routes.PendingEntryCreate(status="pending")
    )
    claim = routes.PendingEntryPatch(
        expected_status="pending",
        status="placing",
        expected_version=1,
        fields={"claimed_by": "a"},
    )
    await routes.patch_pending_entry("cid-1", claim)
    with pytest.raises(HTTPException) as loser:
        await routes.patch_pending_entry("cid-1", claim)
    assert loser.value.status_code == 409
    # Stale recovery: placing -> placing only succeeds against the version that was read.
    stale = routes.PendingEntryPatch(
        expected_status="placing", status="placing", expected_version=1
    )
    with pytest.raises(HTTPException) as stale_loser:
        await routes.patch_pending_entry("cid-1", stale)
    assert stale_loser.value.status_code == 409


@pytest.mark.asyncio
async def test_list_open_excludes_terminal_rows(repo):
    await routes.create_pending_entry("a", routes.PendingEntryCreate(status="pending"))
    await routes.create_pending_entry("b", routes.PendingEntryCreate(status="pending"))
    await routes.patch_pending_entry("b", _patch("pending", "done", 1))
    await routes.create_pending_entry("c", routes.PendingEntryCreate(status="pending"))
    await routes.patch_pending_entry("c", _patch("pending", "placing", 1))
    listed = await routes.list_pending_entries(status="open", limit=10, after=None)
    assert sorted(e["client_order_id"] for e in listed["entries"]) == ["a", "c"]
    done = await routes.list_pending_entries(status="done", limit=10, after=None)
    assert [e["client_order_id"] for e in done["entries"]] == ["b"]
    assert "_ttl_done_at" not in done["entries"][0]


@pytest.mark.asyncio
async def test_bad_field_names_are_rejected(repo):
    with pytest.raises(HTTPException) as bad:
        await routes.patch_pending_entry(
            "cid-1",
            routes.PendingEntryPatch(
                expected_status="pending",
                status="done",
                expected_version=1,
                fields={"a.b": 1},
            ),
        )
    assert bad.value.status_code == 422


@pytest.mark.asyncio
async def test_database_down_is_503(monkeypatch):
    monkeypatch.setattr(routes.api_module, "db_manager", None)
    with pytest.raises(HTTPException) as down:
        await routes.list_pending_entries(status="open", limit=10, after=None)
    assert down.value.status_code == 503


def test_ttl_covers_only_terminal_rows():
    policy = ttl_policy_for_collection("pending_entries")
    assert policy is not None
    assert policy.seconds == 7 * 86400
    assert policy.partial_filter_expression == {"_ttl_done_at": {"$exists": True}}
    assert entry_for_collection("pending_entries") is not None


async def _put(cid, status="pending"):
    return await routes.create_pending_entry(
        cid, routes.PendingEntryCreate(status=status)
    )


def _patch(expected, status, version, **fields):
    return routes.PendingEntryPatch(
        expected_status=expected, status=status, expected_version=version, fields=fields
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["done", "dropped"])
@pytest.mark.parametrize("target", ["pending", "placing", "submitting"])
async def test_terminal_states_never_reopen(repo, terminal, target):
    await _put("cid-1")
    row = await routes.patch_pending_entry("cid-1", _patch("pending", terminal, 1))
    version = row["entry"]["version"]
    with pytest.raises(HTTPException) as err:
        await routes.patch_pending_entry("cid-1", _patch(terminal, target, version))
    assert err.value.status_code == 422
    stored = await routes.get_pending_entry("cid-1")
    assert stored["entry"]["status"] == terminal


@pytest.mark.asyncio
async def test_unlisted_jumps_are_rejected(repo):
    await _put("cid-1", "submitting")
    with pytest.raises(HTTPException) as err:
        await routes.patch_pending_entry("cid-1", _patch("submitting", "placing", 1))
    assert err.value.status_code == 422


def test_version_is_required_on_patch():
    with pytest.raises(ValidationError) as err:
        routes.PendingEntryPatch.model_validate(
            {"expected_status": "placing", "status": "placing"}
        )
    assert "expected_version" in str(err.value)


@pytest.mark.asyncio
async def test_two_recoveries_of_a_stale_lease_have_one_winner(repo):
    await _put("cid-1")
    claimed = await routes.patch_pending_entry("cid-1", _patch("pending", "placing", 1))
    version = claimed["entry"]["version"]
    outcomes = []
    for owner in ("a", "b"):
        try:
            await routes.patch_pending_entry(
                "cid-1", _patch("placing", "placing", version, claimed_by=owner)
            )
            outcomes.append(200)
        except HTTPException as exc:
            outcomes.append(exc.status_code)
    assert sorted(outcomes) == [200, 409]


@pytest.mark.asyncio
async def test_listing_pages_and_flags_truncation(repo):
    for n in range(5):
        await _put(f"cid-{n}")
    first = await routes.list_pending_entries(status="open", limit=2, after=None)
    assert first["truncated"] is True and first["count"] == 2
    second = await routes.list_pending_entries(
        status="open", limit=2, after=first["next_after"]
    )
    last = await routes.list_pending_entries(
        status="open", limit=2, after=second["next_after"]
    )
    assert last["truncated"] is False and last["next_after"] is None
    ids = [e["client_order_id"] for p in (first, second, last) for e in p["entries"]]
    assert ids == [f"cid-{n}" for n in range(5)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {"order": {"$where": "1"}},
        {"order": {"strategy_metadata": {"a.b": 1}}},
        {"order": {"stop_loss": "48000"}},
        {"order": {"take_profit": -1}},
        {"order": {"stop_loss_pct": float("nan")}},
        {"order": {"take_profit": True}},
        {"order": "BTCUSDT"},
        {"order": [1, 2]},
        {"order": None},
    ],
)
async def test_nested_payload_is_validated(repo, data):
    with pytest.raises(HTTPException) as err:
        await routes.create_pending_entry(
            "cid-1", routes.PendingEntryCreate(status="submitting", data=data)
        )
    assert err.value.status_code == 422


@pytest.mark.asyncio
async def test_valid_nested_order_is_accepted(repo):
    out = await routes.create_pending_entry(
        "cid-1",
        routes.PendingEntryCreate(
            data={"order": {"stop_loss": 1.5, "take_profit": None, "meta": {"k": [1]}}}
        ),
    )
    assert out["created"] is True


@pytest.mark.asyncio
async def test_needs_protection_stays_open_and_can_be_reclaimed_or_closed(repo):
    await _put("cid-1")
    await routes.patch_pending_entry("cid-1", _patch("pending", "placing", 1))
    held = await routes.patch_pending_entry(
        "cid-1", _patch("placing", "needs_protection", 2, reason="legs_failed")
    )
    listed = await routes.list_pending_entries(status="open", limit=10, after=None)
    assert [e["client_order_id"] for e in listed["entries"]] == ["cid-1"]
    assert "_ttl_done_at" not in held["entry"]
    again = await routes.patch_pending_entry(
        "cid-1", _patch("needs_protection", "placing", held["entry"]["version"])
    )
    closed = await routes.patch_pending_entry(
        "cid-1", _patch("placing", "done", again["entry"]["version"])
    )
    assert closed["entry"]["status"] == "done"


@pytest.mark.asyncio
async def test_filled_entry_with_unknown_quantity_can_be_parked_from_pending(repo):
    await _put("cid-1")
    held = await routes.patch_pending_entry(
        "cid-1",
        _patch("pending", "needs_protection", 1, reason="fill_quantity_unknown"),
    )
    assert held["entry"]["status"] == "needs_protection"
    assert held["entry"]["data"]["reason"] == "fill_quantity_unknown"
