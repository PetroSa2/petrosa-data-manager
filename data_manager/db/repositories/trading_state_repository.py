"""MongoDB repository for live positions and daily P&L state."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo import DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from data_manager.db.repositories.base_repository import BaseRepository

OPEN_STATUSES = ["open", "partially_closed"]


class TradingStateConflictError(ValueError):
    pass


# petrosa-data-manager#881: a quarantined copy used to stay out of the MySQL history forever, even after the cause was
# gone and the document had thousands of newer versions. It is now released again when its version has advanced since
# it was quarantined, or after a cool-off, at most QUARANTINE_MAX_RELEASES times. After that it stays quarantined (it
# was dead-lettered when quarantined) and shows on the quarantined-documents gauge. Labelled fallbacks, env-overridable.
QUARANTINE_COOLOFF_SECONDS = float(
    os.getenv("TRADING_STATE_QUARANTINE_COOLOFF_SECONDS", str(6 * 3600))
)
QUARANTINE_MAX_RELEASES = int(os.getenv("TRADING_STATE_QUARANTINE_MAX_RELEASES", "3"))


class TradingStateRepository(BaseRepository):
    """CRUD operations for the operational trading state collections."""

    def _collection(self, name: str):
        if self.mongodb is None or self.mongodb.db is None:
            raise RuntimeError("MongoDB is not available")
        return self.mongodb.db[name]

    @staticmethod
    def _public(document: dict[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in document.items()
            if key != "_id" and not key.startswith("_mysql_copy_")
        }

    async def _update(
        self, table: str, identity: dict[str, str], data: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if self.mongodb is None:
            raise RuntimeError("MongoDB is not available")
        if "_id" in data or any(
            key in data and data[key] != value for key, value in identity.items()
        ):
            raise TradingStateConflictError("trading state identity is immutable")
        if "id" in data:
            existing = await self._collection(table).find_one(identity)
            if existing and data["id"] != existing.get("id"):
                raise TradingStateConflictError("trading state identity is immutable")
        query: dict[str, Any] = dict(identity)
        update = {
            "$set": self.mongodb._prepare_for_bson({**self._public(data), **identity})
        }
        if os.getenv("PETROSA_TRADING_MYSQL_COPY_ENABLED", "true").lower() == "true":
            sequence = await self._collection(
                "trading_state_mysql_sequences"
            ).find_one_and_update(
                {"_id": f"{table}:{next(iter(identity.values()))}"},
                {"$inc": {"version": 1}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            version = sequence["version"]
            update["$set"]["_mysql_copy_pending"] = True
            update["$set"]["_mysql_copy_attempted_at"] = datetime.min
            update["$set"]["_mysql_copy_version"] = version
            query["$or"] = [
                {"_mysql_copy_version": {"$lt": version}},
                {"_mysql_copy_version": {"$exists": False}},
            ]
        return query, update

    async def create_position(self, document: dict[str, Any]) -> bool:
        _, update = await self._update(
            "positions", {"position_id": document["position_id"]}, document
        )
        row = update["$set"]
        await self._collection("positions").insert_one(row)
        return True

    async def get_position(self, position_id: str) -> dict[str, Any] | None:
        doc = await self._collection("positions").find_one({"position_id": position_id})
        return self._public(doc) if doc else None

    async def update_position(
        self, position_id: str, data: dict[str, Any], *, upsert: bool = False
    ) -> int:
        query, update = await self._update(
            "positions", {"position_id": position_id}, data
        )
        try:
            result = await self._collection("positions").update_one(
                query, update, upsert=upsert
            )
        except DuplicateKeyError as exc:
            raise TradingStateConflictError("newer trading state write; retry") from exc
        changed = int(result.modified_count or result.upserted_id is not None)
        if not changed and "_mysql_copy_version" in update["$set"]:
            raise TradingStateConflictError("newer trading state write; retry")
        return changed

    async def get_position_with_version(
        self, position_id: str
    ) -> tuple[dict[str, Any], int] | None:
        """The public document and its durable write version from ONE read, so the pair is consistent (te#931)."""
        doc = await self._collection("positions").find_one({"position_id": position_id})
        if not doc:
            return None
        return self._public(doc), int(doc.get("_mysql_copy_version") or 0)

    async def patch_open_position(
        self,
        position_id: str,
        data: dict[str, Any],
        *,
        expected_version: int | None = None,
    ) -> bool:
        """Update a position only while it is open; False when closed or missing (see patch_open_position_cas)."""
        matched, _ = await self.patch_open_position_cas(
            position_id, data, expected_version=expected_version
        )
        return matched

    async def patch_open_position_cas(
        self,
        position_id: str,
        data: dict[str, Any],
        *,
        expected_version: int | None = None,
    ) -> tuple[bool, int | None]:
        """Update a position only while it is open; (False, None) when closed or missing.

        On success the second item is the version THIS write set (None when the MySQL copy is off).

        The status filter is part of the update_one query, so the check and the
        write are one atomic step. The write must carry the next MySQL-copy
        version, so the sequence is bumped first; when the guarded update
        matches nothing, the bump is taken back (compare-and-decrement on the
        same version), so a closed, missing or raced position leaves it unmoved.

        expected_version (te#931) makes it a compare-and-set: the write applies only while the stored
        version still equals it (0 means no version yet), else the open position raises a conflict (409).
        shortcut: the version lives in the MySQL-copy sequence, so with the copy disabled any
        expected_version above 0 conflicts; upgrade when the copy can be turned off.
        """
        query, update = await self._update(
            "positions", {"position_id": position_id}, data
        )
        query["status"] = {"$in": OPEN_STATUSES}
        if expected_version is not None:
            query["_mysql_copy_version"] = (
                expected_version if expected_version > 0 else {"$exists": False}
            )
            # The "older than the new version" guard in query["$or"] stays: a lagging sequence can never write a
            # lower version than the one stored.
        positions = self._collection("positions")
        try:
            result = await positions.update_one(query, update)
        except DuplicateKeyError as exc:
            await self._undo_sequence("positions", position_id, update)
            raise TradingStateConflictError("newer trading state write; retry") from exc
        if result.matched_count:
            return True, update["$set"].get("_mysql_copy_version")
        await self._undo_sequence("positions", position_id, update)
        if await positions.find_one(
            {"position_id": position_id, "status": {"$in": OPEN_STATUSES}}
        ):
            raise TradingStateConflictError("newer trading state write; retry")
        return False, None

    async def _undo_sequence(
        self, table: str, key: str, update: dict[str, Any]
    ) -> None:
        """Take back a sequence bump whose write matched nothing.

        Only while no newer writer has bumped it since; otherwise the counter
        has moved past us and the gap is harmless (versions only need to grow).
        """
        version = update["$set"].get("_mysql_copy_version")
        if version is None:
            return
        sequences = self._collection("trading_state_mysql_sequences")
        sequence_id = f"{table}:{key}"
        if version == 1:
            await sequences.delete_one({"_id": sequence_id, "version": 1})
        else:
            await sequences.update_one(
                {"_id": sequence_id, "version": version}, {"$inc": {"version": -1}}
            )

    async def get_audit(self, collection: str, audit_id: str) -> dict[str, Any] | None:
        """One audit record by id (dm#1050); None when absent."""
        doc = await self._collection(collection).find_one({"_id": audit_id})
        return dict(doc) if doc else None

    async def insert_audit(self, collection: str, record: dict[str, Any]) -> None:
        """Insert-only audit record keyed by ``_id``; DuplicateKeyError when it exists (dm#1050)."""
        await self._collection(collection).insert_one(record)

    async def delete_audit(self, collection: str, audit_id: str) -> None:
        await self._collection(collection).delete_one({"_id": audit_id})

    async def correct_closed_position(
        self,
        position_id: str,
        data: dict[str, Any],
        expected_before: dict[str, Any] | None = None,
    ) -> bool:
        """Set P&L fields on a closed row whose P&L is still unknown (dm#1050).

        The eligibility rule is in the update_one filter, so the check and the write are one atomic step and a
        concurrent writer is never overwritten. Same sequence handling as patch_open_position: the bump is taken
        back when nothing matched. False when the row is no longer eligible.
        """
        query, update = await self._update(
            "positions", {"position_id": position_id}, data
        )
        query["status"] = "closed"
        query["$and"] = [{"$or": [{"pnl_unknown": True}, {"pnl": None}]}]
        # The row must still hold the values the audit saw, so a later PUT is never overwritten.
        query.update(expected_before or {})
        try:
            result = await self._collection("positions").update_one(query, update)
        except DuplicateKeyError as exc:
            await self._undo_sequence("positions", position_id, update)
            raise TradingStateConflictError("newer trading state write; retry") from exc
        if result.matched_count:
            return True
        await self._undo_sequence("positions", position_id, update)
        return False

    async def adjust_daily_pnl(
        self, date: str, expected_current: float, after: float
    ) -> bool:
        """Set daily_pnl to ``after`` only while it still equals ``expected_current`` (dm#1050 compare-and-set)."""
        query, update = await self._update(
            "daily_pnl",
            {"date": date},
            {"daily_pnl": after, "updated_at": datetime.now(UTC)},
        )
        query["daily_pnl"] = expected_current
        result = await self._collection("daily_pnl").update_one(query, update)
        if result.matched_count:
            return True
        await self._undo_sequence("daily_pnl", date, update)
        return False

    async def close_position(self, position_id: str, data: dict[str, Any]) -> bool:
        query, update = await self._update(
            "positions", {"position_id": position_id}, {**data, "status": "closed"}
        )
        query["status"] = {"$in": ["open", "partially_closed"]}
        result = await self._collection("positions").update_one(query, update)
        return bool(result.modified_count)

    async def close_by_side(
        self, symbol: str, position_side: str, data: dict[str, Any]
    ) -> str | None:
        doc = await self._collection("positions").find_one(
            {
                "symbol": symbol,
                "position_side": position_side,
                "status": {"$in": ["open", "partially_closed"]},
            },
            sort=[("entry_time", DESCENDING)],
        )
        if not doc:
            return None
        await self.close_position(str(doc["position_id"]), data)
        return str(doc["position_id"])

    async def list_positions(
        self, filters: dict[str, Any], limit: int
    ) -> list[dict[str, Any]]:
        cursor = (
            self._collection("positions")
            .find(filters)
            .sort("entry_time", DESCENDING)
            .limit(limit)
        )
        rows = await cursor.to_list(length=limit)
        return [self._public(row) for row in rows]

    async def get_daily_pnl(self, date: str) -> dict[str, Any] | None:
        doc = await self._collection("daily_pnl").find_one({"date": date})
        return self._public(doc) if doc else None

    async def put_daily_pnl(self, date: str, data: dict[str, Any]) -> dict[str, Any]:
        query, update = await self._update("daily_pnl", {"date": date}, data)
        collection = self._collection("daily_pnl")
        # petrosa-data-manager#984: the version guard in `query` makes an upsert insert a second row for the
        # date when a newer write already exists. Update first; insert only when the date has no row.
        result = await collection.update_one(query, update)
        if not result.matched_count:
            if await collection.find_one({"date": date}):
                raise TradingStateConflictError("newer trading state write; retry")
            try:
                # Guarded on insert too: a row that appears after the find_one above is not matched when it is
                # newer, so the upsert hits the unique date_1 index instead of overwriting it.
                await collection.update_one(query, update, upsert=True)
            except DuplicateKeyError as exc:
                # Another writer inserted first: apply our write only if the guard allows it, never blindly.
                retry = await collection.update_one(query, update)
                if not retry.matched_count:
                    raise TradingStateConflictError(
                        "newer trading state write; retry"
                    ) from exc
        return (await self.get_daily_pnl(date)) or {"date": date, **data}

    async def pending_copies(self, table: str, limit: int) -> list[dict[str, Any]]:
        now = datetime.now(UTC)
        rows: list[dict[str, Any]] = await (
            self._collection(table)
            .find(
                {
                    "_mysql_copy_pending": True,
                    "_mysql_copy_quarantined": {"$ne": True},
                    "$or": [
                        {"_mysql_copy_next_attempt_at": {"$exists": False}},
                        {"_mysql_copy_next_attempt_at": {"$lte": now}},
                    ],
                }
            )
            .sort([("_mysql_copy_attempted_at", 1), ("_id", 1)])
            .limit(limit)
            .to_list(length=limit)
        )
        return rows

    async def acknowledge_copy(self, table: str, document: dict[str, Any]) -> None:
        key = "date" if table == "daily_pnl" else "position_id"
        await self._collection(table).update_one(
            {
                key: document[key],
                "_mysql_copy_version": document["_mysql_copy_version"],
            },
            {"$set": {"_mysql_copy_pending": False}},
        )

    async def pending_copy_count(self) -> int:
        return sum(
            [
                await self._collection(table).count_documents(
                    {"_mysql_copy_pending": True}
                )
                for table in ("positions", "daily_pnl")
            ]
        )

    async def pending_copy_summary(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "positions": 0,
            "daily_pnl": 0,
            "oldest_attempted_at": None,
        }
        oldest: datetime | None = None
        for table in ("positions", "daily_pnl"):
            collection = self._collection(table)
            summary[table] = await collection.count_documents(
                {"_mysql_copy_pending": True}
            )
            row = await collection.find_one(
                {"_mysql_copy_pending": True},
                {"_mysql_copy_attempted_at": 1},
                sort=[("_mysql_copy_attempted_at", 1), ("_id", 1)],
            )
            attempted_at = row.get("_mysql_copy_attempted_at") if row else None
            if isinstance(attempted_at, datetime) and (
                oldest is None or attempted_at < oldest
            ):
                oldest = attempted_at
        summary["oldest_attempted_at"] = oldest.isoformat() if oldest else None
        return summary

    async def defer_copy(self, table: str, document: dict[str, Any]) -> bool:
        key = "date" if table == "daily_pnl" else "position_id"
        attempts = int(document.get("_mysql_copy_attempts", 0)) + 1
        quarantined = attempts >= 5
        now = datetime.now(UTC)
        delay = 0 if attempts == 1 else min(300, 2 ** min(attempts - 1, 8))
        update: dict[str, Any] = {
            "$set": {
                "_mysql_copy_attempted_at": now,
                "_mysql_copy_next_attempt_at": now
                if quarantined
                else now + timedelta(seconds=delay),
                "_mysql_copy_quarantined": quarantined,
            },
            "$inc": {"_mysql_copy_attempts": 1},
        }
        if quarantined:
            # What release_due_quarantines compares against (#881).
            update["$set"]["_mysql_copy_quarantined_version"] = document[
                "_mysql_copy_version"
            ]
            update["$set"]["_mysql_copy_quarantined_at"] = now
        await self._collection(table).update_one(
            {
                key: document[key],
                "_mysql_copy_version": document["_mysql_copy_version"],
            },
            update,
        )
        return quarantined

    async def release_quarantine(self, table: str, document: dict[str, Any]) -> None:
        key = "date" if table == "daily_pnl" else "position_id"
        await self._collection(table).update_one(
            {
                key: document[key],
                "_mysql_copy_version": document["_mysql_copy_version"],
            },
            {
                "$set": {
                    "_mysql_copy_quarantined": False,
                    "_mysql_copy_next_attempt_at": datetime.now(UTC)
                    + timedelta(seconds=300),
                }
            },
        )

    async def release_due_quarantines(
        self,
        table: str,
        limit: int,
        *,
        cooloff_seconds: float = QUARANTINE_COOLOFF_SECONDS,
        max_releases: int = QUARANTINE_MAX_RELEASES,
    ) -> int:
        """Return up to ``limit`` quarantined copies to the pending queue (#881); the number released.

        Due: the document changed since it was quarantined (its version advanced), or the quarantine is older than the
        cool-off. A document quarantined before #881 has no record of either and is due. Each release resets the attempt
        count, so a recurring error re-quarantines after the usual bounded retries; after ``max_releases`` releases the
        document is left quarantined for good.
        """
        now = datetime.now(UTC)
        collection = self._collection(table)
        rows = await (
            collection.find(
                {
                    "_mysql_copy_quarantined": True,
                    "$and": [
                        {
                            "$or": [
                                {"_mysql_copy_releases": {"$exists": False}},
                                {"_mysql_copy_releases": {"$lt": max_releases}},
                            ]
                        },
                        {
                            "$or": [
                                {"_mysql_copy_quarantined_version": {"$exists": False}},
                                {
                                    "$expr": {
                                        "$gt": [
                                            "$_mysql_copy_version",
                                            "$_mysql_copy_quarantined_version",
                                        ]
                                    }
                                },
                                {
                                    "_mysql_copy_quarantined_at": {
                                        "$lte": now - timedelta(seconds=cooloff_seconds)
                                    }
                                },
                            ]
                        },
                    ],
                },
                {"_id": 1, "_mysql_copy_version": 1},
            )
            .sort([("_mysql_copy_attempted_at", 1), ("_id", 1)])
            .limit(limit)
            .to_list(length=limit)
        )
        released = 0
        for row in rows:
            result = await collection.update_one(
                {
                    "_id": row["_id"],
                    "_mysql_copy_quarantined": True,
                    "_mysql_copy_version": row.get("_mysql_copy_version"),
                },
                {
                    "$set": {
                        "_mysql_copy_quarantined": False,
                        "_mysql_copy_pending": True,
                        "_mysql_copy_attempts": 0,
                        "_mysql_copy_next_attempt_at": now,
                    },
                    "$inc": {"_mysql_copy_releases": 1},
                },
            )
            released += int(result.modified_count or 0)
        return released

    async def quarantined_count(self, table: str) -> int:
        """Documents currently kept out of the MySQL copy (#881 gauge)."""
        return await self._collection(table).count_documents(
            {"_mysql_copy_quarantined": True}
        )
