"""tradeengine#915: pending-entries API, compare-and-set and expiry policy."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException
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
        routes.PendingEntryCreate(status="done", data={"symbol": "ETHUSDT"}),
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
            fields={"entry_order_id": "77"},
        ),
    )
    assert patched["entry"]["status"] == "pending"
    assert patched["entry"]["version"] == 2
    assert patched["entry"]["data"]["entry_order_id"] == "77"
    with pytest.raises(HTTPException) as conflict:
        await routes.patch_pending_entry(
            "cid-1",
            routes.PendingEntryPatch(expected_status="submitting", status="pending"),
        )
    assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        await routes.patch_pending_entry(
            "nope",
            routes.PendingEntryPatch(expected_status="pending", status="placing"),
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
    await routes.create_pending_entry("b", routes.PendingEntryCreate(status="done"))
    await routes.create_pending_entry("c", routes.PendingEntryCreate(status="placing"))
    listed = await routes.list_pending_entries(status="open", limit=10)
    assert sorted(e["client_order_id"] for e in listed["entries"]) == ["a", "c"]
    done = await routes.list_pending_entries(status="done", limit=10)
    assert [e["client_order_id"] for e in done["entries"]] == ["b"]
    assert "_ttl_done_at" not in done["entries"][0]


@pytest.mark.asyncio
async def test_bad_field_names_are_rejected(repo):
    with pytest.raises(HTTPException) as bad:
        await routes.patch_pending_entry(
            "cid-1",
            routes.PendingEntryPatch(
                expected_status="pending", status="done", fields={"a.b": 1}
            ),
        )
    assert bad.value.status_code == 422


@pytest.mark.asyncio
async def test_database_down_is_503(monkeypatch):
    monkeypatch.setattr(routes.api_module, "db_manager", None)
    with pytest.raises(HTTPException) as down:
        await routes.list_pending_entries(status="open", limit=10)
    assert down.value.status_code == 503


def test_ttl_covers_only_terminal_rows():
    policy = ttl_policy_for_collection("pending_entries")
    assert policy is not None
    assert policy.seconds == 7 * 86400
    assert policy.partial_filter_expression == {"_ttl_done_at": {"$exists": True}}
    assert entry_for_collection("pending_entries") is not None
