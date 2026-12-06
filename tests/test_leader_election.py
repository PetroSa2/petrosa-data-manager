"""
Unit tests for data_manager.leader_election.LeaderElectionManager.

MongoDB client is mocked end-to-end (motor-style async ops). Tests cover the
real election logic: becoming leader on empty state, losing to active leader,
taking over stale leader, heartbeat send/verify, graceful release.
"""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from data_manager.leader_election import LeaderElectionManager


def make_mongo_client():
    """Build a motor-style mock with .admin.command and __getitem__ for db access."""
    client = MagicMock()
    client.admin.command = AsyncMock(return_value={"ok": 1})

    db = MagicMock()
    leader_collection = MagicMock()
    leader_collection.create_index = AsyncMock()
    leader_collection.find_one = AsyncMock(return_value=None)
    leader_collection.update_one = AsyncMock()
    leader_collection.delete_one = AsyncMock()
    db.leader_election = leader_collection

    client.__getitem__ = MagicMock(return_value=db)
    return client, db, leader_collection


def _field_match(doc, field, cond):
    value = doc.get(field)
    if isinstance(cond, dict):
        if "$lt" in cond:
            return value is not None and value < cond["$lt"]
        if "$ne" in cond:
            return value != cond["$ne"]
        raise NotImplementedError(cond)
    return value == cond


def _matches(doc, flt):
    for key, cond in flt.items():
        if key == "$or":
            if not any(_matches(doc, sub) for sub in cond):
                return False
        elif not _field_match(doc, key, cond):
            return False
    return True


class FakeLeaderCollection:
    """In-memory leader_election collection with a unique _id.

    Each op yields to the event loop first, so interleaving claimers can race.
    Each single-document op is atomic, as it is in MongoDB.
    """

    def __init__(self):
        self.docs = []
        self.create_index = AsyncMock()

    async def find_one(self, flt):
        await asyncio.sleep(0)
        return next((dict(d) for d in self.docs if _matches(d, flt)), None)

    async def insert_one(self, doc):
        await asyncio.sleep(0)
        if any(d["_id"] == doc["_id"] for d in self.docs):
            raise DuplicateKeyError("dup _id")
        self.docs.append(dict(doc))

    async def delete_one(self, flt):
        await asyncio.sleep(0)
        for d in self.docs:
            if _matches(d, flt):
                self.docs.remove(d)
                return MagicMock(deleted_count=1)
        return MagicMock(deleted_count=0)

    async def update_one(self, flt, update):
        await asyncio.sleep(0)
        for d in self.docs:
            if _matches(d, flt):
                d.update(update["$set"])
                return MagicMock(modified_count=1)
        return MagicMock(modified_count=0)

    async def find_one_and_update(
        self, flt, update, upsert=False, return_document=None
    ):
        await asyncio.sleep(0)
        assert return_document == ReturnDocument.AFTER
        for d in self.docs:
            if _matches(d, flt):
                d.update(update["$set"])
                return dict(d)
        if not upsert:
            return None
        if any(d["_id"] == flt["_id"] for d in self.docs):
            raise DuplicateKeyError("dup _id")
        doc = {"_id": flt["_id"], **update["$set"]}
        self.docs.append(doc)
        return dict(doc)


def make_fake_db(docs=()):
    coll = FakeLeaderCollection()
    coll.docs = [dict(d) for d in docs]
    db = MagicMock()
    db.leader_election = coll
    return db, coll


def make_manager(db, pod_id):
    mgr = LeaderElectionManager()
    mgr.pod_id = pod_id
    mgr.mongodb_db = db
    mgr.election_timeout = 30
    return mgr


async def _wait_until(predicate):
    while not predicate():
        await asyncio.sleep(0)


class TestInitialize:
    @pytest.mark.asyncio
    async def test_initialize_connects_and_ensures_indexes(self):
        client, db, coll = make_mongo_client()
        mgr = LeaderElectionManager()
        await mgr.initialize(client)
        assert mgr.mongodb_client is client
        assert mgr.mongodb_db is db
        # admin.command("ping") called
        client.admin.command.assert_called_once_with("ping")
        # Three indexes created on leader_election collection.
        assert coll.create_index.call_count == 3
        coll.create_index.assert_any_call("status")

    @pytest.mark.asyncio
    async def test_initialize_propagates_connect_error(self):
        client = MagicMock()
        client.admin.command = AsyncMock(side_effect=RuntimeError("mongo down"))
        client.__getitem__ = MagicMock(return_value=MagicMock())
        mgr = LeaderElectionManager()
        with pytest.raises(RuntimeError, match="mongo down"):
            await mgr.initialize(client)
        # State should be reset on failure.
        assert mgr.mongodb_client is None
        assert mgr.mongodb_db is None


