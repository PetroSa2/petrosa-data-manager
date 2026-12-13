"""Durable pending position writes (petrosa-data-manager#1055, tradeengine#920 part 1).

A row is one position write that a service wants applied exactly once. The service inserts it, a worker claims it
with a lease, applies it, then acks or fails it. Every transition after the claim is a compare-and-set on the key,
the owner and the fencing token, so a holder whose lease was taken over cannot change the row.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from data_manager.db.repositories.base_repository import BaseRepository

logger = logging.getLogger(__name__)

PENDING_WRITES_COLLECTION = "pending_writes"
LEASE_SECONDS = 60
# A row that was claimed this many times without an ack is parked as failed, so a poison row cannot loop forever.
MAX_ATTEMPTS = 10
# Acked and failed rows expire this long after they turn terminal. Failed rows keep the same window so an operator
# can reconcile them; pending and claimed rows never carry the TTL field, so they never expire.
TERMINAL_TTL_SECONDS = 30 * 86400
OPEN_STATUSES = ("pending", "claimed")
TERMINAL_STATUSES = ("acked", "failed")


def open_filter(now: datetime) -> dict[str, Any]:
    """Rows that count as open: pending, or claimed unless the lease ran out at the attempt cap.

    The claim path parks that last kind as failed, so it is not stuck. One definition for every open query.
    """
    return {
        "$or": [
            {"status": "pending"},
            {
                "status": "claimed",
                "$or": [
                    {"attempts": {"$lt": MAX_ATTEMPTS}},
                    {"lease_expires_at": {"$gte": now}},
                ],
            },
        ]
    }


def canonical_json(value: Any) -> str:
    """One byte string per value: sorted keys, no spaces, non-ASCII kept."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def idempotency_key(op: str, position_id: str, seq: int) -> str:
    """sha256 over the canonical JSON of [op, position_id, seq]; the delimiter cannot be forged by field content."""
    return hashlib.sha256(canonical_json([op, position_id, seq]).encode()).hexdigest()


def payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()


class PendingWriteConflict(ValueError):
    """Same key, different payload."""


class PendingWriteStaleToken(ValueError):
    """The owner or fencing token does not match the row, or the row is not claimed."""


class PendingWriteNotFound(LookupError):
    pass


