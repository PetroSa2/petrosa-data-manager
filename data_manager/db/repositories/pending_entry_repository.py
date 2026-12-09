"""Durable pending SL/TP entries (petrosa-tradeengine#915), keyed by client_order_id."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from data_manager.db.repositories.base_repository import BaseRepository

PENDING_ENTRIES_COLLECTION = "pending_entries"
# done and dropped rows are only history; a native TTL index removes them 7 days after _ttl_done_at is stamped.
PENDING_ENTRIES_DONE_TTL_SECONDS = 7 * 86400
OPEN_STATUSES = ("submitting", "pending", "placing")
TERMINAL_STATUSES = ("done", "dropped")
ALL_STATUSES = OPEN_STATUSES + TERMINAL_STATUSES


class PendingEntryNotFound(LookupError):
    pass


class PendingEntryConflict(ValueError):
    pass


class PendingEntryRepository(BaseRepository):
    def _collection(self):  # type: ignore[no-untyped-def]
        if self.mongodb is None or self.mongodb.db is None:
            raise RuntimeError("MongoDB is not available")
        return self.mongodb.db[PENDING_ENTRIES_COLLECTION]

    @staticmethod
    def _public(doc: dict[str, Any] | None) -> dict[str, Any] | None:
        if doc is None:
            return None
        return {k: v for k, v in doc.items() if k not in ("_id", "_ttl_done_at")}

    async def create(
        self, client_order_id: str, status: str, data: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Insert when absent. An existing row is returned unchanged (idempotent PUT)."""
        now = datetime.now(UTC)
        document = {
            "client_order_id": client_order_id,
            "status": status,
            "version": 1,
            "data": data,
            "created_at": now,
            "updated_at": now,
        }
        if status in TERMINAL_STATUSES:
            document["_ttl_done_at"] = now
        try:
            await self._collection().insert_one(dict(document))
            return self._public(document) or {}, True
        except DuplicateKeyError:
            existing = await self._collection().find_one(
                {"client_order_id": client_order_id}
            )
            return self._public(existing) or {}, False

    async def get(self, client_order_id: str) -> dict[str, Any] | None:
        return self._public(
            await self._collection().find_one({"client_order_id": client_order_id})
        )

    async def list_by_status(self, status: str, limit: int) -> list[dict[str, Any]]:
        statuses = list(OPEN_STATUSES) if status == "open" else [status]
        cursor = (
            self._collection()
            .find({"status": {"$in": statuses}})
            .sort("created_at", ASCENDING)
            .limit(limit)
        )
        return [self._public(doc) or {} async for doc in cursor]

    async def transition(
        self,
        client_order_id: str,
        expected_status: str,
        status: str,
        fields: dict[str, Any],
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Compare-and-set on status (and optionally version). Raises on mismatch."""
        now = datetime.now(UTC)
        query: dict[str, Any] = {
            "client_order_id": client_order_id,
            "status": expected_status,
        }
        if expected_version is not None:
            query["version"] = expected_version
        values: dict[str, Any] = {f"data.{k}": v for k, v in fields.items()}
        values.update({"status": status, "updated_at": now})
        if status in TERMINAL_STATUSES:
            values["_ttl_done_at"] = now
        doc = await self._collection().find_one_and_update(
            query,
            {"$set": values, "$inc": {"version": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is not None:
            return self._public(doc) or {}
        current = await self._collection().find_one(
            {"client_order_id": client_order_id}
        )
        if current is None:
            raise PendingEntryNotFound(client_order_id)
        raise PendingEntryConflict(
            f"status={current.get('status')} version={current.get('version')}"
        )