class TestEnsureIndexes:
    @pytest.mark.asyncio
    async def test_returns_early_when_db_is_none(self):
        mgr = LeaderElectionManager()
        mgr.mongodb_db = None
        # Should not raise.
        await mgr._ensure_indexes()
        # No db access happened — nothing to assert other than reaching here.
        assert mgr.mongodb_db is None

    @pytest.mark.asyncio
    async def test_swallows_index_creation_errors(self):
        mgr = LeaderElectionManager()
        db = MagicMock()
        db.leader_election.create_index = AsyncMock(side_effect=RuntimeError("x"))
        mgr.mongodb_db = db
        # Must not raise.
        await mgr._ensure_indexes()
        # First call happened before error swallowed.
        db.leader_election.create_index.assert_called()


class TestEnsureIndexesConflict:
    @pytest.mark.asyncio
    async def test_conflicting_status_index_does_not_skip_others(self, caplog):
        mgr = LeaderElectionManager()
        db = MagicMock()

        async def create_index(key, **kwargs):
            if key == "status":
                raise RuntimeError("An existing index has the same name")

        db.leader_election.create_index = AsyncMock(side_effect=create_index)
        mgr.mongodb_db = db
        with caplog.at_level("ERROR"):
            await mgr._ensure_indexes()
        calls = db.leader_election.create_index.call_args_list
        assert [c.args[0] for c in calls] == ["status", "pod_id", "last_heartbeat"]
        assert calls[2].kwargs == {"expireAfterSeconds": mgr.election_timeout * 2}
        assert "status_1" in caplog.text


class TestStart:
    @pytest.mark.asyncio
    async def test_returns_false_when_db_not_initialized(self):
        mgr = LeaderElectionManager()
        # mongodb_db is None by default.
        assert await mgr.start() is False


class TestTryBecomeLeader:
    @pytest.mark.asyncio
    async def test_returns_false_when_db_is_none(self):
        mgr = LeaderElectionManager()
        # mongodb_db None.
        assert await mgr._try_become_leader() is False

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self):
        client, db, coll = make_mongo_client()
        coll.find_one = AsyncMock(side_effect=RuntimeError("mongo down"))
        mgr = LeaderElectionManager()
        mgr.mongodb_db = db
        assert await mgr._try_become_leader() is False
        assert mgr.is_leader is False


class TestStartAtomicClaim:
    @pytest.mark.asyncio
    async def test_starts_as_leader_on_empty_collection(self):
        db, coll = make_fake_db()
        mgr = make_manager(db, "test-pod")
        assert await mgr.start() is True
        assert mgr.is_leader is True
        assert coll.docs[0]["_id"] == "leader"
        assert coll.docs[0]["status"] == "leader"
        await mgr.stop()

    @pytest.mark.asyncio
    async def test_starts_as_follower_when_leader_exists(self):
        db, coll = make_fake_db(
            [
                {
                    "_id": "leader",
                    "status": "leader",
                    "pod_id": "other-pod",
                    "last_heartbeat": datetime.now(UTC),
                }
            ]
        )
        mgr = make_manager(db, "test-pod")
        mgr.heartbeat_interval = 60
        assert await mgr.start() is True
        assert mgr.is_leader is False
        assert mgr.leader_pod_id == "other-pod"
        await mgr.stop()

    @pytest.mark.asyncio
    async def test_follower_takes_over_after_leader_disappears(self):
        db, coll = make_fake_db(
            [
                {
                    "_id": "leader",
                    "status": "leader",
                    "pod_id": "other-pod",
                    "last_heartbeat": datetime.now(UTC),
                }
            ]
        )
        mgr = make_manager(db, "test-pod")
        mgr.heartbeat_interval = 0.001
        assert await mgr.start() is True
        assert mgr.is_leader is False
        coll.docs.clear()
        await asyncio.wait_for(_wait_until(lambda: mgr.is_leader), timeout=1)
        await mgr.stop()
        assert mgr.is_leader is False


