from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mongomock_motor import AsyncMongoMockClient
from pymongo.errors import DuplicateKeyError

from data_manager.db.repositories.lease_repository import LeaseRepository


def _repo(collection):
    return LeaseRepository(SimpleNamespace(lease_db={"service_leases": collection}))


def _mongo_repo():
    database = AsyncMongoMockClient()["leases_test"]
    return LeaseRepository(SimpleNamespace(lease_db=database)), database


@pytest.mark.asyncio
async def test_release_then_acquire_increments_token_and_releases_lease():
    repo, database = _mongo_repo()

    first = await repo.acquire("leader", "pod-a", 30)
    assert first["acquired"] is True
    assert await repo.release("leader", "pod-a") is True

    released = await database["service_leases"].find_one({"name": "leader"})
    assert released["owner"] is None
    assert released["fencing_token"] == first["fencing_token"]

    second = await repo.acquire("leader", "pod-b", 30)
    assert second["acquired"] is True
    assert second["fencing_token"] > first["fencing_token"]


@pytest.mark.asyncio
async def test_expired_acquire_increments_and_stale_release_is_ignored():
    repo, database = _mongo_repo()

    first = await repo.acquire("leader", "pod-a", 30)
    await database["service_leases"].update_one(
        {"name": "leader"},
        {"$set": {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}},
    )
    second = await repo.acquire("leader", "pod-b", 30)

    assert second["acquired"] is True
    assert second["fencing_token"] > first["fencing_token"]
    assert await repo.release("leader", "pod-a") is False
    assert (await repo.get("leader"))["owner"] == "pod-b"


@pytest.mark.asyncio
async def test_acquire_immediately_after_release_succeeds():
    repo, _database = _mongo_repo()

    await repo.acquire("leader", "pod-a", 30)
    await repo.release("leader", "pod-a")
    second = await repo.acquire("leader", "pod-b", 30)

    assert second["acquired"] is True
    assert second["owner"] == "pod-b"


@pytest.mark.asyncio
async def test_release_keeps_expiry_before_now_for_ttl_index():
    repo, database = _mongo_repo()

    await repo.acquire("leader", "pod-a", 30)
    before_release = datetime.now(UTC)
    await repo.release("leader", "pod-a")
    released = await database["service_leases"].find_one({"name": "leader"})

    assert released["expires_at"].replace(tzinfo=UTC) < before_release


@pytest.mark.asyncio
async def test_acquire_uses_expiry_cas_and_upsert():
    now = datetime.now(UTC)
    collection = SimpleNamespace(
        find_one_and_update=AsyncMock(
            return_value={
                "name": "leader:dm",
                "owner": "pod-a",
                "expires_at": now,
                "fencing_token": 1,
            }
        ),
        find_one=AsyncMock(),
    )
    result = await _repo(collection).acquire("leader:dm", "pod-a", 30)
    query, _update = collection.find_one_and_update.call_args.args
    assert result["acquired"] is True
    assert "$or" in query
    assert collection.find_one_and_update.call_args.kwargs["upsert"] is True


@pytest.mark.asyncio
async def test_duplicate_acquire_returns_current_holder():
    now = datetime.now(UTC)
    holder = {"name": "x", "owner": "pod-a", "expires_at": now, "fencing_token": 4}
    collection = SimpleNamespace(
        find_one_and_update=AsyncMock(side_effect=DuplicateKeyError("duplicate")),
        find_one=AsyncMock(return_value=holder),
    )
    result = await _repo(collection).acquire("x", "pod-b", 10)
    assert result == {
        "acquired": False,
        **holder,
        "acquired_at": None,
        "renewed_at": None,
    }


@pytest.mark.asyncio
async def test_renew_non_owner_returns_none_and_release_filters_owner():
    collection = SimpleNamespace(
        find_one_and_update=AsyncMock(return_value=None),
        update_one=AsyncMock(return_value=SimpleNamespace(modified_count=1)),
    )
    repo = _repo(collection)
    assert await repo.renew("x", "pod-b", 10) is None
    assert await repo.release("x", "pod-b") is True
    assert collection.update_one.call_args.args[0] == {"name": "x", "owner": "pod-b"}
    assert collection.update_one.call_args.args[1]["$set"]["owner"] is None
    assert collection.update_one.call_args.args[1]["$set"][
        "expires_at"
    ] <= datetime.now(UTC)


def test_collection_rejects_missing_isolated_database():
    with pytest.raises(RuntimeError, match="isolated lease database") as raised:
        LeaseRepository(SimpleNamespace(db={"service_leases": object()}))._collection()
    assert "isolated lease database" in str(raised.value)


@pytest.mark.asyncio
async def test_renew_with_old_fencing_token_is_refused():
    collection = SimpleNamespace(find_one_and_update=AsyncMock(return_value=None))
    repo = _repo(collection)
    assert await repo.renew("x", "pod-a", 10, fencing_token=3) is None
    query = collection.find_one_and_update.call_args.args[0]
    assert query["fencing_token"] == 3
    assert query["owner"] == "pod-a"


@pytest.mark.asyncio
async def test_renew_without_token_does_not_filter_on_it():
    collection = SimpleNamespace(find_one_and_update=AsyncMock(return_value=None))
    await _repo(collection).renew("x", "pod-a", 10)
    assert "fencing_token" not in collection.find_one_and_update.call_args.args[0]
