"""
Repository for candle/kline data operations.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from prometheus_client import Counter

import constants
from data_manager.db.repositories.base_repository import BaseRepository
from data_manager.maintenance.candle_sanity import validate_candle_document
from data_manager.models.market_data import Candle, MongoKlineDoc, MySQLKlineRow
from data_manager.utils.time_utils import as_aware_utc, parse_timeframe_to_minutes

logger = logging.getLogger(__name__)

# AC3 of data-manager#275 — observability for the cutover. Every increment is
# a read that the primary backend could not satisfy and the secondary did:
# during the Mongo warm-up this should trend to zero before the #274 flip, and
# stay at zero afterwards. A non-zero rate post-flip means the warm path is
# incomplete and the cutover should be rolled back.
CANDLE_READ_FALLBACKS = Counter(
    "data_manager_candle_read_fallbacks_total",
    "Candle reads served by the non-primary backend during cutover",
    ["primary", "operation"],
)

# Dual-write mirror outcomes (AC4 — rollback path). `outcome` is success or
# error; a rising error rate means a rollback to the mirrored backend would
# land on incomplete data.
CANDLE_DUAL_WRITES = Counter(
    "data_manager_candle_dual_writes_total",
    "Candle writes mirrored to the non-primary backend during cutover",
    ["mirror", "outcome"],
)

CANDLE_INVALID_DOCS = Counter(
    "data_manager_candle_invalid_docs_total",
    "Mongo extractor candle documents rejected before serving",
    ["reason"],
)

CANDLE_SHORT_WINDOWS = Counter(
    "data_manager_candle_short_window_total",
    "Mongo candle reads shorter than requested",
    ["timeframe"],
)

# MySQL klines columns -> canonical candle keys returned to API consumers.
_MYSQL_COLUMN_MAP = {
    "open": "open_price",
    "high": "high_price",
    "low": "low_price",
    "close": "close_price",
    "volume": "volume",
    "timestamp": "timestamp",
    "symbol": "symbol",
    "interval": "interval",
}
MYSQL_CANDLE_COLUMNS = tuple(_MYSQL_COLUMN_MAP.values())


def mongo_collection_name(symbol: str, timeframe: str) -> str:
    """Return the extractor Mongo collection holding a timeframe's candles."""
    del symbol
    return f"klines_{timeframe}"


def mysql_table_name(timeframe: str) -> str:
    """Map a timeframe to its MySQL klines table (``1h`` -> ``klines_h1``)."""
    if not timeframe:
        return "klines_unknown"

    unit = timeframe[-1]
    value = timeframe[:-1]
    return f"klines_{unit}{value}"


def map_mysql_row(row: dict[str, Any]) -> dict[str, Any]:
    """Rename MySQL klines columns onto the canonical candle keys."""
    return {key: row.get(column) for key, column in _MYSQL_COLUMN_MAP.items()}


def map_mongo_kline_doc(doc: dict[str, Any]) -> dict[str, Any] | None:
    """Map one extractor kline document to the API's canonical candle shape."""
    if validate_candle_document(doc):
        CANDLE_INVALID_DOCS.labels(reason="sanity_violation").inc()
        return None

    price_fields = ("open_price", "high_price", "low_price", "close_price")
    if any(field not in doc or doc[field] is None for field in price_fields):
        CANDLE_INVALID_DOCS.labels(reason="missing_ohlc").inc()
        return None

    try:
        prices = {field: Decimal(str(doc[field])) for field in price_fields}
    except (ArithmeticError, TypeError, ValueError):
        CANDLE_INVALID_DOCS.labels(reason="non_numeric_ohlc").inc()
        return None

    if any(not price.is_finite() or price == 0 for price in prices.values()):
        CANDLE_INVALID_DOCS.labels(reason="zero_ohlc").inc()
        return None

    return {
        "open": prices["open_price"],
        "high": prices["high_price"],
        "low": prices["low_price"],
        "close": prices["close_price"],
        "volume": Decimal(str(doc.get("volume", "0"))),
        "timestamp": doc.get("timestamp"),
        "symbol": doc.get("symbol"),
        "timeframe": doc.get("interval"),
        "quote_volume": (
            Decimal(str(doc["quote_asset_volume"]))
            if doc.get("quote_asset_volume") is not None
            else None
        ),
        "trades_count": doc.get("number_of_trades"),
    }