class TestAtomicClaim:
    @pytest.mark.asyncio
    async def test_two_claimers_on_empty_collection_exactly_one_wins(self):
        db, coll = make_fake_db()
        a, b = make_manager(db, "pod-a"), make_manager(db, "pod-b")
        results = await asyncio.gather(a._try_become_leader(), b._try_become_leader())
        assert sorted(results) == [False, True]
        assert len(coll.docs) == 1
        winner = a if results[0] else b
        loser = b if results[0] else a
        assert coll.docs[0]["pod_id"] == winner.pod_id
        assert loser.leader_pod_id == winner.pod_id

    @pytest.mark.asyncio
    async def test_many_claimers_exactly_one_wins(self):
        db, coll = make_fake_db()
        mgrs = [make_manager(db, f"pod-{i}") for i in range(8)]
        results = await asyncio.gather(*(m._try_become_leader() for m in mgrs))
        assert results.count(True) == 1
        assert len(coll.docs) == 1

    @pytest.mark.asyncio
    async def test_two_claimers_on_stale_leader_exactly_one_wins(self):
        stale = datetime.now(UTC) - timedelta(hours=1)
        db, coll = make_fake_db(
            [
                {
                    "_id": "leader",
                    "status": "leader",
                    "pod_id": "dead-pod",
                    "last_heartbeat": stale,
                }
            ]
        )
        a, b = make_manager(db, "pod-a"), make_manager(db, "pod-b")
        results = await asyncio.gather(a._try_become_leader(), b._try_become_leader())
        assert sorted(results) == [False, True]
        assert len(coll.docs) == 1

    @pytest.mark.asyncio
    async def test_leader_renews_own_claim(self):
        db, coll = make_fake_db(
            [
                {
                    "_id": "leader",
                    "status": "leader",
                    "pod_id": "pod-a",
                    "last_heartbeat": datetime.now(UTC),
                }
            ]
        )
        assert await make_manager(db, "pod-a")._try_become_leader() is True

    @pytest.mark.asyncio
    async def test_live_leader_stays_leader_against_challenger(self):
        db, coll = make_fake_db()
        a, b = make_manager(db, "pod-a"), make_manager(db, "pod-b")
        assert await a._try_become_leader() is True
        assert await b._try_become_leader() is False
        assert coll.docs[0]["pod_id"] == "pod-a"

    @pytest.mark.asyncio
    async def test_document_without_heartbeat_is_claimable(self):
        db, coll = make_fake_db([{"_id": "leader", "status": "leader", "pod_id": "x"}])
        assert await make_manager(db, "pod-a")._try_become_leader() is True

    @pytest.mark.asyncio
    async def test_duplicate_key_on_claim_is_follower(self):
        coll = MagicMock()
        coll.find_one = AsyncMock(return_value={"_id": "leader", "pod_id": "other"})
        coll.find_one_and_update = AsyncMock(side_effect=DuplicateKeyError("dup"))
        db = MagicMock()
        db.leader_election = coll
        mgr = make_manager(db, "pod-a")
        # no legacy doc: first find_one answers the migration probe
        coll.find_one = AsyncMock(
            side_effect=[None, {"_id": "leader", "pod_id": "other"}]
        )
        assert await mgr._try_become_leader() is False
        assert mgr.leader_pod_id == "other"

    @pytest.mark.asyncio
    async def test_claim_filter_pins_leader_id(self):
        coll = MagicMock()
        coll.find_one = AsyncMock(return_value=None)
        coll.find_one_and_update = AsyncMock(
            return_value={"_id": "leader", "pod_id": "pod-a"}
        )
        db = MagicMock()
        db.leader_election = coll
        assert await make_manager(db, "pod-a")._try_become_leader() is True
        args = coll.find_one_and_update.await_args
        assert args.args[0]["_id"] == "leader"
        assert args.kwargs["upsert"] is True