class PendingWriteRepository(BaseRepository):
    def _collection(self):
        if self.mongodb is None or self.mongodb.db is None:
            raise RuntimeError("MongoDB is not available")
        return self.mongodb.db[PENDING_WRITES_COLLECTION]

    @staticmethod
    def _public(doc: dict[str, Any] | None) -> dict[str, Any] | None:
        if doc is None:
            return None
        return {k: v for k, v in doc.items() if k not in ("_id", "_ttl_done_at")}

    async def insert(
        self, op: str, position_id: str, seq: int, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Insert when absent. Same key and payload returns the row; same key, other payload raises."""
        key = idempotency_key(op, position_id, seq)
        digest = payload_hash(payload)
        now = datetime.now(UTC)
        document = {
            "idempotency_key": key,
            "op": op,
            "position_id": position_id,
            "seq": seq,
            "payload": payload,
            "payload_hash": digest,
            "status": "pending",
            "fencing_token": 0,
            "attempts": 0,
            "owner": None,
            "lease_expires_at": None,
            "created_at": now,
            "updated_at": now,
        }
        try:
            await self._collection().insert_one(dict(document))
            return self._public(document) or {}, True
        except DuplicateKeyError:
            existing = await self._collection().find_one({"idempotency_key": key})
            if (
                existing is None
            ):  # TTL removed it between the insert and the read: try once more
                await self._collection().insert_one(dict(document))
                return self._public(document) or {}, True
            if existing.get("payload_hash") != digest:
                raise PendingWriteConflict(
                    "idempotency key exists with a different payload"
                ) from None
            return self._public(existing) or {}, False

    async def oldest_open_created_at(
        self, now: datetime | None = None
    ) -> datetime | None:
        """created_at of the oldest open row, or None when none is open."""
        doc = await self._collection().find_one(
            open_filter(now or datetime.now(UTC)),
            projection={"created_at": 1},
            sort=[("created_at", ASCENDING)],
        )
        return doc.get("created_at") if doc else None

    async def open_count(self, now: datetime | None = None) -> int:
        """Number of open rows."""
        return int(
            await self._collection().count_documents(
                open_filter(now or datetime.now(UTC))
            )
        )

    async def claim(self, owner: str, limit: int) -> list[dict[str, Any]]:
        """Lease up to ``limit`` rows for 60 s, oldest first. Each claim bumps the row's fencing token.

        Per position, only the head row (lowest seq among its open rows) can be claimed, and only one row per
        position at a time, so a later write never overtakes an earlier one that is retrying, leased or waiting.
        """
        await self._park_exhausted()
        claimed: list[dict[str, Any]] = []
        blocked: list[str] = []
        for _ in range(
            limit * 20
        ):  # bound: every pass either claims a row or blocks a position
            if len(claimed) >= limit:
                break
            now = datetime.now(UTC)
            eligible = {
                "$or": [
                    {"status": "pending"},
                    {"status": "claimed", "lease_expires_at": {"$lt": now}},
                ],
                "attempts": {"$lt": MAX_ATTEMPTS},
                "position_id": {"$nin": blocked},
            }
            candidate = await self._collection().find_one(
                eligible, sort=[("created_at", ASCENDING)]
            )
            if candidate is None:
                break
            earlier = await self._collection().count_documents(
                {
                    "position_id": candidate["position_id"],
                    "status": {"$in": list(OPEN_STATUSES)},
                    "seq": {"$lt": candidate["seq"]},
                }
            )
            if earlier:
                blocked.append(candidate["position_id"])
                continue
            doc = await self._collection().find_one_and_update(
                {**eligible, "idempotency_key": candidate["idempotency_key"]},
                {
                    "$set": {
                        "status": "claimed",
                        "owner": owner,
                        "lease_expires_at": now + timedelta(seconds=LEASE_SECONDS),
                        "updated_at": now,
                    },
                    "$inc": {"fencing_token": 1, "attempts": 1},
                },
                return_document=ReturnDocument.AFTER,
            )
            if doc is None:
                continue  # another claimer took it first
            # One row per position per claim: its later rows wait for this one to be acked or failed.
            blocked.append(doc["position_id"])
            claimed.append(self._public(doc) or {})
        return claimed

    async def open_counts(self, limit: int) -> tuple[dict[str, int], bool]:
        """Open rows (pending or claimed) per position, and whether the list was cut at ``limit`` positions.

        Read-only. A claimed row whose lease ran out at the attempt cap counts as closed, the same answer
        the claim path gives once it parks that row; the parking itself stays with the claim path (te#931).
        """
        now = datetime.now(UTC)
        cursor = self._collection().aggregate(
            [
                {"$match": open_filter(now)},
                {"$group": {"_id": "$position_id", "open": {"$sum": 1}}},
                {"$sort": {"_id": 1}},
                {"$limit": limit + 1},
            ]
        )
        rows = [row async for row in cursor]
        return {str(r["_id"]): int(r["open"]) for r in rows[:limit]}, len(rows) > limit

    async def _park_exhausted(self) -> None:
        """Park rows whose last allowed claim expired without an ack (the worker crashed), so they reach TTL."""
        while True:
            now = datetime.now(UTC)
            doc = await self._collection().find_one_and_update(
                {
                    "status": "claimed",
                    "lease_expires_at": {"$lt": now},
                    "attempts": {"$gte": MAX_ATTEMPTS},
                },
                {
                    "$set": {
                        "status": "failed",
                        "owner": None,
                        "lease_expires_at": None,
                        "updated_at": now,
                        "_ttl_done_at": now,
                        "last_error": "lease expired at the attempt cap",
                    },
                    "$inc": {"fencing_token": 1},
                },
                return_document=ReturnDocument.AFTER,
            )
            if doc is None:
                return
            # Same alert line as a permanent fail: the position write was never applied.
            logger.error(
                "pending_write_failed key=%s op=%s position_id=%s attempts=%s",
                doc.get("idempotency_key"),
                doc.get("op"),
                doc.get("position_id"),
                doc.get("attempts"),
            )

    async def _finish(
        self,
        key: str,
        owner: str,
        token: int,
        status: str,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        update: dict[str, Any] = {
            "status": status,
            "owner": None,
            "lease_expires_at": None,
            "updated_at": now,
            **extra,
        }
        if status in TERMINAL_STATUSES:
            update["_ttl_done_at"] = now
        doc = await self._collection().find_one_and_update(
            {
                "idempotency_key": key,
                "status": "claimed",
                "owner": owner,
                "fencing_token": token,
            },
            {"$set": update},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            if await self._collection().find_one({"idempotency_key": key}) is None:
                raise PendingWriteNotFound(key)
            raise PendingWriteStaleToken("owner or fencing token is stale")
        return self._public(doc) or {}

    async def ack(self, key: str, owner: str, token: int) -> dict[str, Any]:
        return await self._finish(
            key, owner, token, "acked", {"acked_at": datetime.now(UTC)}
        )

    async def fail(
        self, key: str, owner: str, token: int, reason: str, retry: bool
    ) -> dict[str, Any]:
        """A retryable failure returns the row to pending; a permanent one (or the attempt cap) parks it as failed."""
        current = await self._collection().find_one({"idempotency_key": key})
        exhausted = (
            current is not None and int(current.get("attempts", 0)) >= MAX_ATTEMPTS
        )
        status = "pending" if retry and not exhausted else "failed"
        return await self._finish(
            key, owner, token, status, {"last_error": reason[:500]}
        )
