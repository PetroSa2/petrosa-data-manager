"""
Leader Election Manager for Data Manager using MongoDB.

This module provides distributed leader election capabilities to ensure only one
pod runs background schedulers (auditor, analytics) across multiple replicas.

Based on the pattern from petrosa-tradeengine/shared/distributed_lock.py
"""

import asyncio
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017
from typing import Any

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

import constants

logger = logging.getLogger(__name__)

# Fixed _id of the single leader document: always unique, so one claimer wins.
_LEADER_DOC_ID = "leader"


class LeaderElectionManager:
    """Manages leader election for coordination across pods using MongoDB."""

    def __init__(self) -> None:
        """Initialize leader election manager."""
        self.pod_id = os.getenv("HOSTNAME", str(uuid.uuid4()))
        self.heartbeat_interval = constants.LEADER_ELECTION_HEARTBEAT_INTERVAL
        self.election_timeout = constants.LEADER_ELECTION_TIMEOUT
        self.is_leader = False
        self.leader_pod_id: str | None = None
        self.heartbeat_task: asyncio.Task[None] | None = None
        self.follower_task: asyncio.Task[None] | None = None
        self.mongodb_client: Any = None
        self.mongodb_db: Any = None
        self._running = False

    async def initialize(self, mongodb_client: Any) -> None:
        """
        Initialize leader election manager with MongoDB connection.

        Args:
            mongodb_client: Motor MongoDB client instance
        """
        try:
            self.mongodb_client = mongodb_client

            # Get database from MongoDB connection string
            # Extract database name from MONGODB_URL or use default
            database_name = constants.MONGODB_DB
            self.mongodb_db = self.mongodb_client[database_name]

            # Test connection
            await self.mongodb_client.admin.command("ping")
            logger.info(f"Leader election initialized for pod {self.pod_id}")

            # Create indexes for leader election collection
            await self._ensure_indexes()

        except Exception as e:
            logger.error(f"Failed to initialize leader election: {e}", exc_info=True)
            self.mongodb_client = None
            self.mongodb_db = None
            raise

    async def _ensure_indexes(self) -> None:
        """Ensure required indexes exist on leader election collection.

        Each index is ensured independently, so one failure (for example an
        existing index with the same name and different options) does not skip
        the others. `status` is non-unique: every write targets the single
        document {"status": "leader"}, and the live collection and
        scripts/setup_leader_election.py already use a non-unique `status_1`.
        """
        if self.mongodb_db is None:
            return

        leader_collection = self.mongodb_db.leader_election
        specs = [
            ("status_1", ("status",), {}),
            ("pod_id_1", ("pod_id",), {}),
            (
                "last_heartbeat_1",
                ("last_heartbeat",),
                {"expireAfterSeconds": self.election_timeout * 2},
            ),
        ]
        for name, args, kwargs in specs:
            try:
                await leader_collection.create_index(*args, **kwargs)
            except Exception as e:
                logger.error(f"Failed to create leader election index {name}: {e}")

    async def start(self) -> bool:
        """
        Start leader election process.

        Returns:
            True if successfully became leader or started as follower
        """
        if self.mongodb_db is None:
            logger.error("Cannot start leader election: MongoDB not initialized")
            return False

        try:
            self._running = True

            # Try to become leader
            await self._try_become_leader()

            if self.is_leader:
                logger.info(f"Pod {self.pod_id} elected as LEADER")
                # Start heartbeat task
                self.heartbeat_task = asyncio.create_task(self._maintain_leadership())
            else:
                logger.info(
                    f"Pod {self.pod_id} is a FOLLOWER. Leader: {self.leader_pod_id}"
                )
                self.follower_task = asyncio.create_task(self._wait_for_leadership())

            return True

        except Exception as e:
            logger.error(f"Error starting leader election: {e}", exc_info=True)
            return False

    async def stop(self) -> None:
        """Stop leader election and release leadership if held."""
        self._running = False

        # Stop heartbeat task
        if self.heartbeat_task:
            self.heartbeat_task.cancel()
            try:
                await self.heartbeat_task
            except asyncio.CancelledError:
                pass

        if self.follower_task:
            self.follower_task.cancel()
            try:
                await self.follower_task
            except asyncio.CancelledError:
                pass

        # Release leadership if we are the leader
        if self.is_leader:
            await self._release_leadership()

        logger.info("Leader election stopped")

    async def _wait_for_leadership(self) -> None:
        """Retry leader election until this pod wins or is stopped."""
        try:
            while self._running and not self.is_leader:
                await asyncio.sleep(self.heartbeat_interval)
                if not self._running:
                    break

                if await self._try_become_leader():
                    logger.info(f"Pod {self.pod_id} elected as LEADER after retry")
                    if self._running and self.heartbeat_task is None:
                        self.heartbeat_task = asyncio.create_task(
                            self._maintain_leadership()
                        )
                    break
        except asyncio.CancelledError:
            logger.info("Follower election task cancelled")
        except Exception as e:
            logger.error(f"Error retrying leader election: {e}", exc_info=True)
        finally:
            if asyncio.current_task() is self.follower_task:
                self.follower_task = None

    async def _try_become_leader(self) -> bool:
        """
        Try to become the leader pod using MongoDB atomic operations.

        Returns:
            True if became leader, False otherwise
        """
        if self.mongodb_db is None:
            return False

        try:
            leader_election = self.mongodb_db.leader_election

            await self._migrate_legacy_leader(leader_election)

            now = datetime.now(UTC)
            stale_cutoff = now - timedelta(seconds=self.election_timeout)
            # One atomic step. The filter matches the fixed leader document only
            # when it is ours, stale or has no heartbeat. When it is live and held
            # by another pod nothing matches, the upsert tries to insert the same
            # _id and fails with DuplicateKeyError. `_id` is always unique, so
            # at most one claimer wins, on an empty collection and on a stale
            # takeover alike.
            try:
                leader_doc = await leader_election.find_one_and_update(
                    {
                        "_id": _LEADER_DOC_ID,
                        "$or": [
                            {"pod_id": self.pod_id},
                            {"last_heartbeat": {"$lt": stale_cutoff}},
                            {"last_heartbeat": None},
                        ],
                    },
                    {
                        "$set": {
                            "status": "leader",
                            "pod_id": self.pod_id,
                            "elected_at": now,
                            "last_heartbeat": now,
                            "updated_at": now,
                        }
                    },
                    upsert=True,
                    return_document=ReturnDocument.AFTER,
                )
            except DuplicateKeyError:
                leader_doc = None

            if leader_doc and leader_doc["pod_id"] == self.pod_id:
                self.is_leader = True
                self.leader_pod_id = self.pod_id
                logger.info(f"Pod {self.pod_id} successfully elected as leader")
                return True

            current = await leader_election.find_one({"_id": _LEADER_DOC_ID})
            self.is_leader = False
            self.leader_pod_id = current["pod_id"] if current else None
            logger.info(
                f"Pod {self.pod_id} is a follower. Leader: {self.leader_pod_id}"
            )
            return False

        except Exception as e:
            logger.error(f"Error in leader election: {e}", exc_info=True)
            self.is_leader = False
            return False

    async def _migrate_legacy_leader(self, leader_election: Any) -> None:
        """Move a legacy leader document (ObjectId _id) to the fixed _id.

        Copy first, delete second, and keep status "leader" on the copy, so an
        old pod that still filters on status keeps using the one live document
        during a rolling deploy. Idempotent: both pods may run it at once. It runs
        at every claim because a TTL expiry lets an old pod upsert a new legacy
        document. If the fixed document already exists, the legacy one is a
        duplicate from an old pod and is removed.

        shortcut: remove this after the rollout that ships it, once no old pod runs.
        """
        legacy = await leader_election.find_one(
            {"status": "leader", "_id": {"$ne": _LEADER_DOC_ID}}
        )
        if not legacy:
            return
        try:
            await leader_election.insert_one({**legacy, "_id": _LEADER_DOC_ID})
        except DuplicateKeyError:
            pass
        await leader_election.delete_one({"_id": legacy["_id"]})
        logger.info("Migrated legacy leader document to _id 'leader'")

    async def _maintain_leadership(self) -> None:
        """Maintain leadership by sending periodic heartbeats."""
        logger.info(f"Starting leadership heartbeat for pod {self.pod_id}")

        while self._running and self.is_leader:
            try:
                await asyncio.sleep(self.heartbeat_interval)

                if not self._running:
                    break

                # Send heartbeat
                success = await self._send_heartbeat()

                if not success:
                    logger.warning("Failed to send heartbeat, checking leadership...")
                    # Verify we're still the leader
                    if not await self._verify_leadership():
                        logger.error(
                            f"Lost leadership! Pod {self.pod_id} is no longer leader"
                        )
                        self.is_leader = False
                        if self._running and self.follower_task is None:
                            self.follower_task = asyncio.create_task(
                                self._wait_for_leadership()
                            )
                        break

            except asyncio.CancelledError:
                logger.info("Heartbeat task cancelled")
                break
            except Exception as e:
                logger.error(f"Error in heartbeat maintenance: {e}", exc_info=True)
                await asyncio.sleep(5)  # Backoff on error

        logger.info("Leadership heartbeat stopped")
        if asyncio.current_task() is self.heartbeat_task:
            self.heartbeat_task = None

    async def _send_heartbeat(self) -> bool:
        """
        Send heartbeat to update last_heartbeat timestamp.

        Returns:
            True if heartbeat successful
        """
        if self.mongodb_db is None:
            return False

        try:
            leader_election = self.mongodb_db.leader_election
            result = await leader_election.update_one(
                {"_id": _LEADER_DOC_ID, "pod_id": self.pod_id},
                {
                    "$set": {
                        "last_heartbeat": datetime.now(UTC),
                        "updated_at": datetime.now(UTC),
                    }
                },
            )

            if result.modified_count > 0:
                logger.debug(f"Heartbeat sent by leader {self.pod_id}")
                return True
            else:
                logger.warning(
                    f"Heartbeat failed: No document modified for pod {self.pod_id}"
                )
                return False

        except Exception as e:
            logger.error(f"Error sending heartbeat: {e}")
            return False

    async def _verify_leadership(self) -> bool:
        """
        Verify that this pod is still the leader.

        Returns:
            True if still leader
        """
        if self.mongodb_db is None:
            return False

        try:
            leader_election = self.mongodb_db.leader_election
            leader_doc = await leader_election.find_one({"_id": _LEADER_DOC_ID})

            return bool(leader_doc and leader_doc["pod_id"] == self.pod_id)

        except Exception as e:
            logger.error(f"Error verifying leadership: {e}")
            return False

    async def _release_leadership(self) -> None:
        """Release leadership gracefully."""
        if self.mongodb_db is None:
            return

        try:
            leader_election = self.mongodb_db.leader_election
            result = await leader_election.delete_one(
                {"_id": _LEADER_DOC_ID, "pod_id": self.pod_id}
            )

            if result.deleted_count > 0:
                logger.info(f"Leadership released by pod {self.pod_id}")
            else:
                logger.warning(f"No leadership to release for pod {self.pod_id}")

            self.is_leader = False

        except Exception as e:
            logger.error(f"Error releasing leadership: {e}")
            self.is_leader = False

    def get_status(self) -> dict:
        """
        Get current leader election status.

        Returns:
            Dictionary with status information
        """
        return {
            "pod_id": self.pod_id,
            "is_leader": self.is_leader,
            "leader_pod_id": self.leader_pod_id,
            "running": self._running,
            "heartbeat_interval": self.heartbeat_interval,
            "election_timeout": self.election_timeout,
        }