class TestLegacyMigration:
    LEGACY = {
        "_id": "legacy-object-id",
        "status": "leader",
        "pod_id": "old-pod",
    }

    @pytest.mark.asyncio
    async def test_live_legacy_leader_is_copied_then_kept_as_leader(self):
        legacy = {**self.LEGACY, "last_heartbeat": datetime.now(UTC)}
        db, coll = make_fake_db([legacy])
        mgr = make_manager(db, "new-pod")
        assert await mgr._try_become_leader() is False
        assert mgr.leader_pod_id == "old-pod"
        assert [d["_id"] for d in coll.docs] == ["leader"]
        assert coll.docs[0]["status"] == "leader"
        assert coll.docs[0]["pod_id"] == "old-pod"

    @pytest.mark.asyncio
    async def test_copy_happens_before_delete(self):
        legacy = {**self.LEGACY, "last_heartbeat": datetime.now(UTC)}
        db, coll = make_fake_db([legacy])
        order = []
        orig_insert, orig_delete = coll.insert_one, coll.delete_one

        async def insert(doc):
            await orig_insert(doc)
            order.append("insert")

        async def delete(flt):
            order.append("delete")
            assert any(d["_id"] == "leader" for d in coll.docs)
            return await orig_delete(flt)

        coll.insert_one, coll.delete_one = insert, delete
        await make_manager(db, "new-pod")._try_become_leader()
        assert order == ["insert", "delete"]

    @pytest.mark.asyncio
    async def test_duplicate_legacy_next_to_fixed_doc_is_removed(self):
        now = datetime.now(UTC)
        db, coll = make_fake_db(
            [
                {
                    "_id": "leader",
                    "status": "leader",
                    "pod_id": "new-a",
                    "last_heartbeat": now,
                },
                {**self.LEGACY, "last_heartbeat": now},
            ]
        )
        assert await make_manager(db, "new-b")._try_become_leader() is False
        assert [d["_id"] for d in coll.docs] == ["leader"]
        assert coll.docs[0]["pod_id"] == "new-a"

    @pytest.mark.asyncio
    async def test_two_pods_migrating_at_once_leave_one_document(self):
        legacy = {**self.LEGACY, "last_heartbeat": datetime.now(UTC)}
        db, coll = make_fake_db([legacy])
        a, b = make_manager(db, "pod-a"), make_manager(db, "pod-b")
        results = await asyncio.gather(a._try_become_leader(), b._try_become_leader())
        assert results == [False, False]
        assert [d["_id"] for d in coll.docs] == ["leader"]
        assert coll.docs[0]["pod_id"] == "old-pod"

    @pytest.mark.asyncio
    async def test_old_pod_status_filter_still_hits_the_one_document(self):
        db, coll = make_fake_db()
        assert await make_manager(db, "new-pod")._try_become_leader() is True
        found = await coll.find_one({"status": "leader"})
        assert found["pod_id"] == "new-pod"


class TestLeaderDocAddressing:
    @pytest.mark.asyncio
    async def test_heartbeat_release_and_verify_use_fixed_id(self):
        old = datetime.now(UTC) - timedelta(minutes=5)
        # A stray document with status "leader" and the same pod_id comes first.
        db, coll = make_fake_db(
            [
                {
                    "_id": "stray",
                    "status": "leader",
                    "pod_id": "pod-a",
                    "last_heartbeat": old,
                },
                {
                    "_id": "leader",
                    "status": "leader",
                    "pod_id": "pod-a",
                    "last_heartbeat": old,
                },
            ]
        )
        mgr = make_manager(db, "pod-a")
        assert await mgr._send_heartbeat() is True
        by_id = {d["_id"]: d for d in coll.docs}
        assert by_id["leader"]["last_heartbeat"] > old
        assert by_id["stray"]["last_heartbeat"] == old
        await mgr._release_leadership()
        assert [d["_id"] for d in coll.docs] == ["stray"]

    @pytest.mark.asyncio
    async def test_verify_reads_fixed_id_not_a_stray(self):
        db, coll = make_fake_db(
            [
                {"_id": "stray", "status": "leader", "pod_id": "pod-z"},
                {"_id": "leader", "status": "leader", "pod_id": "pod-a"},
            ]
        )
        assert await make_manager(db, "pod-a")._verify_leadership() is True
        assert await make_manager(db, "pod-z")._verify_leadership() is False


class TestSendHeartbeat:
    @pytest.mark.asyncio
    async def test_returns_false_when_db_is_none(self):
        mgr = LeaderElectionManager()
        assert await mgr._send_heartbeat() is False

    @pytest.mark.asyncio
    async def test_returns_true_when_document_modified(self):
        client, db, coll = make_mongo_client()
        result = MagicMock()
        result.modified_count = 1
        coll.update_one = AsyncMock(return_value=result)
        mgr = LeaderElectionManager()
        mgr.pod_id = "test-pod"
        mgr.mongodb_db = db
        assert await mgr._send_heartbeat() is True

    @pytest.mark.asyncio
    async def test_returns_false_when_no_document_modified(self):
        client, db, coll = make_mongo_client()
        result = MagicMock()
        result.modified_count = 0
        coll.update_one = AsyncMock(return_value=result)
        mgr = LeaderElectionManager()
        mgr.pod_id = "test-pod"
        mgr.mongodb_db = db
        assert await mgr._send_heartbeat() is False

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self):
        client, db, coll = make_mongo_client()
        coll.update_one = AsyncMock(side_effect=RuntimeError("x"))
        mgr = LeaderElectionManager()
        mgr.mongodb_db = db
        assert await mgr._send_heartbeat() is False


