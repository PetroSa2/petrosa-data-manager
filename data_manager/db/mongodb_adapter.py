"""
MongoDB adapter implementation for Data Manager.

Handles time series data storage in MongoDB.
"""

import asyncio
import inspect
import logging
import re
from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017
from typing import Any

from pydantic import BaseModel

try:
    from motor import motor_asyncio
    from pymongo import ASCENDING, DESCENDING, IndexModel, ReturnDocument
    from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError

    MOTOR_AVAILABLE = True
except ImportError:
    MOTOR_AVAILABLE = False

import constants
from data_manager.db.base_adapter import BaseAdapter, DatabaseError
from data_manager.db.write_result import WriteResult
from data_manager.observability.mongo_metrics import AtlasCommandListener
from data_manager.persistence_registry import (
    NO_TTL_COLLECTIONS,
    ttl_policy_for_collection,
)

logger = logging.getLogger(__name__)

#: Collections read by the rounds overlay's live closed-entry-order ids read (#955), and the index that covers it.
OVERLAY_INDEX_COLLECTIONS = ("positions", "strategy_positions")
OVERLAY_INDEX_NAME = "status_entry_order_id"

# Matches a numeric UTC offset immediately followed by a literal "Z", e.g.
# "2026-08-24T00:00:00+00:00Z" — the malformed double-suffix case from #263.
_DOUBLE_TZ_SUFFIX_RE = re.compile(r"([+-]\d{2}:\d{2})Z$")
_SYNTHETIC_ID_COLLECTION_PREFIXES = ("klines_", "candles_")


def _normalize_iso_timestamp(ts: str) -> str:
    """
    Normalize a timestamp string into a form ``datetime.fromisoformat`` accepts.

    Handles three malformed producer shapes seen in practice (#263):
      (a) trailing literal "Z" with no numeric offset -> rewritten to "+00:00"
      (b) a numeric UTC offset with no "Z" -> passed through unchanged
      (c) a numeric UTC offset immediately followed by a literal "Z"
          (double suffix, e.g. "+00:00Z") -> the redundant "Z" is stripped
    """
    s = ts.strip()
    s = _DOUBLE_TZ_SUFFIX_RE.sub(r"\1", s)
    if s.endswith("Z"):
        s = f"{s[:-1]}+00:00"
    return s