def map_mongo_kline_documents(
    documents: list[dict[str, Any]],
    timeframe: str,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Normalize a Mongo range result in one synchronous worker operation."""
    closed_documents = _closed_mongo_documents(documents, timeframe)
    candles = [
        mapped
        for document in closed_documents
        if (mapped := map_mongo_kline_doc(document)) is not None
    ]
    return candles[:limit] if limit is not None else candles


def _closed_mongo_documents(
    documents: list[dict[str, Any]], timeframe: str, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Exclude the currently forming candle from Mongo reads.

    Mongo stores candle timestamps as their opening time.  A candle is usable
    once its opening timestamp plus the interval has passed; BSON timestamps
    may be naive even though they represent UTC.
    """
    current_time = as_aware_utc(now or datetime.now(UTC))
    interval = timedelta(minutes=parse_timeframe_to_minutes(timeframe))
    return [
        document
        for document in documents
        if (
            (timestamp := document.get("timestamp")) is not None
            and as_aware_utc(timestamp) + interval <= current_time
        )
    ]


def candle_to_mysql_kline(
    candle: Candle, *, extracted_at: datetime | None = None
) -> MySQLKlineRow:
    """Convert a canonical candle into a complete MySQL klines row."""
    open_time_aware = as_aware_utc(candle.timestamp)
    open_time = open_time_aware.replace(tzinfo=None)
    close_time = open_time + timedelta(
        minutes=parse_timeframe_to_minutes(candle.timeframe)
    )
    extracted_at_aware = as_aware_utc(extracted_at or datetime.now(UTC))
    price_change = candle.close - candle.open
    price_change_percent = (
        (price_change / candle.open * 100).quantize(Decimal("0.0001"))
        if candle.open != 0
        else Decimal("0")
    )

    return MySQLKlineRow(
        id=f"{candle.symbol}_{int(open_time_aware.timestamp() * 1000)}",
        symbol=candle.symbol,
        timestamp=open_time,
        open_time=open_time,
        close_time=close_time,
        interval=candle.timeframe,
        open_price=candle.open,
        high_price=candle.high,
        low_price=candle.low,
        close_price=candle.close,
        volume=candle.volume,
        quote_asset_volume=(
            candle.quote_volume if candle.quote_volume is not None else Decimal("0")
        ),
        number_of_trades=(
            candle.trades_count if candle.trades_count is not None else 0
        ),
        taker_buy_base_asset_volume=(
            candle.taker_buy_base_volume
            if candle.taker_buy_base_volume is not None
            else Decimal("0")
        ),
        taker_buy_quote_asset_volume=(
            candle.taker_buy_quote_volume
            if candle.taker_buy_quote_volume is not None
            else Decimal("0")
        ),
        price_change=price_change,
        price_change_percent=price_change_percent,
        extracted_at=extracted_at_aware.replace(tzinfo=None),
        extractor_version=constants.KLINE_WRITER_VERSION,
        source=constants.KLINE_WRITER_SOURCE,
    )


def candle_to_mongo_kline(candle: Candle) -> MongoKlineDoc:
    """Convert a canonical candle into the extractor's Mongo document schema."""
    row = candle_to_mysql_kline(candle)
    return MongoKlineDoc(
        symbol=row.symbol,
        timestamp=row.timestamp,
        open_time=row.open_time.isoformat(),
        close_time=row.close_time.isoformat(),
        interval=row.interval,
        open_price=str(row.open_price),
        high_price=str(row.high_price),
        low_price=str(row.low_price),
        close_price=str(row.close_price),
        volume=str(row.volume),
        quote_asset_volume=str(row.quote_asset_volume),
        number_of_trades=row.number_of_trades,
        taker_buy_base_asset_volume=str(row.taker_buy_base_asset_volume),
        taker_buy_quote_asset_volume=str(row.taker_buy_quote_asset_volume),
        price_change=str(row.price_change or Decimal("0")),
        price_change_percent=str(row.price_change_percent or Decimal("0")),
        extracted_at=row.extracted_at,
        extractor_version=row.extractor_version,
        source=row.source,
    )


class CandleRepository(BaseRepository):
    """
    Repository for managing candle data.
    Supports both MongoDB (collection per pair/timeframe) and
    MySQL (one table per timeframe with symbol column).

    During the #274 candle-store cutover the repository also provides the
    #275 AC3 safety net: when the primary backend returns an empty or short
    candle window, the read is retried against the other backend so execution
    never evaluates strategies on a starved window. Controlled by
    ``CANDLE_READ_FALLBACK_ENABLED`` (kill-switch) and, for writes,
    ``CANDLE_DUAL_WRITE_ENABLED`` (AC4 rollback safety).
    """

    #: Backend that served the most recent read ("mongodb" | "mysql" | None).
    #: Surfaced in the ``/data/candles`` response metadata so operators can see
    #: which store actually answered instead of a hardcoded label (#275 AC5).
    last_read_source: str | None = None

    def __init__(
        self,
        mysql_adapter: Any | None,
        mongodb_adapter: Any | None,
        *,
        mongodb_only: bool = False,
    ) -> None:
        super().__init__(mysql_adapter, mongodb_adapter)
        self.mongodb_only = mongodb_only

    def _get_collection_name(self, symbol: str, timeframe: str) -> str:
        """Get collection name for symbol and timeframe (MongoDB specific)."""
        return mongo_collection_name(symbol, timeframe)

    def _get_mysql_table_name(self, timeframe: str) -> str:
        """
        Map timeframe to MySQL table name.
        Converts '1h' to 'klines_h1', '15m' to 'klines_m15', etc.
        """
        return mysql_table_name(timeframe)

    # ------------------------------------------------------------------
    # Backend selection helpers (#275 AC3/AC4)
    # ------------------------------------------------------------------

    def _primary_is_mysql(self) -> bool:
        return not self.mongodb_only and constants.CANDLE_DATABASE_TYPE == "mysql"

    def _fallback_adapter(self) -> Any | None:
        """Return the non-primary adapter when a fallback read is permitted.

        ``None`` means no fallback: either the kill-switch is off or the
        secondary adapter was never wired up (the repository is routinely
        constructed with a single adapter).
        """
        if not constants.CANDLE_READ_FALLBACK_ENABLED:
            return None
        return self.mongodb if self._primary_is_mysql() else None

    async def _persist_klines(self, candles: list[Candle]) -> int:
        """Mongo write plus the insert-only MySQL copy, through the one shared kline path.

        The backfill used to write Mongo only, which let MySQL starve (data-manager#526).
        """
        # Imported here because the persistence module imports this one.
        from data_manager.db.repositories.kline_persistence import persist_klines

        by_timeframe: dict[str, list[Candle]] = {}
        for candle in candles:
            by_timeframe.setdefault(candle.timeframe, []).append(candle)
        total = 0
        for timeframe, group in by_timeframe.items():
            result = await persist_klines(
                self.mongodb,
                self.mysql,
                timeframe,
                [(None, candle) for candle in group],
                overwrite=False,
                wait_for_copy=True,
            )
            total += result.upserted
        return total

    def _schedule_mirror_write(self, candles: list[Candle]) -> None:
        if not constants.CANDLE_DUAL_WRITE_ENABLED or not candles:
            return
        tasks = getattr(self, "_mirror_tasks", None)
        if tasks is None:
            tasks = self._mirror_tasks = set()
        task = asyncio.create_task(self._mirror_write(candles))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _read_fallback_range(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        limit: int | None = None,
        offset: int = 0,
        descending: bool = False,
    ) -> list[dict]:
        """Query the non-primary backend for a time range. Never raises."""
        adapter = self._fallback_adapter()
        if adapter is None:
            return []
        try:
            if self._primary_is_mysql():
                documents = await adapter.query_range(
                    self._get_collection_name(symbol, timeframe),
                    start,
                    end,
                    symbol,
                    limit=limit,
                    offset=offset,
                    descending=descending,
                )
                return await asyncio.to_thread(
                    map_mongo_kline_documents,
                    documents,
                    timeframe,
                    limit=limit,
                )
            rows = await asyncio.to_thread(
                adapter.query_range,
                self._get_mysql_table_name(timeframe),
                start,
                end,
                symbol,
                limit=limit,
                offset=offset,
                descending=descending,
                columns=MYSQL_CANDLE_COLUMNS,
            )
            return [map_mysql_row(row) for row in rows]
        except Exception as e:
            logger.warning(
                f"Candle fallback range read failed for {symbol} {timeframe}: {e}"
            )
            return []

    async def _read_fallback_latest(
        self, symbol: str, timeframe: str, limit: int
    ) -> list[dict]:
        """Query the non-primary backend for the newest candles. Never raises."""
        adapter = self._fallback_adapter()
        if adapter is None:
            return []
        try:
            if self._primary_is_mysql():
                documents = await adapter.query_latest(
                    self._get_collection_name(symbol, timeframe), symbol, limit
                )
                return [
                    mapped
                    for document in documents
                    if (mapped := map_mongo_kline_doc(document)) is not None
                ]
            rows = await asyncio.to_thread(
                adapter.query_latest,
                self._get_mysql_table_name(timeframe),
                symbol,
                limit,
                columns=MYSQL_CANDLE_COLUMNS,
            )
            return [map_mysql_row(row) for row in rows]
        except Exception as e:
            logger.warning(
                f"Candle fallback latest read failed for {symbol} {timeframe}: {e}"
            )
            return []

    def _record_fallback(self, operation: str, symbol: str, timeframe: str) -> None:
        primary = "mysql" if self._primary_is_mysql() else "mongodb"
        CANDLE_READ_FALLBACKS.labels(primary=primary, operation=operation).inc()
        logger.warning(
            "Candle %s for %s %s served by the non-primary backend "
            "(primary=%s returned an empty/short window) — cutover safety net "
            "engaged (data-manager#275 AC3)",
            operation,
            symbol,
            timeframe,
            primary,
        )

    async def _mirror_write(self, candles: list[Candle]) -> None:
        """Mirror a write onto the non-primary backend (AC4). Never raises."""
        if not constants.CANDLE_DUAL_WRITE_ENABLED or not candles:
            return

        mirror = "mongodb" if self._primary_is_mysql() else "mysql"
        adapter: Any = self.mongodb if self._primary_is_mysql() else self.mysql
        if adapter is None:
            return

        try:
            if self._primary_is_mysql():
                by_collection: dict[str, list[Candle]] = {}
                for candle in candles:
                    key = self._get_collection_name(candle.symbol, candle.timeframe)
                    by_collection.setdefault(key, []).append(candle)
                for collection, batch in by_collection.items():
                    await adapter.write(
                        [candle_to_mongo_kline(candle) for candle in batch], collection
                    )
            else:
                by_table: dict[str, list[Candle]] = {}
                for candle in candles:
                    key = self._get_mysql_table_name(candle.timeframe)
                    by_table.setdefault(key, []).append(candle)
                for table, batch in by_table.items():
                    await asyncio.to_thread(
                        adapter.write_batch,
                        [candle_to_mysql_kline(candle) for candle in batch],
                        table,
                    )
            CANDLE_DUAL_WRITES.labels(mirror=mirror, outcome="success").inc()
        except Exception as e:
            CANDLE_DUAL_WRITES.labels(mirror=mirror, outcome="error").inc()
            logger.warning(f"Candle dual-write mirror to {mirror} failed: {e}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def get_historic_range(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        limit: int | None = None,
        offset: int = 0,
        descending: bool = False,
    ) -> list[dict]:
        """Read a historic candle range directly from the MySQL lake."""
        if self.mysql is None:
            return []
        try:
            rows = await asyncio.to_thread(
                self.mysql.query_range,
                self._get_mysql_table_name(timeframe),
                start,
                end,
                symbol,
                limit=limit,
                offset=offset,
                descending=descending,
                columns=MYSQL_CANDLE_COLUMNS,
            )
            return [map_mysql_row(row) for row in rows]
        except Exception as e:
            logger.error(
                "Failed to query historic candles for %s %s: %s",
                symbol,
                timeframe,
                e,
            )
            return []

    async def count_historic(
        self,
        symbol: str,
        timeframe: str,
        start: datetime | None = None,
        end: datetime | None = None,
        max_count: int | None = None,
    ) -> int:
        """Count historic candles directly in the MySQL lake."""
        if self.mysql is None:
            return 0
        try:
            args: tuple[Any, ...] = (
                self._get_mysql_table_name(timeframe),
                start,
                end,
                symbol,
            )
            if max_count is not None:
                args += (max_count,)
            return await asyncio.to_thread(self.mysql.get_record_count, *args)
        except Exception as e:
            logger.error(
                "Failed to count historic candles for %s %s: %s",
                symbol,
                timeframe,
                e,
            )
            return 0

    async def insert(self, candle: Candle) -> bool:
        """
        Insert a single candle.

        Args:
            candle: Candle model instance

        Returns:
            True if successful, False otherwise
        """
        try:
            if self._primary_is_mysql():
                table = self._get_mysql_table_name(candle.timeframe)
                count = await asyncio.to_thread(
                    self.mysql.write, [candle_to_mysql_kline(candle)], table
                )
            else:
                count = await self._persist_klines([candle])
            if self._primary_is_mysql():
                self._schedule_mirror_write([candle])
            return count > 0
        except Exception as e:
            logger.error(
                f"Failed to insert candle for {candle.symbol} {candle.timeframe}: {e}"
            )
            return False

    async def insert_batch(
        self, candles: list[Candle], raise_on_error: bool = False
    ) -> int:
        """
        Insert multiple candles.

        Args:
            candles: List of Candle model instances
            raise_on_error: re-raise a write failure instead of returning 0, so a
                caller can tell a failed write from rows that already exist

        Returns:
            Number of candles successfully inserted
        """
        if not candles:
            return 0

        try:
            total_inserted = 0
            if self._primary_is_mysql():
                # Group candles by timeframe
                candles_by_table: dict[str, list[Candle]] = {}
                for candle in candles:
                    table = self._get_mysql_table_name(candle.timeframe)
                    candles_by_table.setdefault(table, []).append(candle)

                for table, table_candles in candles_by_table.items():
                    # petrosa-data-manager#312: self.mysql.write_batch() is a
                    # synchronous SQLAlchemy call that blocks on network I/O.
                    # Calling it inline (unlike the mongodb branch below,
                    # which is genuinely async) freezes the whole asyncio
                    # event loop -- including the liveness/readiness HTTP
                    # handlers -- for the duration of the DB round-trip.
                    # Offload to a worker thread so the loop stays responsive.
                    count = await asyncio.to_thread(
                        self.mysql.write_batch,
                        [candle_to_mysql_kline(candle) for candle in table_candles],
                        table,
                    )
                    total_inserted += count
                    logger.debug(f"Inserted {count} candles to {table}")
            else:
                total_inserted = await self._persist_klines(candles)
            if self._primary_is_mysql():
                self._schedule_mirror_write(candles)
            return total_inserted

        except Exception as e:
            logger.error(f"Failed to insert candle batch: {e}")
            if raise_on_error:
                raise
            return 0

    async def get_range(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        limit: int | None = None,
        offset: int = 0,
        descending: bool = False,
    ) -> list[dict]:
        """
        Get candles within time range.

        Falls back to the non-primary backend when the primary returns nothing
        (#275 AC3) so execution never reads an empty window mid-cutover.

        ``limit``/``offset``/``descending`` are pushed down to the adapter
        query itself (petrosa-data-manager#331) rather than the caller
        fetching the full range and slicing it in Python. ``descending``
        determines the DB-side ``ORDER BY`` direction *before* ``LIMIT`` is
        applied, so a caller asking for the newest N candles (``descending=
        True``) gets the newest N — not the oldest N reversed, which is what
        the previous Python-side ``reversed()`` + slice actually did once a
        row cap is introduced.

        Args:
            symbol: Trading pair symbol
            timeframe: Timeframe (e.g., '1m', '1h')
            start: Start datetime
            end: End datetime
            limit: Maximum rows to return (``None`` = full range, unchanged
                behaviour for callers that need every row).
            offset: Rows to skip before ``limit`` is applied.
            descending: Sort newest-first when ``True`` (default oldest-first).

        Returns:
            List of candle dictionaries
        """
        primary = "mysql" if self._primary_is_mysql() else "mongodb"
        candles: list[dict] = []
        try:
            if self._primary_is_mysql():
                table = self._get_mysql_table_name(timeframe)
                # petrosa-data-manager#312: offload the blocking SQLAlchemy
                # call so it doesn't stall the event loop (see write_batch
                # comment above for the full rationale).
                rows = await asyncio.to_thread(
                    self.mysql.query_range,
                    table,
                    start,
                    end,
                    symbol,
                    limit=limit,
                    offset=offset,
                    descending=descending,
                    columns=MYSQL_CANDLE_COLUMNS,
                )
                candles = [map_mysql_row(row) for row in rows]
            else:
                collection = self._get_collection_name(symbol, timeframe)
                query_limit = limit + 1 if limit is not None else None
                documents = await self.mongodb.query_range(
                    collection,
                    start,
                    end,
                    symbol,
                    limit=query_limit,
                    offset=offset,
                    descending=descending,
                )
                candles = await asyncio.to_thread(
                    map_mongo_kline_documents,
                    documents,
                    timeframe,
                    limit=limit,
                )
        except Exception as e:
            logger.error(f"Failed to query candles for {symbol} {timeframe}: {e}")
            candles = []

        self.last_read_source = primary
        if candles:
            return candles

        fallback = await self._read_fallback_range(
            symbol,
            timeframe,
            start,
            end,
            limit=limit,
            offset=offset,
            descending=descending,
        )
        if fallback:
            self._record_fallback("get_range", symbol, timeframe)
            self.last_read_source = "mongodb" if primary == "mysql" else "mysql"
            return fallback
        return candles

    async def get_latest(
        self, symbol: str, timeframe: str, limit: int = 1
    ) -> list[dict]:
        """
        Get most recent candles.

        A *short* result (fewer candles than requested) also triggers the
        cutover fallback (#275 AC3): a partially warm Mongo collection is as
        dangerous to strategy evaluation as an empty one. The longer of the two
        windows wins.

        Args:
            symbol: Trading pair symbol
            timeframe: Timeframe (e.g., '1m', '1h')
            limit: Maximum number of candles to return

        Returns:
            List of candle dictionaries
        """
        primary = "mysql" if self._primary_is_mysql() else "mongodb"
        candles: list[dict] = []
        try:
            if self._primary_is_mysql():
                table = self._get_mysql_table_name(timeframe)
                # petrosa-data-manager#312: see write_batch comment above.
                rows = await asyncio.to_thread(
                    self.mysql.query_latest,
                    table,
                    symbol,
                    limit,
                    columns=MYSQL_CANDLE_COLUMNS,
                )
                candles = [map_mysql_row(row) for row in rows]
            else:
                collection = self._get_collection_name(symbol, timeframe)
                documents = await self.mongodb.query_latest(
                    collection, symbol, limit + 1
                )
                documents = _closed_mongo_documents(documents, timeframe)
                candles = [
                    mapped
                    for document in documents
                    if (mapped := map_mongo_kline_doc(document)) is not None
                ]
                candles = candles[:limit]
        except Exception as e:
            logger.error(
                f"Failed to query latest candles for {symbol} {timeframe}: {e}"
            )
            candles = []

        self.last_read_source = primary
        if len(candles) >= limit:
            return candles

        if not self._primary_is_mysql():
            CANDLE_SHORT_WINDOWS.labels(timeframe=timeframe).inc()

        fallback = await self._read_fallback_latest(symbol, timeframe, limit)
        if len(fallback) > len(candles):
            self._record_fallback("get_latest", symbol, timeframe)
            self.last_read_source = "mongodb" if primary == "mysql" else "mysql"
            return fallback
        return candles

    async def count(
        self,
        symbol: str,
        timeframe: str,
        start: datetime | None = None,
        end: datetime | None = None,
        max_count: int | None = None,
    ) -> int:
        """
        Count candles matching criteria.

        Args:
            symbol: Trading pair symbol
            timeframe: Timeframe (e.g., '1m', '1h')
            start: Optional start datetime
            end: Optional end datetime

        Returns:
            Number of matching candles
        """
        try:
            if self._primary_is_mysql():
                table = self._get_mysql_table_name(timeframe)
                # petrosa-data-manager#312: see write_batch comment above.
                args = (table, start, end, symbol)
                if max_count is not None:
                    args += (max_count,)
                return await asyncio.to_thread(self.mysql.get_record_count, *args)
            else:
                collection = self._get_collection_name(symbol, timeframe)
                args = (collection, start, end, symbol)
                if max_count is not None:
                    args += (max_count,)
                return await self.mongodb.get_record_count(*args)
        except Exception as e:
            logger.error(f"Failed to count candles for {symbol} {timeframe}: {e}")
            return 0

    async def ensure_indexes(self, symbol: str, timeframe: str) -> None:
        """
        Ensure indexes exist for collection/table.

        Args:
            symbol: Trading pair symbol
            timeframe: Timeframe (e.g., '1m', '1h')
        """
        try:
            if self._primary_is_mysql():
                # MySQL indexes handled during table creation
                pass
            else:
                collection = self._get_collection_name(symbol, timeframe)
                await self.mongodb.ensure_indexes(collection)
        except Exception as e:
            logger.warning(f"Failed to ensure indexes for {symbol} {timeframe}: {e}")