class TestVerifyLeadership:
    @pytest.mark.asyncio
    async def test_returns_false_when_db_is_none(self):
        mgr = LeaderElectionManager()
        assert await mgr._verify_leadership() is False

    @pytest.mark.asyncio
    async def test_returns_true_when_pod_is_leader(self):
        client, db, coll = make_mongo_client()
        coll.find_one = AsyncMock(return_value={"pod_id": "test-pod"})
        mgr = LeaderElectionManager()
        mgr.pod_id = "test-pod"
        mgr.mongodb_db = db
        assert await mgr._verify_leadership() is True

    @pytest.mark.asyncio
    async def test_returns_false_when_pod_is_not_leader(self):
        client, db, coll = make_mongo_client()
        coll.find_one = AsyncMock(return_value={"pod_id": "other-pod"})
        mgr = LeaderElectionManager()
        mgr.pod_id = "test-pod"
        mgr.mongodb_db = db
        assert await mgr._verify_leadership() is False

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self):
        client, db, coll = make_mongo_client()
        coll.find_one = AsyncMock(side_effect=RuntimeError("x"))
        mgr = LeaderElectionManager()
        mgr.mongodb_db = db
        assert await mgr._verify_leadership() is False


class TestReleaseLeadership:
    @pytest.mark.asyncio
    async def test_returns_early_when_db_is_none(self):
        mgr = LeaderElectionManager()
        mgr.is_leader = True
        await mgr._release_leadership()
        # No DB ops should have happened, no exception.
        assert mgr.is_leader is True  # state untouched when db absent

    @pytest.mark.asyncio
    async def test_clears_is_leader_when_deleted(self):
        client, db, coll = make_mongo_client()
        result = MagicMock()
        result.deleted_count = 1
        coll.delete_one = AsyncMock(return_value=result)
        mgr = LeaderElectionManager()
        mgr.mongodb_db = db
        mgr.is_leader = True
        await mgr._release_leadership()
        assert mgr.is_leader is False

    @pytest.mark.asyncio
    async def test_handles_no_document_deleted(self):
        client, db, coll = make_mongo_client()
        result = MagicMock()
        result.deleted_count = 0
        coll.delete_one = AsyncMock(return_value=result)
        mgr = LeaderElectionManager()
        mgr.mongodb_db = db
        mgr.is_leader = True
        await mgr._release_leadership()
        # Still flips is_leader off.
        assert mgr.is_leader is False

    @pytest.mark.asyncio
    async def test_swallows_exception(self):
        client, db, coll = make_mongo_client()
        coll.delete_one = AsyncMock(side_effect=RuntimeError("x"))
        mgr = LeaderElectionManager()
        mgr.mongodb_db = db
        mgr.is_leader = True
        # Must not raise.
        await mgr._release_leadership()


class TestStop:
    @pytest.mark.asyncio
    async def test_stop_when_not_running(self):
        mgr = LeaderElectionManager()
        # Should not raise even if never started.
        await mgr.stop()
        assert mgr._running is False

    @pytest.mark.asyncio
    async def test_stop_cancels_heartbeat_task(self):
        client, db, coll = make_mongo_client()
        coll.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
        mgr = LeaderElectionManager()
        mgr.mongodb_db = db
        mgr.is_leader = True

        async def long_running():
            await asyncio.sleep(60)

        mgr.heartbeat_task = asyncio.create_task(long_running())
        await mgr.stop()
        assert mgr.heartbeat_task.cancelled() or mgr.heartbeat_task.done()
        # Leadership was released.
        coll.delete_one.assert_called_once()

    @pytest.mark.asyncio
    async def test_stop_cancels_follower_task(self):
        db, coll = make_fake_db(
            [
                {
                    "_id": "leader",
                    "status": "leader",
                    "pod_id": "other-pod",
                    "last_heartbeat": datetime.now(UTC),
                }
            ]
        )
        mgr = LeaderElectionManager()
        mgr.mongodb_db = db
        mgr.heartbeat_interval = 60

        await mgr.start()
        follower_task = mgr.follower_task
        await mgr.stop()

        assert follower_task is not None
        assert follower_task.cancelled() or follower_task.done()


class TestGetStatus:
    def test_returns_status_dict(self):
        mgr = LeaderElectionManager()
        mgr.pod_id = "test-pod"
        mgr.is_leader = True
        mgr.leader_pod_id = "test-pod"
        status = mgr.get_status()
        assert isinstance(status, dict)
        assert status["pod_id"] == "test-pod"
        assert status["is_leader"] is True