class MongoDBAdapter(BaseAdapter):
    """
    MongoDB implementation of the BaseAdapter interface.

    Uses Motor async client for time series data operations.
    """

    def __init__(
        self,
        connection_string: str | None = None,
        *,
        database_name: str | None = None,
        **kwargs,
    ):
        """
        Initialize MongoDB adapter.

        Args:
            connection_string: MongoDB connection string
            **kwargs: Additional MongoDB client options
        """
        if not MOTOR_AVAILABLE:
            raise ImportError(
                "Motor is required for MongoDB. Install with: pip install motor"
            )

        super().__init__(connection_string, **kwargs)

        self.client = None
        self.db = None
        self.analytics_client = None
        self.analytics_db = None
        self.lease_client = None
        self.lease_db = None
        self.readiness_client = None
        self.readiness_db = None
        self.db_name = database_name or self._extract_db_name(connection_string)
        self.server_selection_timeout_ms = self.connection_params.get(
            "server_selection_timeout_ms"
        )

    def _extract_db_name(self, connection_string: str) -> str:
        """Extract database name from connection string."""
        # Format: mongodb://user:pass@host:port/dbname
        if "/" in connection_string:
            parts = connection_string.split("/")
            if len(parts) > 3:
                db_name = parts[-1].split("?")[0]  # Remove query params
                return db_name if db_name else "petrosa_data_manager"
        return "petrosa_data_manager"

    @staticmethod
    def _as_utc_datetime(value: str) -> datetime:
        """Parse a producer timestamp into a timezone-aware UTC datetime."""
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parsed = datetime.fromisoformat(_normalize_iso_timestamp(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def _min_pool_kwargs(self, size: int) -> dict[str, Any]:
        """minPoolSize only when the owner asked for warm pools (API server only)."""
        if self.connection_params.get("warm_pools"):
            return {"minPoolSize": size}
        return {}

    async def warm_pools(self, pings: int, attempt_timeout: float) -> None:
        """Open the primary and lease pool connections with concurrent pings.

        Raises on any failure or timeout, so the caller can retry.
        """
        if self.db is None or self.lease_db is None:
            raise DatabaseError("MongoDB pools are not connected")
        await asyncio.wait_for(
            asyncio.gather(
                *(self.db.command("ping") for _ in range(pings)),
                *(self.lease_db.command("ping") for _ in range(pings)),
            ),
            attempt_timeout,
        )

    def connect(self) -> None:
        """Establish connection to MongoDB."""
        try:
            timeout_ms = (
                self.server_selection_timeout_ms
                or constants.MONGODB_ANALYTICS_TIMEOUT_MS
            )
            self.client = motor_asyncio.AsyncIOMotorClient(
                self.connection_string,
                event_listeners=[AtlasCommandListener("primary")],
                tz_aware=True,
                maxPoolSize=constants.MONGODB_PRIMARY_MAX_POOL_SIZE,
                **self._min_pool_kwargs(constants.MONGODB_PRIMARY_MIN_POOL_SIZE),
                serverSelectionTimeoutMS=timeout_ms,
                connectTimeoutMS=timeout_ms,
                socketTimeoutMS=timeout_ms,
            )
            self.db = self.client[self.db_name]
            self.analytics_client = motor_asyncio.AsyncIOMotorClient(
                self.connection_string,
                event_listeners=[AtlasCommandListener("analytics")],
                tz_aware=True,
                maxPoolSize=constants.MONGODB_ANALYTICS_MAX_POOL_SIZE,
                serverSelectionTimeoutMS=timeout_ms,
                connectTimeoutMS=timeout_ms,
                socketTimeoutMS=timeout_ms,
            )
            self.analytics_db = self.analytics_client[self.db_name]
            self.lease_client = motor_asyncio.AsyncIOMotorClient(
                self.connection_string,
                event_listeners=[AtlasCommandListener("lease")],
                tz_aware=True,
                maxPoolSize=constants.MONGODB_LEASE_MAX_POOL_SIZE,
                **self._min_pool_kwargs(constants.MONGODB_LEASE_MIN_POOL_SIZE),
                serverSelectionTimeoutMS=timeout_ms,
                connectTimeoutMS=timeout_ms,
                socketTimeoutMS=timeout_ms,
            )
            self.lease_db = self.lease_client[self.db_name]
            self.readiness_client = motor_asyncio.AsyncIOMotorClient(
                self.connection_string,
                event_listeners=[AtlasCommandListener("readiness")],
                tz_aware=True,
                maxPoolSize=constants.MONGODB_READINESS_MAX_POOL_SIZE,
                serverSelectionTimeoutMS=timeout_ms,
                connectTimeoutMS=timeout_ms,
                socketTimeoutMS=timeout_ms,
            )
            self.readiness_db = self.readiness_client[self.db_name]
            self._connected = True
            logger.info(f"Connected to MongoDB database: {self.db_name}")
        except Exception as e:
            raise DatabaseError(f"Failed to connect to MongoDB: {e}") from e

    def disconnect(self) -> None:
        """Close MongoDB connection."""
        if self.client:
            self.client.close()
        if self.analytics_client:
            self.analytics_client.close()
            self.analytics_client = None
            self.analytics_db = None
        if self.lease_client:
            self.lease_client.close()
            self.lease_client = None
            self.lease_db = None
        if self.readiness_client:
            self.readiness_client.close()
            self.readiness_client = None
            self.readiness_db = None
        self._connected = False
        logger.info("Disconnected from MongoDB")

    async def write(
        self, model_instances: list[BaseModel], collection: str
    ) -> WriteResult:
        """Write model instances to MongoDB collection."""
        if not self._connected:
            raise DatabaseError("Not connected to database")

        if not model_instances:
            return WriteResult()

        try:
            coll = self.db[collection]

            # Convert models to dictionaries
            documents = []
            for instance in model_instances:
                doc = instance.model_dump()
                if collection.startswith("analytics_"):
                    computed_at = doc.get("metadata", {}).get("computed_at")
                    if computed_at is not None:
                        doc["timestamp"] = computed_at
                if collection == "strategy_positions":
                    doc["_updated_at"] = datetime.now(UTC)
                if "timestamp" in doc and isinstance(doc["timestamp"], str):
                    ts = doc["timestamp"]
                    try:
                        ts = self._as_utc_datetime(ts)
                    except ValueError:
                        # Handle malformed producer timestamps (#263): bare
                        # "Z" suffix, or a numeric UTC offset with a
                        # redundant trailing "Z" (e.g. "+00:00Z").
                        logger.warning(
                            "Rejected malformed timestamp %r for collection %s",
                            doc["timestamp"],
                            collection,
                        )
                        raise ValueError(
                            f"invalid timestamp for MongoDB collection {collection}"
                        ) from None
                    doc["timestamp"] = ts

                ttl_policy = ttl_policy_for_collection(collection)
                if ttl_policy and ttl_policy.field == "_ttl_inserted_at":
                    doc.setdefault("_ttl_inserted_at", datetime.now(UTC))

                # Candles are one-row-per-symbol/timestamp. Signals carry their
                # own unique identity and must not use millisecond timestamps.
                if collection == "signals" and doc.get("signal_id"):
                    doc["_id"] = doc["signal_id"]
                elif collection.startswith(_SYNTHETIC_ID_COLLECTION_PREFIXES) and {
                    "symbol",
                    "timestamp",
                }.issubset(doc):
                    ts = doc["timestamp"]
                    timestamp_ms = int(ts.timestamp() * 1000)
                    doc["_id"] = f"{doc['symbol']}_{timestamp_ms}"

                # Convert Decimal to float for MongoDB compatibility
                doc = self._prepare_for_bson(doc)
                documents.append(doc)

            # Insert with ordered=False to continue on duplicates
            try:
                result = await coll.insert_many(documents, ordered=False)
                return WriteResult(inserted=len(result.inserted_ids))
            except BulkWriteError as e:
                details = e.details or {}
                write_errors = details.get("writeErrors", [])
                duplicates = sum(error.get("code") == 11000 for error in write_errors)
                failed = len(write_errors) - duplicates
                inserted = int(details.get("nInserted", 0))
                if failed:
                    logger.error(
                        "MongoDB bulk write had non-duplicate failures for %s: %s",
                        collection,
                        [error for error in write_errors if error.get("code") != 11000],
                    )
                return WriteResult(inserted, duplicates, failed)
            except DuplicateKeyError as e:
                details = e.details or {}
                return WriteResult(
                    inserted=int(details.get("nInserted", 0)), duplicates=1
                )

        except PyMongoError as e:
            # Check if this is a duplicate key error wrapped in another exception
            if "duplicate key error" in str(e).lower():
                # Duplicates are expected - no need to log
                return WriteResult(0, duplicates=1)
            # Only raise for actual errors, not duplicates
            logger.warning(f"MongoDB write error for {collection}: {e}")
            raise DatabaseError(f"Failed to write to MongoDB {collection}: {e}") from e

    def write_batch(
        self, model_instances: list[BaseModel], collection: str, batch_size: int = 1000
    ) -> int:
        """Write model instances in batches (not implemented for async)."""
        # For MongoDB adapter, call write directly since it's async
        # Batching will be handled at a higher level
        raise NotImplementedError(
            "Use write() method directly for MongoDB. Batching should be done at caller level."
        )

    async def update(
        self, collection: str, filter_dict: dict[str, Any], data: dict[str, Any]
    ) -> int:
        """Update existing documents matching ``filter_dict`` with ``data``.

        Companion to :class:`MySQLAdapter`'s ``update()`` — required so
        ``PUT /api/v1/{database}/{collection}`` (``generic.py::update_records``)
        actually persists changes to existing MongoDB documents instead of only
        mutating an in-memory copy that is discarded (petrosa-data-manager#262).

        Args:
            collection: Collection name.
            filter_dict: Equality conditions identifying documents to update.
            data: Field values to set via ``$set``.

        Returns:
            Number of documents modified.

        Raises:
            DatabaseError: If not connected, if ``filter_dict`` is empty
                (refuses to run an unconditional update-all), if
                ``filter_dict`` contains a MongoDB query operator (any key
                starting with ``$`` or any value that is itself a dict —
                e.g. ``{"$gte": 5}``), or if the update fails.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        if not filter_dict:
            raise DatabaseError(
                "update() refused: empty filter would update every document "
                f"in {collection}"
            )

        # `filter_dict` originates from the PUT request body's `filter` field
        # (generic.py::UpdateRequest), the same object used to compute
        # `matching_records` via the equality-only, in-memory `_apply_filter`.
        # Passed unguarded, MongoDB would interpret operator keys/values
        # ("$where", "$expr", {"$gte": ...}, ...) as query operators instead
        # of literal equality — silently updating far more documents than the
        # equality match implied elsewhere in the route. Enforce the same
        # equality-only semantics here so `matching_records` and the actual
        # persisted update never diverge (petrosa-data-manager#262 review).
        for key, value in filter_dict.items():
            if key.startswith("$") or isinstance(value, dict):
                raise DatabaseError(
                    "update() refused: filter must be a flat equality match, "
                    f"got operator-like entry {key!r}: {value!r}"
                )

        if not data:
            return 0

        try:
            coll = self.db[collection]
            update_data = self._prepare_for_bson(dict(data))
            if collection == "strategy_positions":
                update_data["_updated_at"] = datetime.now(UTC)
            result = await coll.update_many(filter_dict, {"$set": update_data})
            return int(result.modified_count)
        except PyMongoError as e:
            raise DatabaseError(f"Failed to update {collection}: {e}") from e

    async def upsert_one(
        self, collection: str, filter_dict: dict[str, Any], data: dict[str, Any]
    ) -> dict[str, Any]:
        """Atomically update the one document matching ``filter_dict``, or insert it.

        One ``update_one(..., upsert=True)``, so there is no read-then-write
        window (data-manager#378). ``created_at`` is stamped with
        ``$setOnInsert`` only when ``data`` has none: naming a path in both
        ``$set`` and ``$setOnInsert`` is a MongoDB conflict error.

        Concurrent upserts are race-free only when the filter fields have a
        unique index. The losing insert then fails with a duplicate-key error
        and is retried once, which updates the winner's document.

        Returns ``{"matched", "modified", "upserted_id"}``.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")
        query = self._build_equality_query(filter_dict)
        if not query:
            raise DatabaseError("upsert_one() refused: empty filter")
        set_data = self._prepare_for_bson(dict(data))
        if collection == "strategy_positions":
            set_data["_updated_at"] = datetime.now(UTC)
        update: dict[str, Any] = {"$set": set_data}
        if "created_at" not in set_data:
            update["$setOnInsert"] = {"created_at": datetime.now(UTC)}
        coll = self.db[collection]
        try:
            try:
                result = await coll.update_one(query, update, upsert=True)
            except DuplicateKeyError:
                result = await coll.update_one(query, update, upsert=True)
        except PyMongoError as e:
            raise DatabaseError(f"Failed to upsert {collection}: {e}") from e
        return {
            "matched": int(result.matched_count),
            "modified": int(result.modified_count),
            "upserted_id": (
                str(result.upserted_id) if result.upserted_id is not None else None
            ),
        }

    async def find_one_and_update(
        self,
        collection: str,
        filter_dict: dict[str, Any],
        set_data: dict[str, Any],
        *,
        upsert: bool = False,
    ) -> dict[str, Any] | None:
        """Equality compare-and-set: ``$set`` ``set_data`` if a document matches.

        One ``findOneAndUpdate`` returning the document after the update
        (``_id`` removed), or ``None`` when nothing matched. With ``upsert``, a
        duplicate-key error means a document with the same unique key exists
        but does not hold the expected values: that is a CAS conflict, so it
        also returns ``None`` (the lease API treats it the same way).
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")
        query = self._build_equality_query(filter_dict)
        if not query:
            raise DatabaseError("find_one_and_update() refused: empty filter")
        try:
            update_values = self._prepare_for_bson(dict(set_data))
            if collection == "strategy_positions":
                update_values["_updated_at"] = datetime.now(UTC)
            document = await self.db[collection].find_one_and_update(
                query,
                {"$set": update_values},
                upsert=upsert,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError as e:
            if upsert:
                return None
            raise DatabaseError(f"Failed to compare-and-set {collection}: {e}") from e
        except PyMongoError as e:
            raise DatabaseError(f"Failed to compare-and-set {collection}: {e}") from e
        if document:
            document.pop("_id", None)
        return document

    async def delete_many(self, collection: str, filter_dict: dict[str, Any]) -> int:
        """Delete every document matching a flat equality filter; return the count.

        An empty filter is refused: this never deletes a whole collection.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")
        query = self._build_equality_query(filter_dict)
        if not query:
            raise DatabaseError("delete_many() refused: empty filter")
        try:
            return int((await self.db[collection].delete_many(query)).deleted_count)
        except PyMongoError as e:
            raise DatabaseError(f"Failed to delete from {collection}: {e}") from e

    async def query_range(
        self,
        collection: str,
        start: datetime,
        end: datetime,
        symbol: str | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
        descending: bool = False,
    ) -> list[dict[str, Any]]:
        """Query records within time range.

        ``limit``/``offset``/``descending`` push the row cap and sort
        direction down to the cursor (petrosa-data-manager#331) instead of
        the caller fetching the full range and slicing it in Python. When
        ``limit`` is ``None`` the full range is returned, preserving the
        original behaviour for callers that still need every row (e.g. the
        cutover fallback path, analytics calculators).
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            coll = self.db[collection]

            query = {"timestamp": {"$gte": start, "$lt": end}}
            if symbol:
                query["symbol"] = symbol

            sort_direction = DESCENDING if descending else ASCENDING
            cursor = coll.find(query).sort("timestamp", sort_direction)
            if limit is not None:
                cursor = cursor.skip(offset).limit(limit)
            documents = await cursor.to_list(length=limit)

            # Remove _id from results
            for doc in documents:
                doc.pop("_id", None)

            return documents

        except PyMongoError as e:
            raise DatabaseError(f"Failed to query range from {collection}: {e}") from e

    async def query_latest(
        self, collection: str, symbol: str | None = None, limit: int = 1
    ) -> list[dict[str, Any]]:
        """Query most recent records."""
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            coll = self.db[collection]

            query = {}
            if symbol:
                query["symbol"] = symbol

            cursor = (
                coll.find(query)
                .sort(
                    [
                        ("timestamp", -1),
                        ("metadata.computed_at", -1),
                        ("_id", -1),
                    ]
                )
                .limit(limit)
            )
            documents = await cursor.to_list(length=limit)

            # Remove _id from results
            for doc in documents:
                doc.pop("_id", None)

            return documents

        except PyMongoError as e:
            raise DatabaseError(f"Failed to query latest from {collection}: {e}") from e

    async def find_filtered(
        self,
        collection: str,
        *,
        filters: dict[str, Any] | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 100,
        sort_field: str = "timestamp",
        sort_order: int = -1,
    ) -> list[dict[str, Any]]:
        """Query a collection with a composable equality + time-window filter.

        The cross-service audit-trail surface (#605 P4.5) needs to filter
        ``cio_decisions`` by arbitrary indexed fields (``strategy_id``,
        ``action``, ``decision_id``) without bolting more named parameters
        onto :meth:`query_latest`. ``filters`` accepts ``{column: value}``
        pairs and is composed with the optional ``[start, end)``
        time-window via Mongo's ``$gte`` / ``$lt`` operators.

        Args:
            collection: target collection name.
            filters: equality filters as ``{field: value}``; ``None``
                values are skipped so callers can pass through optional
                request params without branching.
            start: inclusive lower bound on ``sort_field`` (typically
                ``timestamp``).
            end: exclusive upper bound on ``sort_field``.
            limit: hard cap on returned documents (caller enforces sanity).
            sort_field: field to sort + window on (defaults to ``timestamp``).
            sort_order: 1 (ASC) or -1 (DESC, default — newest first).
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            coll = self.db[collection]

            query: dict[str, Any] = {}
            if filters:
                for field, value in filters.items():
                    if value is None:
                        continue
                    query[field] = value
            if start is not None or end is not None:
                window: dict[str, Any] = {}
                if start is not None:
                    window["$gte"] = start
                if end is not None:
                    window["$lt"] = end
                if window:
                    query[sort_field] = window

            cursor = coll.find(query).sort(sort_field, sort_order).limit(limit)
            documents = await cursor.to_list(length=limit)

            for doc in documents:
                doc.pop("_id", None)

            return documents

        except PyMongoError as e:
            raise DatabaseError(
                f"Failed to query {collection} with filters: {e}"
            ) from e

    @staticmethod
    def _build_equality_query(filter_dict: dict[str, Any] | None) -> dict[str, Any]:
        """Validate and pass through a flat equality filter.

        Refuses raw MongoDB query operators (keys starting with ``$``, or any
        dict-valued entry implying an operator like ``{"$gte": 5}``) — mirrors
        the same guard already applied in :meth:`update`. The generic query
        API's ``filter`` query param (petrosa-data-manager#282) is reachable
        without authentication; accepting raw Mongo operators here would let a
        caller run arbitrary ``$where``/``$expr`` queries against production
        data instead of the flat equality semantics the route has always
        documented and the in-memory ``_apply_filter`` helper enforced.
        """
        if not filter_dict:
            return {}
        query: dict[str, Any] = {}
        for key, value in filter_dict.items():
            if key.startswith("$") or isinstance(value, dict):
                raise DatabaseError(
                    "filter must be a flat equality match, "
                    f"got operator-like entry {key!r}: {value!r}"
                )
            query[key] = value
        return query

    async def find_paginated(
        self,
        collection: str,
        *,
        filter_dict: dict[str, Any] | None = None,
        sort_list: list[tuple[str, int]] | None = None,
        limit: int = 100,
        offset: int = 0,
        start: datetime | None = None,
        end: datetime | None = None,
        cursor: dict[str, Any] | None = None,
        include_cursor: bool = False,
        unique_sort: bool = False,
    ) -> (
        tuple[list[dict[str, Any]], int]
        | tuple[list[dict[str, Any]], int, dict[str, Any] | None]
    ):
        """Query a collection with filter/sort/limit/offset pushed to the driver.

        Resolves petrosa-data-manager#282: the generic query API previously
        loaded the entire collection into memory via ``query_range(start=
        datetime.min, end=datetime.max)`` and then filtered/sorted/paginated
        in Python — response time scaled with collection size instead of
        ``limit``, making ``klines_5m`` (68k+ docs) effectively unqueryable.
        Here ``filter``/``sort``/``limit``/``offset`` are all executed by
        MongoDB itself (``find().sort().skip().limit()``), and ``total`` comes
        from ``count_documents()`` rather than ``len(records)``.

        Args:
            collection: Collection name.
            filter_dict: Flat equality filter (``{field: value}``); operator
                keys/values are refused, see :meth:`_build_equality_query`.
            sort_list: Ordered ``[(field, direction), ...]`` pairs, direction
                is ``1`` (ascending) or ``-1`` (descending). First entry is
                the primary sort key, matching pymongo's ``cursor.sort()``
                semantics and the previous in-memory ``_apply_sort`` behavior.
            limit: Max documents to return.
            offset: Documents to skip before collecting ``limit``.
            cursor: Keyset cursor from a previous page; implies ``unique_sort``.
            include_cursor: Return ``(documents, total, next_cursor_data)``.
            unique_sort: Opt in to keyset pagination: ``_id`` is appended to
                the sort as a tiebreaker and one extra document is fetched to
                detect a next page. Off by default, so a plain sorted request
                uses exactly the caller's sort spec and ``limit`` (index-backed
                sorts such as ``{"close_time": -1}`` stay index-backed).

        Returns:
            ``(documents, total_count)`` — ``total_count`` reflects the full
            filtered set, not just the page returned.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        query = self._build_equality_query(filter_dict)
        if start is not None or end is not None:
            timestamp_filter: dict[str, datetime] = {}
            if start is not None:
                timestamp_filter["$gte"] = start
            if end is not None:
                timestamp_filter["$lt"] = end
            query["timestamp"] = timestamp_filter
        keyset = unique_sort or (bool(cursor) and "sort" in cursor)
        effective_sort = list(sort_list or [])
        if (
            keyset
            and effective_sort
            and "_id" not in {field for field, _ in effective_sort}
        ):
            effective_sort.append(("_id", effective_sort[0][1]))
        if cursor:
            cursor_sort = [tuple(item) for item in cursor.get("sort", [])]
            cursor_values = cursor.get("values", [])
            if not cursor_sort:
                cursor_sort = [(cursor["field"], cursor["direction"])]
                cursor_values = [cursor["value"]]
            if cursor_sort != effective_sort or len(cursor_values) != len(cursor_sort):
                raise DatabaseError("cursor does not match the unique sort")
            normalized_values = []
            for (field, _), value in zip(cursor_sort, cursor_values, strict=True):
                if field == "timestamp" and isinstance(value, str):
                    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
                normalized_values.append(value)
            comparisons = []
            for index, (field, direction) in enumerate(cursor_sort):
                value = normalized_values[index]
                prefix = [
                    {name: normalized_values[pos]}
                    for pos, (name, _) in enumerate(cursor_sort[:index])
                ]
                boundary = {"$gt" if direction == 1 else "$lt": value}
                comparisons.append({"$and": [*prefix, {field: boundary}]})
            cursor_query = {"$or": comparisons}
            query = {"$and": [query, cursor_query]} if query else cursor_query

        try:
            coll = self.db[collection]

            total = await coll.count_documents(query)

            db_cursor = coll.find(query)
            if effective_sort:
                db_cursor = db_cursor.sort(effective_sort)
            fetch_limit = limit + 1 if keyset and effective_sort else limit
            if not cursor:
                db_cursor = db_cursor.skip(offset)
            db_cursor = db_cursor.limit(fetch_limit)
            documents = await db_cursor.to_list(length=fetch_limit)
            has_next = len(documents) > limit
            if has_next:
                documents = documents[:limit]

            next_values = (
                [documents[-1].get(field) for field, _ in effective_sort]
                if has_next and effective_sort and documents
                else None
            )
            for doc in documents:
                doc.pop("_id", None)

            next_data = None
            if keyset and has_next and effective_sort and documents:
                next_data = {
                    "sort": effective_sort,
                    "values": next_values,
                }
            result = (documents, int(total), next_data)
            return result if include_cursor else result[:2]

        except PyMongoError as e:
            raise DatabaseError(
                f"Failed to query {collection} with pagination: {e}"
            ) from e

    async def get_record_count(
        self,
        collection: str,
        start: datetime | None = None,
        end: datetime | None = None,
        symbol: str | None = None,
        max_count: int | None = None,
    ) -> int:
        """Get count of records matching criteria."""
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            coll = self.db[collection]

            query = {}
            if start or end:
                query["timestamp"] = {}
                if start:
                    query["timestamp"]["$gte"] = start
                if end:
                    query["timestamp"]["$lt"] = end
            if symbol:
                query["symbol"] = symbol

            # count_documents(limit=None) becomes {"$limit": null}, which Mongo
            # rejects -- only cap the count when a positive max_count is given.
            count_kwargs = {}
            if max_count is not None and max_count > 0:
                count_kwargs["limit"] = max_count
            count = await coll.count_documents(query, **count_kwargs)
            return count

        except PyMongoError as e:
            raise DatabaseError(f"Failed to count records in {collection}: {e}") from e

    @staticmethod
    async def _merge_duplicate_daily_pnl(coll: Any) -> int:
        """Keep one row per date so the unique `date_1` index can be built (petrosa-data-manager#984).

        The row with the highest copy version (then newest updated_at, then _id) is the latest write and
        stays. Each other row is copied to `daily_pnl_duplicates_backup` before it is deleted, and a
        differing daily_pnl value is logged as a warning with both values. Returns rows removed.
        """
        backup = coll.database["daily_pnl_duplicates_backup"]
        removed = 0
        groups = await coll.aggregate(
            [
                {"$group": {"_id": "$date", "n": {"$sum": 1}}},
                {"$match": {"n": {"$gt": 1}}},
            ]
        ).to_list(length=None)
        for group in groups:
            rows = await coll.find({"date": group["_id"]}).to_list(length=None)
            rows.sort(
                key=lambda r: (
                    r.get("_mysql_copy_version") or 0,
                    str(r.get("updated_at") or ""),
                    str(r["_id"]),
                )
            )
            keep, extras = rows[-1], rows[:-1]
            for extra in extras:
                if extra.get("daily_pnl") != keep.get("daily_pnl"):
                    logger.warning(
                        "daily_pnl_duplicate_value_mismatch date=%s kept=%s removed=%s",
                        group["_id"],
                        keep.get("daily_pnl"),
                        extra.get("daily_pnl"),
                    )
                # The copy carries its own TTL stamp (the daily_pnl row has none).
                await backup.replace_one(
                    {"_id": extra["_id"]},
                    {**extra, "_ttl_inserted_at": datetime.now(UTC)},
                    upsert=True,
                )
                await coll.delete_one({"_id": extra["_id"]})
                removed += 1
        return removed

    async def ensure_indexes(
        self, collection: str, *, database: Any | None = None
    ) -> None:
        """Ensure indexes exist for collection."""
        if not self._connected:
            raise DatabaseError("Not connected to database")

        # petrosa-data-manager#923: the PyMongoError handler below reads these. Bind them before the
        # try, so an error in index_information() reaches the TTL fallback instead of an
        # UnboundLocalError that skipped the rest of startup's index/TTL coverage.
        ttl_policy = ttl_policy_for_collection(collection)
        existing_ttl = False
        coll = None
        try:
            target_database = (
                database
                if database is not None
                else (
                    self.lease_db
                    if collection == "service_leases" and self.lease_db is not None
                    else self.db
                )
            )
            coll = target_database[collection]

            # Create indexes based on collection type
            if collection == "schemas":
                # Schema registry specific indexes
                indexes = [
                    IndexModel([("name", ASCENDING)]),
                    IndexModel([("version", ASCENDING)]),
                    IndexModel([("status", ASCENDING)]),
                    IndexModel(
                        [("name", ASCENDING), ("version", ASCENDING)], unique=True
                    ),
                    IndexModel([("created_at", ASCENDING)]),
                ]
            elif collection == "intents":
                # Cross-service identifier contract (P0.2a): `intents` collection
                # decision_id is sparse — publishers may emit before CIO assigns one.
                indexes = [
                    IndexModel([("intent_id", ASCENDING)], unique=True),
                    IndexModel([("strategy_id", ASCENDING)]),
                    IndexModel([("decision_id", ASCENDING)], sparse=True),
                    IndexModel([("timestamp", ASCENDING)]),
                    # TTL self-heal (data-manager#244). A dedicated index name on the
                    # subscriber-set `received_at` datetime — NOT `timestamp` (which
                    # the line above manages as a plain index, so reusing it caused
                    # the IndexOptionsConflict that silently dropped the TTL in
                    # k8s#820/#884 and triggered three Atlas M0 quota P0s). Recreating
                    # it here on every startup means the collection self-heals even if
                    # an operator drops the index. `received_at` is always a real BSON
                    # Date (default_factory=datetime.now(UTC)), so TTL purging works.
                    IndexModel(
                        [("received_at", ASCENDING)],
                        expireAfterSeconds=constants.INTENTS_TTL_SECONDS,
                        name="received_at_ttl_1d",
                    ),
                ]
            elif collection == "positions":
                indexes = [
                    IndexModel([("position_id", ASCENDING)], unique=True),
                    IndexModel([("status", ASCENDING), ("symbol", ASCENDING)]),
                    IndexModel([("strategy_id", ASCENDING), ("status", ASCENDING)]),
                    IndexModel([("entry_time", DESCENDING)]),
                    IndexModel(
                        [
                            ("_mysql_copy_pending", ASCENDING),
                            ("_mysql_copy_attempted_at", ASCENDING),
                            ("_id", ASCENDING),
                        ],
                        name="trading_state_mysql_pending",
                    ),
                ]
            elif collection == "strategy_positions":
                indexes = [
                    IndexModel([("timestamp", ASCENDING)]),
                    IndexModel([("symbol", ASCENDING), ("timestamp", ASCENDING)]),
                    IndexModel([("_updated_at", ASCENDING)], name="updated_at_asc"),
                ]
            elif collection == "daily_pnl":
                await self._merge_duplicate_daily_pnl(coll)
                indexes = [
                    IndexModel([("date", ASCENDING)], unique=True),
                    IndexModel(
                        [
                            ("_mysql_copy_pending", ASCENDING),
                            ("_mysql_copy_attempted_at", ASCENDING),
                            ("_id", ASCENDING),
                        ],
                        name="trading_state_mysql_pending",
                    ),
                ]
            elif collection == "strategy_configs_global":
                indexes = [IndexModel([("strategy_id", ASCENDING)], unique=True)]
            elif collection == "strategy_configs_symbol":
                indexes = [
                    IndexModel(
                        [
                            ("strategy_id", ASCENDING),
                            ("symbol", ASCENDING),
                            ("side", ASCENDING),
                        ],
                        unique=True,
                    )
                ]
            elif collection == "strategy_config_audit":
                indexes = [
                    IndexModel([("strategy_id", ASCENDING), ("changed_at", DESCENDING)])
                ]
            elif collection == "strategy_lifecycle_events":
                indexes = [
                    IndexModel(
                        [("strategy_id", ASCENDING), ("transitioned_at", DESCENDING)],
                        name="strategy_id_transitioned_at",
                    )
                ]
            elif collection == "strategy_lifecycle_states":
                indexes = [
                    IndexModel(
                        [("strategy_id", ASCENDING), ("timestamp", DESCENDING)],
                        name="strategy_id_timestamp_desc",
                    )
                ]
            elif collection == "performance_snapshots":
                indexes = [
                    IndexModel([("strategy_id", ASCENDING)], unique=True),
                ]
            elif collection == "cio_auto_resume_registry":
                indexes = [IndexModel([("strategy_id", ASCENDING)], unique=True)]
            elif collection == "cio_gate_decisions":
                # dm#1046: idempotent upsert key; the 7-day TTL index comes from the registry.
                indexes = [IndexModel([("decision_id", ASCENDING)], unique=True)]
            elif collection == "cio_decisions":
                # Cross-service identifier contract (P0.2b): `cio_decisions` collection
                # CIO has assigned decision_id by the time it publishes onto
                # signals.trading.> — so decision_id is the unique key.
                indexes = [
                    IndexModel([("decision_id", ASCENDING)], unique=True),
                    IndexModel([("strategy_id", ASCENDING)]),
                    IndexModel([("timestamp", ASCENDING)]),
                    IndexModel([("action", ASCENDING)]),
                    # TTL self-heal (2026-09-20). Same pattern + rationale as
                    # `intents` above: a dedicated index name on the
                    # subscriber-set `received_at` datetime (always a real
                    # BSON Date — `DecisionEvent.received_at`
                    # default_factory=datetime.now(UTC)), recreated on every
                    # startup so the collection self-heals even if an
                    # operator drops the index. Unlike `signals`, this
                    # self-heal is baked in from day one — the `signals` TTL
                    # was maintenance-job-only, which is exactly why it went
                    # unapplied in prod for weeks undetected. `cio_decisions`
                    # has confirmed readers (see constants.CIO_DECISIONS_TTL_SECONDS),
                    # so this window is bounded by the `intents` join, not
                    # "no reader" like `signals`/`alerts`. MySQL
                    # `cio_decisions` (see mysql_adapter.py) is the unbounded
                    # permanent copy.
                    IndexModel(
                        [("received_at", ASCENDING)],
                        expireAfterSeconds=constants.CIO_DECISIONS_TTL_SECONDS,
                        name="received_at_ttl_1d",
                    ),
                ]
            elif collection == "execution_events":
                # Cross-service identifier contract (P0.2c): `execution_events` collection
                # The same order_id emits multiple events (placed → filled, etc.)
                # so neither order_id alone nor decision_id alone is unique;
                # uniqueness is enforced via the synthesized `_id`
                # (order_id:event_type) on insert.
                indexes = [
                    IndexModel([("decision_id", ASCENDING)]),
                    IndexModel([("order_id", ASCENDING)]),
                    IndexModel([("strategy_id", ASCENDING)]),
                    IndexModel([("event_type", ASCENDING)]),
                    IndexModel(
                        [("event_type", ASCENDING), ("timestamp", DESCENDING)],
                        name="event_type_timestamp_desc",
                    ),
                    IndexModel(
                        [
                            ("strategy_id", ASCENDING),
                            ("event_type", ASCENDING),
                            ("timestamp", DESCENDING),
                        ],
                        name="strategy_event_type_timestamp_desc",
                    ),
                ]
                if constants.HISTORIC_COPY_PROOF_ENABLED:
                    indexes.append(
                        IndexModel(
                            [("timestamp", ASCENDING)],
                            expireAfterSeconds=constants.EXECUTION_EVENTS_TTL_SECONDS,
                            name="timestamp_ttl",
                            partialFilterExpression={
                                "mysql_copied_at": {"$exists": True}
                            },
                        )
                    )
                else:
                    indexes.append(IndexModel([("timestamp", ASCENDING)]))
            elif collection == "pnl_events":
                # Cross-service identifier contract (P0.2d): `pnl_events` collection.
                # A single decision can produce many P&L events over time
                # (closed + repeated mark_to_market snapshots), so decision_id
                # alone is not unique; uniqueness is enforced via the
                # synthesized `_id` (decision_id:pnl_kind:timestamp_micros)
                # on insert.
                indexes = [
                    IndexModel([("decision_id", ASCENDING)]),
                    IndexModel([("strategy_id", ASCENDING)]),
                    IndexModel([("timestamp", ASCENDING)]),
                    # Drawdown replay reads one strategy oldest-first (dm#1142).
                    IndexModel([("strategy_id", ASCENDING), ("timestamp", ASCENDING)]),
                    IndexModel([("pnl_kind", ASCENDING)]),
                    IndexModel([("order_id", ASCENDING)], sparse=True),
                ]
            elif collection == "alerts":
                # petrosa-data-manager#271 — the `alerts` collection is a
                # write-only audit trail (alert_dispatcher._persist) with NO
                # confirmed reader; on the shared Atlas M0 (512 MB) it grows
                # unbounded (AC6 BLOCKING — TTL is mandatory). The publisher
                # `timestamp` is serialized to an ISO *string* before persist,
                # so a native TTL index on it would never expire anything. The
                # dispatcher stamps a dedicated real BSON `Date` field
                # `_ttl_inserted_at` on every doc (mirroring the `signals`
                # stamp in generic.py); this TTL index keys on that field under
                # a dedicated name so it never collides with the app-managed
                # `timestamp_1` index (the collision that broke intents in
                # data-manager#244).
                indexes = [
                    IndexModel([("timestamp", ASCENDING)]),
                    IndexModel([("symbol", ASCENDING), ("timestamp", ASCENDING)]),
                    IndexModel(
                        [("_ttl_inserted_at", ASCENDING)],
                        expireAfterSeconds=constants.ALERTS_TTL_SECONDS,
                        name="_ttl_inserted_at_ttl",
                    ),
                ]
            elif collection == "health_metrics":
                indexes = [
                    IndexModel([("symbol", ASCENDING), ("timestamp", DESCENDING)]),
                    IndexModel(
                        [("timestamp", ASCENDING)],
                        expireAfterSeconds=constants.HEALTH_METRICS_TTL_SECONDS,
                        name="timestamp_ttl",
                    ),
                ]
            elif collection == "audit_logs":
                indexes = [
                    IndexModel([("dataset_id", ASCENDING), ("timestamp", DESCENDING)]),
                    IndexModel([("timestamp", DESCENDING)]),
                    IndexModel(
                        [("timestamp", ASCENDING)],
                        expireAfterSeconds=constants.AUDIT_LOGS_TTL_SECONDS,
                        name="timestamp_ttl",
                    ),
                ]
            elif collection == "datasets":
                indexes = [IndexModel([("dataset_id", ASCENDING)], unique=True)]
            elif collection == "lineage_records":
                indexes = [
                    IndexModel([("dataset_id", ASCENDING), ("created_at", DESCENDING)])
                ]
            elif collection == "service_leases":
                indexes = [
                    IndexModel([("name", ASCENDING)], unique=True, name="name_unique"),
                    IndexModel(
                        [("expires_at", ASCENDING)],
                        expireAfterSeconds=3600,
                        name="expires_at_ttl",
                    ),
                ]
            elif collection == "pending_entries":
                indexes = [
                    IndexModel(
                        [("client_order_id", ASCENDING)],
                        unique=True,
                        name="client_order_id_unique",
                    ),
                    IndexModel([("status", ASCENDING), ("created_at", ASCENDING)]),
                ]
            elif collection == "pending_writes":
                indexes = [
                    IndexModel(
                        [("idempotency_key", ASCENDING)],
                        unique=True,
                        name="idempotency_key_unique",
                    ),
                    IndexModel(
                        [("status", ASCENDING), ("created_at", ASCENDING)],
                        name="status_created_at",
                    ),
                ]
            elif collection == "config_rate_limits":
                indexes = [
                    IndexModel([("changed_by", ASCENDING), ("timestamp", DESCENDING)]),
                ]
            elif collection == "funding_rates":
                indexes = [
                    IndexModel([("symbol", ASCENDING), ("timestamp", DESCENDING)])
                ]
            elif collection.startswith("klines_"):
                indexes = [
                    IndexModel(
                        [("symbol", ASCENDING), ("timestamp", ASCENDING)],
                        unique=True,
                        name="symbol_timestamp_unique",
                    )
                ]
            elif collection.startswith("analytics_"):
                indexes = [
                    IndexModel(
                        [
                            ("symbol", ASCENDING),
                            ("timestamp", DESCENDING),
                            ("metadata.computed_at", DESCENDING),
                        ],
                        name="latest_analytics",
                    ),
                    IndexModel(
                        [("metadata.computed_at", ASCENDING)],
                        expireAfterSeconds=constants.ANALYTICS_TTL_SECONDS,
                        name="computed_at_ttl",
                    ),
                ]
            elif collection.startswith("trades_"):
                indexes = [
                    IndexModel([("symbol", ASCENDING), ("timestamp", ASCENDING)])
                ]
                if constants.HISTORIC_COPY_PROOF_ENABLED:
                    indexes.append(
                        IndexModel(
                            [("timestamp", ASCENDING)],
                            expireAfterSeconds=constants.TRADES_TTL_SECONDS,
                            name="timestamp_ttl",
                        )
                    )
                else:
                    indexes.append(IndexModel([("timestamp", ASCENDING)]))
            else:
                # Default time-series indexes
                indexes = [
                    IndexModel([("timestamp", ASCENDING)]),
                    IndexModel([("symbol", ASCENDING), ("timestamp", ASCENDING)]),
                ]

            existing_indexes_result = coll.index_information()
            existing_indexes = (
                await existing_indexes_result
                if inspect.isawaitable(existing_indexes_result)
                else {}
            )
            if not isinstance(existing_indexes, dict):
                existing_indexes = {}
            if ttl_policy:
                ttl_key = {ttl_policy.field: ASCENDING}
                ttl_options: dict[str, Any] = {
                    "expireAfterSeconds": ttl_policy.seconds,
                    "name": (
                        "timestamp_ttl_1h"
                        if collection == "config_rate_limits"
                        else "application_ttl"
                    ),
                }
                if ttl_policy.partial_filter_expression:
                    ttl_options["partialFilterExpression"] = (
                        ttl_policy.partial_filter_expression
                    )
                existing_ttl = any(
                    dict(definition.get("key", {})) == ttl_key
                    and definition.get("expireAfterSeconds")
                    == ttl_options["expireAfterSeconds"]
                    and definition.get("partialFilterExpression", {})
                    == ttl_options.get("partialFilterExpression", {})
                    for definition in existing_indexes.values()
                )
                index_ttl = any(
                    index.document.get("key") == ttl_key
                    and index.document.get("expireAfterSeconds")
                    == ttl_options["expireAfterSeconds"]
                    and index.document.get("partialFilterExpression", {})
                    == ttl_options.get("partialFilterExpression", {})
                    for index in indexes
                )
                indexes = [
                    index
                    for index in indexes
                    if index.document.get("key") != ttl_key
                    or "expireAfterSeconds" not in index.document
                    or (
                        index_ttl
                        and not existing_ttl
                        and index.document.get("expireAfterSeconds")
                        == ttl_options["expireAfterSeconds"]
                        and index.document.get("partialFilterExpression", {})
                        == ttl_options.get("partialFilterExpression", {})
                    )
                ]
                if not existing_ttl:
                    for name, definition in existing_indexes.items():
                        definition_key = dict(definition.get("key", {}))
                        if definition_key == ttl_key or (
                            name == ttl_options["name"] and definition_key != ttl_key
                        ):
                            await coll.drop_index(name)
                if not existing_ttl and not index_ttl:
                    indexes.append(
                        IndexModel([(ttl_policy.field, ASCENDING)], **ttl_options)
                    )

            # MongoDB rejects an equivalent key pattern when the requested name
            # differs from an existing plain index. Reuse equivalent indexes so
            # legacy names cannot prevent startup from reaching TTL coverage.
            def _index_options(definition: dict[str, Any]) -> dict[str, Any]:
                return {
                    key: definition[key]
                    for key in (
                        "expireAfterSeconds",
                        "partialFilterExpression",
                        "unique",
                        "sparse",
                        "collation",
                    )
                    if key in definition
                }

            def _index_key(definition: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
                return tuple(dict(definition.get("key", {})).items())

            existing_equivalent_keys = {
                (
                    _index_key(definition),
                    repr(_index_options(definition)),
                )
                for definition in existing_indexes.values()
            }
            existing_ttl_keys = {
                _index_key(definition)
                for definition in existing_indexes.values()
                if "expireAfterSeconds" in definition
            }
            indexes = [
                index
                for index in indexes
                if (
                    _index_key(index.document),
                    repr(_index_options(index.document)),
                )
                not in existing_equivalent_keys
                and not (
                    _index_key(index.document) in existing_ttl_keys
                    and "expireAfterSeconds" not in index.document
                )
            ]

            if collection.startswith("klines_"):
                await coll.create_index(
                    [("symbol", ASCENDING), ("timestamp", ASCENDING)],
                    unique=True,
                    name="symbol_timestamp_unique",
                )
                if ttl_policy and not existing_ttl:
                    ttl_options = {
                        "expireAfterSeconds": ttl_policy.seconds,
                        "name": "application_ttl",
                    }
                    await coll.create_index(
                        [(ttl_policy.field, ASCENDING)], **ttl_options
                    )
            else:
                if indexes:
                    await coll.create_indexes(indexes)
            logger.info(
                f"Indexes created/verified for MongoDB collection: {collection}"
            )

        except PyMongoError as e:
            logger.warning(f"Failed to ensure indexes for {collection}: {e}")
            if ttl_policy and not existing_ttl and coll is not None:
                ttl_options = {
                    "expireAfterSeconds": ttl_policy.seconds,
                    "name": (
                        "timestamp_ttl_1h"
                        if collection == "config_rate_limits"
                        else "application_ttl"
                    ),
                }
                if ttl_policy.partial_filter_expression:
                    ttl_options["partialFilterExpression"] = (
                        ttl_policy.partial_filter_expression
                    )
                try:
                    await coll.create_index(
                        [(ttl_policy.field, ASCENDING)], **ttl_options
                    )
                except PyMongoError as ttl_error:
                    logger.warning(
                        "Failed to ensure TTL index for %s after index batch failure: %s",
                        collection,
                        ttl_error,
                    )
        finally:
            await self._ensure_overlay_index(collection, coll)

    async def _ensure_overlay_index(self, collection: str, coll: Any) -> None:
        """Ensure the index behind the live closed-entry-order read (#955), on its own.

        It is not part of the batch above: a failing sibling index must not skip it. A failure is an ERROR with the
        index name and never raises, so startup goes on (the read is then only slower).
        """
        if collection not in OVERLAY_INDEX_COLLECTIONS or coll is None:
            return
        try:
            await coll.create_index(
                [("status", ASCENDING), ("entry_order_id", ASCENDING)],
                name=OVERLAY_INDEX_NAME,
            )
        except Exception as exc:
            logger.error(
                "Failed to ensure index %s on %s: %s: %s",
                OVERLAY_INDEX_NAME,
                collection,
                type(exc).__name__,
                exc,
            )

    async def delete_range(
        self,
        collection: str,
        start: datetime,
        end: datetime,
        symbol: str | None = None,
    ) -> int:
        """Delete records within time range."""
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            coll = self.db[collection]

            query = {"timestamp": {"$gte": start, "$lt": end}}
            if symbol:
                query["symbol"] = symbol

            result = await coll.delete_many(query)
            return result.deleted_count

        except PyMongoError as e:
            raise DatabaseError(f"Failed to delete from {collection}: {e}") from e

    async def list_collections(self) -> list[str]:
        """List all collections in database."""
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            collections = await self.db.list_collection_names()
            return collections
        except PyMongoError as e:
            raise DatabaseError(f"Failed to list collections: {e}") from e

    async def ensure_ttl_coverage(self) -> None:
        """Ensure and verify TTL coverage for every live application collection."""
        system_databases = {"admin", "config", "local"}
        unregistered: list[str] = []
        for database_name in await self.client.list_database_names():
            if database_name in system_databases:
                continue
            database = self.client[database_name]
            for collection in await database.list_collection_names():
                policy = ttl_policy_for_collection(collection)
                if policy is None and collection in NO_TTL_COLLECTIONS:
                    continue  # registered on purpose without TTL (dm#1056)
                if policy is None:
                    # Heal the rest first, then raise below so the component stays
                    # down and the retry continues (#989).
                    unregistered.append(f"{database_name}.{collection}")
                    logger.error(
                        "MongoDB collection %s.%s has no registered TTL policy; skipped",
                        database_name,
                        collection,
                    )
                    continue
                await self.ensure_indexes(collection, database=database)
                index_information = await database[collection].index_information()
                if not any(
                    dict(definition.get("key", {})) == {policy.field: ASCENDING}
                    and definition.get("expireAfterSeconds") == policy.seconds
                    and definition.get("partialFilterExpression", {})
                    == (policy.partial_filter_expression or {})
                    for definition in index_information.values()
                ):
                    raise DatabaseError(
                        f"MongoDB collection {database_name}.{collection} "
                        "has no verified TTL index"
                    )
        if unregistered:
            raise DatabaseError(
                "MongoDB collections have no registered TTL policy: "
                + ", ".join(unregistered)
            )

    # -------------------------------------------------------------------------
    # Read-only introspection helpers (petrosa_k8s#794 storage-inventory audit)
    #
    # These methods issue ONLY MongoDB read commands (listDatabases, dbStats,
    # collStats, list_collections with filter, find_one). They never write,
    # update, drop, or otherwise mutate the cluster — and they accept an
    # explicit `db_name` so the storage-inventory audit can iterate every
    # database returned by `listDatabases`, not just the connected default.
    # -------------------------------------------------------------------------

    async def list_databases(self) -> list[dict[str, Any]]:
        """Return every database the client can see via ``listDatabases``.

        Includes ``local``/``admin``/``config`` system DBs because the audit
        cares about oplog and system-DB storage too. Each entry has at least
        ``name``, ``sizeOnDisk``, ``empty``.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            cursor = await self.client.list_databases()
            return await cursor.to_list(length=None)
        except PyMongoError as e:
            raise DatabaseError(f"Failed to list databases: {e}") from e

    async def db_stats(self, db_name: str) -> dict[str, Any]:
        """Return ``dbStats`` for ``db_name``.

        The verdict figure for Atlas-quota attribution is ``storageSize``
        (compressed on-disk), NOT ``dataSize`` (logical). Both are returned
        so callers can report each explicitly.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            stats = await self.client[db_name].command("dbStats")
            return dict(stats)
        except PyMongoError as e:
            raise DatabaseError(f"Failed to fetch dbStats for {db_name}: {e}") from e

    async def coll_stats(self, db_name: str, collection: str) -> dict[str, Any]:
        """Return ``collStats`` for one collection.

        Falls back to a ``$collStats`` aggregation if the legacy ``collStats``
        command is restricted by Atlas role — the aggregation surface has
        broader cluster-monitor reach.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        target_db = self.client[db_name]
        try:
            stats = await target_db.command("collStats", collection)
            return dict(stats)
        except PyMongoError as exc:
            try:
                cursor = target_db[collection].aggregate(
                    [{"$collStats": {"storageStats": {}}}]
                )
                docs = await cursor.to_list(length=1)
                if docs:
                    storage = dict(docs[0].get("storageStats", {}))
                    storage["_via_aggregation"] = True
                    return storage
            except PyMongoError:
                pass
            raise DatabaseError(
                f"Failed to fetch collStats for {db_name}.{collection}: {exc}"
            ) from exc

    async def is_timeseries(self, db_name: str, collection: str) -> bool:
        """Return True when ``collection`` is a MongoDB time-series collection.

        Time-series collections store their actual bytes in a hidden backing
        ``system.buckets.<name>``; the audit must size BOTH the logical name
        and the backing bucket or it under/over-counts ``klines_*``.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            target_db = self.client[db_name]
            cursor = target_db.list_collections(filter={"name": collection})
            if inspect.isawaitable(cursor):
                cursor = await cursor
            spec = await cursor.to_list(length=1)
        except PyMongoError as exc:
            raise DatabaseError(
                f"Failed to read collection spec for {db_name}.{collection}: {exc}"
            ) from exc

        if not spec:
            return False
        info = spec[0]
        if info.get("type") == "timeseries":
            return True
        options = info.get("options") or {}
        return "timeseries" in options

    async def oplog_size(self) -> dict[str, Any]:
        """Return ``collStats`` for ``local.oplog.rs`` (capped; invisible to the app)."""
        if not self._connected:
            raise DatabaseError("Not connected to database")
        return await self.coll_stats("local", "oplog.rs")

    async def newest_doc_age(self, db_name: str, collection: str) -> datetime | None:
        """Best-effort newest-document timestamp across common time fields.

        Tries ``timestamp``, ``time``, ``open_time``, ``created_at``, ``_id``
        in order; returns the first hit or ``None`` if the collection is
        empty / has no recognized time field.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        candidate_fields = ("timestamp", "time", "open_time", "created_at", "_id")
        coll = self.client[db_name][collection]
        for field in candidate_fields:
            try:
                doc = await coll.find_one(sort=[(field, -1)])
            except PyMongoError:
                continue
            if not doc:
                return None
            value = doc.get(field)
            if isinstance(value, datetime):
                return value
            if field == "_id" and value is not None:
                generation = getattr(value, "generation_time", None)
                if isinstance(generation, datetime):
                    return generation
        return None

    @staticmethod
    def _prepare_for_bson(doc: dict) -> dict:
        """
        Recursively convert Decimal objects to float and ensure keys are strings.

        MongoDB Motor doesn't support Decimal type, and BSON requires string keys.
        """
        from decimal import Decimal

        def prepare(value: Any) -> Any:
            if isinstance(value, Decimal):
                return float(value)
            if isinstance(value, dict):
                result: dict[str, Any] = {}
                for key, item in value.items():
                    str_key = str(key)
                    if str_key in result:
                        logger.warning(
                            "Key collision detected during BSON preparation: '%s' "
                            "already exists in document. Data may be overwritten.",
                            str_key,
                        )
                    result[str_key] = prepare(item)
                return result
            if isinstance(value, list | tuple):
                return [prepare(item) for item in value]
            return value

        return prepare(doc)

    # -------------------------------------------------------------------------
    # Configuration Management Methods
    # -------------------------------------------------------------------------

    async def get_app_config(self) -> dict | None:
        """
        Get application configuration.

        Returns:
            Configuration document or None if not found
        """
        if not self._connected:
            return None

        try:
            # Single document approach - get the first (and only) config
            config = await self.db.app_config.find_one()
            return config
        except Exception as e:
            logger.error(f"Error fetching app config: {e}")
            return None

    async def upsert_app_config(self, config: dict, metadata: dict) -> str | None:
        """
        Create or update application configuration.

        Args:
            config: Configuration values
            metadata: Additional metadata (created_by, reason, etc.)

        Returns:
            Configuration ID or None on failure
        """
        if not self._connected:
            return None

        try:
            # Add metadata
            config.update(metadata)
            config["updated_at"] = datetime.now(UTC).isoformat()

            # Upsert (update if exists, insert if not)
            result = await self.db.app_config.replace_one(
                {},
                config,
                upsert=True,  # Empty filter matches any document
            )

            if result.upserted_id:
                logger.info(f"Created new app config: {result.upserted_id}")
                return str(result.upserted_id)
            else:
                logger.info("Updated existing app config")
                return "updated"

        except Exception as e:
            logger.error(f"Error upserting app config: {e}")
            return None

    async def get_global_config(self, strategy_id: str) -> dict | None:
        """
        Get global strategy configuration.

        Args:
            strategy_id: Strategy identifier

        Returns:
            Configuration document or None if not found
        """
        if not self._connected:
            return None

        try:
            config = await self.db.strategy_configs_global.find_one(
                {"strategy_id": strategy_id}
            )
            return config
        except Exception as e:
            logger.error(f"Error fetching global config for {strategy_id}: {e}")
            return None

    async def upsert_global_config(
        self, strategy_id: str, parameters: dict, metadata: dict
    ) -> str | None:
        """
        Create or update global strategy configuration.

        Args:
            strategy_id: Strategy identifier
            parameters: Strategy parameters
            metadata: Additional metadata

        Returns:
            Configuration ID or None on failure
        """
        if not self._connected:
            return None

        try:
            config_doc = {
                "strategy_id": strategy_id,
                "parameters": parameters,
                "version": 1,
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
                **metadata,
            }

            result = await self.db.strategy_configs_global.replace_one(
                {"strategy_id": strategy_id}, config_doc, upsert=True
            )

            if result.upserted_id:
                logger.info(
                    f"Created global config for {strategy_id}: {result.upserted_id}"
                )
                return str(result.upserted_id)
            else:
                logger.info(f"Updated global config for {strategy_id}")
                return "updated"

        except Exception as e:
            logger.error(f"Error upserting global config for {strategy_id}: {e}")
            return None

    async def get_symbol_config(self, strategy_id: str, symbol: str) -> dict | None:
        """
        Get symbol-specific strategy configuration.

        Args:
            strategy_id: Strategy identifier
            symbol: Trading symbol

        Returns:
            Configuration document or None if not found
        """
        if not self._connected:
            return None

        try:
            config = await self.db.strategy_configs_symbol.find_one(
                {"strategy_id": strategy_id, "symbol": symbol}
            )
            return config
        except Exception as e:
            logger.error(
                f"Error fetching symbol config for {strategy_id}/{symbol}: {e}"
            )
            return None

    async def upsert_symbol_config(
        self, strategy_id: str, symbol: str, parameters: dict, metadata: dict
    ) -> str | None:
        """
        Create or update symbol-specific strategy configuration.

        Args:
            strategy_id: Strategy identifier
            symbol: Trading symbol
            parameters: Strategy parameters
            metadata: Additional metadata

        Returns:
            Configuration ID or None on failure
        """
        if not self._connected:
            return None

        try:
            config_doc = {
                "strategy_id": strategy_id,
                "symbol": symbol,
                "parameters": parameters,
                "version": 1,
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
                **metadata,
            }

            result = await self.db.strategy_configs_symbol.replace_one(
                {"strategy_id": strategy_id, "symbol": symbol}, config_doc, upsert=True
            )

            if result.upserted_id:
                logger.info(
                    f"Created symbol config for {strategy_id}/{symbol}: {result.upserted_id}"
                )
                return str(result.upserted_id)
            else:
                logger.info(f"Updated symbol config for {strategy_id}/{symbol}")
                return "updated"

        except Exception as e:
            logger.error(
                f"Error upserting symbol config for {strategy_id}/{symbol}: {e}"
            )
            return None

    async def delete_global_config(self, strategy_id: str) -> bool:
        """
        Delete global strategy configuration.

        Args:
            strategy_id: Strategy identifier

        Returns:
            True if deleted, False otherwise
        """
        if not self._connected:
            return False

        try:
            result = await self.db.strategy_configs_global.delete_one(
                {"strategy_id": strategy_id}
            )
            return result.deleted_count > 0
        except Exception as e:
            logger.error(f"Error deleting global config for {strategy_id}: {e}")
            return False

    async def delete_symbol_config(self, strategy_id: str, symbol: str) -> bool:
        """
        Delete symbol-specific strategy configuration.

        Args:
            strategy_id: Strategy identifier
            symbol: Trading symbol

        Returns:
            True if deleted, False otherwise
        """
        if not self._connected:
            return False

        try:
            result = await self.db.strategy_configs_symbol.delete_one(
                {"strategy_id": strategy_id, "symbol": symbol}
            )
            return result.deleted_count > 0
        except Exception as e:
            logger.error(
                f"Error deleting symbol config for {strategy_id}/{symbol}: {e}"
            )
            return False

    async def list_all_strategy_ids(self) -> list[str]:
        """
        Get list of all strategy IDs with configurations.

        Returns:
            List of unique strategy IDs
        """
        if not self._connected:
            return []

        try:
            global_ids = await self.db.strategy_configs_global.distinct("strategy_id")
            symbol_ids = await self.db.strategy_configs_symbol.distinct("strategy_id")

            # Combine and deduplicate
            all_ids = list(set(global_ids + symbol_ids))
            return sorted(all_ids)

        except Exception as e:
            logger.error(f"Error listing strategy IDs: {e}")
            return []
