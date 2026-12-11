"""
Database manager to coordinate MySQL and MongoDB adapters.
"""

import asyncio
import inspect
import logging
import time
from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017
from typing import Any, cast

import constants
from data_manager.db import get_adapter
from data_manager.db.mongodb_adapter import MongoDBAdapter
from data_manager.db.mysql_adapter import MySQLAdapter
from data_manager.db.repositories.configuration_repository import (
    ConfigurationRepository,
)

logger = logging.getLogger(__name__)


class DatabaseManager:
    """
    Manages both MySQL and MongoDB database connections.

    Provides unified interface for database operations across both adapters.
    Enhanced with health monitoring, auto-reconnection, and connection metrics.
    """

    def __init__(self, warm_pools: bool = False):
        """Initialize database manager.

        ``warm_pools`` is set only by the API server process (dm#1067): it asks
        for minPoolSize and a background pool warm-up. Jobs leave it off.
        """
        self._warm_pools = warm_pools
        self.pools_warm = False
        self._warmup_started_at: float | None = None
        self._warmup_task: asyncio.Task | None = None
        self.mysql_adapter: MySQLAdapter | None = None
        self.mongodb_adapter: MongoDBAdapter | None = None
        self.configuration: ConfigurationRepository | None = None
        self._initialized = False

        # Connection metrics
        self._connection_start_time: float | None = None
        self._mysql_reconnect_attempts = 0
        self._mongodb_reconnect_attempts = 0
        self._last_health_check: datetime | None = None
        self._health_check_task: asyncio.Task | None = None
        self._shutdown_event = asyncio.Event()

        # Connection statistics
        self._stats = {
            "mysql": {
                "connection_count": 0,
                "last_connected": None,
                "last_disconnected": None,
                "reconnect_attempts": 0,
                "query_count": 0,
                "error_count": 0,
            },
            "mongodb": {
                "connection_count": 0,
                "last_connected": None,
                "last_disconnected": None,
                "reconnect_attempts": 0,
                "query_count": 0,
                "error_count": 0,
            },
        }

    async def _warm_pools_loop(self) -> None:
        """Warm the pools in the background; retry with backoff until it works."""
        delay = 1.0
        while not self.pools_warm:
            try:
                await cast(MongoDBAdapter, self.mongodb_adapter).warm_pools(
                    constants.MONGODB_POOL_WARMUP_PINGS,
                    constants.MONGODB_POOL_WARMUP_ATTEMPT_TIMEOUT_SECONDS,
                )
                self.pools_warm = True
                logger.info("mongo_pools_warm")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "mongo_pool_warmup_attempt_failed",
                    extra={"error": f"{type(exc).__name__}: {exc}"},
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 10.0)

    def warmup_state(self) -> str:
        """off, warm, warming, or timed_out (past the fail-open window, still cold)."""
        if self._warmup_started_at is None:
            return "off"
        if self.pools_warm:
            return "warm"
        waited = time.monotonic() - self._warmup_started_at
        if waited >= constants.MONGODB_POOL_WARMUP_FAIL_OPEN_SECONDS:
            return "timed_out"
        return "warming"

    def _start_warmup(self) -> None:
        """Start (or restart) the background pool warm-up for a fresh adapter."""
        if not self._warm_pools:
            return
        self.pools_warm = False
        self._warmup_started_at = time.monotonic()
        self._warmup_task = asyncio.create_task(self._warm_pools_loop())

    async def _stop_warmup(self) -> None:
        task, self._warmup_task = self._warmup_task, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def initialize(self) -> None:
        """Initialize both database adapters with health monitoring."""
        try:
            logger.info("Initializing database connections...")
            self._connection_start_time = time.time()

            # Initialize MongoDB adapter (async)
            logger.info("Connecting to MongoDB...")
            self.mongodb_adapter = get_adapter(
                "mongodb",
                constants.MONGODB_URL,
                database_name=constants.MONGODB_DB,
                warm_pools=self._warm_pools,
            )
            self.mongodb_adapter.connect()
            self._start_warmup()
            self._stats["mongodb"]["connection_count"] += 1
            self._stats["mongodb"]["last_connected"] = datetime.now(UTC)
            logger.info("MongoDB connection established")

            logger.info("Connecting to MySQL...")
            try:
                self.mysql_adapter = await self._connect_mysql_adapter()
                self._stats["mysql"]["connection_count"] += 1
                self._stats["mysql"]["last_connected"] = datetime.now(UTC)
                logger.info("MySQL connection established")
            except Exception as e:
                self.mysql_adapter = None
                self._stats["mysql"]["error_count"] += 1
                logger.warning("mysql_unavailable_at_start", extra={"error": str(e)})

            # Initialize repositories
            self.configuration = ConfigurationRepository(
                mysql_adapter=self.mysql_adapter, mongodb_adapter=self.mongodb_adapter
            )
            for collection in (
                "positions",
                "daily_pnl",
                "config_rate_limits",
                "strategy_configs_global",
                "strategy_configs_symbol",
                "strategy_config_audit",
            ):
                result = self.mongodb_adapter.ensure_indexes(collection)
                if inspect.isawaitable(result):
                    await result

            self._initialized = True
            logger.info("All database connections initialized successfully")

            # Start health monitoring task
            self._health_check_task = asyncio.create_task(self._health_monitor())
            logger.info("Health monitoring started")

        except Exception as e:
            logger.error(f"Failed to initialize databases: {e}")
            await self._stop_warmup()
            await self.shutdown()
            raise

    async def shutdown(self) -> None:
        """Shutdown all database connections."""
        logger.info("Shutting down database connections...")

        # Stop health monitoring
        if self._health_check_task:
            self._health_check_task.cancel()
            try:
                await self._health_check_task
            except asyncio.CancelledError:
                pass
            logger.info("Health monitoring stopped")

        if self._warmup_task:
            self._warmup_task.cancel()
            await asyncio.gather(self._warmup_task, return_exceptions=True)
            self._warmup_task = None

        mysql_adapter = self.mysql_adapter
        self.mysql_adapter = None
        if mysql_adapter:
            try:
                await asyncio.to_thread(mysql_adapter.disconnect)
                self._stats["mysql"]["last_disconnected"] = datetime.now(UTC)
                logger.info("MySQL disconnected")
            except Exception as e:
                logger.error(f"Error disconnecting MySQL: {e}")

        if self.mongodb_adapter:
            try:
                self.mongodb_adapter.disconnect()
                self._stats["mongodb"]["last_disconnected"] = datetime.now(UTC)
                logger.info("MongoDB disconnected")
            except Exception as e:
                logger.error(f"Error disconnecting MongoDB: {e}")

        self._initialized = False
        self._shutdown_event.set()
        logger.info("All database connections closed")

    def health_check(self) -> dict:
        """
        Check health status of all database connections.

        Returns:
            Dictionary with connection status for each database
        """
        mysql_connected = (
            self.mysql_adapter.is_connected() if self.mysql_adapter else False
        )
        mongodb_connected = (
            self.mongodb_adapter.is_connected() if self.mongodb_adapter else False
        )

        return {
            "mysql": {
                "connected": mysql_connected,
                "type": "mysql",
                "stats": self._stats["mysql"],
                "uptime_seconds": (
                    time.time() - self._connection_start_time
                    if self._connection_start_time
                    else 0
                ),
            },
            "mongodb": {
                "connected": mongodb_connected,
                "type": "mongodb",
                "stats": self._stats["mongodb"],
                "uptime_seconds": (
                    time.time() - self._connection_start_time
                    if self._connection_start_time
                    else 0
                ),
            },
            "initialized": self._initialized,
            "last_health_check": self._last_health_check,
        }

    def is_healthy(self) -> bool:
        """Check if the operational store is healthy."""
        return self.mongo_healthy()

    def mongo_healthy(self) -> bool:
        """Check whether MongoDB, the operational store, is connected."""
        health = self.health_check()
        return health["mongodb"]["connected"]

    def mysql_healthy(self) -> bool:
        """Check whether the optional MySQL store is connected."""
        return self.health_check()["mysql"]["connected"]

    def __enter__(self):
        """Context manager entry."""
        # Note: This is synchronous, async context manager should use __aenter__
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        # For async, this should be __aexit__
        pass

    async def __aenter__(self):
        """Async context manager entry."""
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.shutdown()

    async def _health_monitor(self) -> None:
        """Background health monitoring with auto-reconnection."""
        while not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(constants.DB_HEALTH_CHECK_INTERVAL)
                self._last_health_check = datetime.now(UTC)

                if self.mysql_adapter is None or not self.mysql_adapter.is_connected():
                    logger.warning("MySQL connection lost, attempting reconnection...")
                    await self._reconnect_mysql()

                # Check MongoDB connection
                if self.mongodb_adapter and not self.mongodb_adapter.is_connected():
                    logger.warning(
                        "MongoDB connection lost, attempting reconnection..."
                    )
                    await self._reconnect_mongodb()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in health monitoring: {e}")

    async def _connect_mysql_adapter(self) -> MySQLAdapter:
        """Create and connect a MySQL adapter without blocking the event loop.

        ``connect()`` opens a pooled engine, runs ``SELECT 1`` and creates the
        tables, all synchronously, so it runs in a worker thread (#370). The
        adapter is returned only once it is connected. The caller then
        publishes it, so while the thread runs, other coroutines keep seeing
        the previous ``mysql_adapter`` (or None) instead of a half-initialized
        one whose tables are still being defined.
        """
        adapter = cast(
            MySQLAdapter, get_adapter("mysql", constants.MYSQL_URI, role="serving")
        )
        await asyncio.to_thread(adapter.connect)
        return adapter

    async def _reconnect_mysql(self) -> None:
        """Reconnect to MySQL with exponential backoff."""
        if self._mysql_reconnect_attempts >= constants.DB_RECONNECT_MAX_ATTEMPTS:
            logger.error("Max MySQL reconnection attempts reached")
            return

        try:
            self._mysql_reconnect_attempts += 1
            self._stats["mysql"]["reconnect_attempts"] += 1

            # Exponential backoff
            backoff_delay = (
                constants.DB_RECONNECT_BACKOFF_BASE**self._mysql_reconnect_attempts
            )
            await asyncio.sleep(backoff_delay)

            # Preserve the adapter object so long-lived holders see the new engine.
            if self.mysql_adapter is None:
                self.mysql_adapter = await self._connect_mysql_adapter()
            else:
                await asyncio.to_thread(self.mysql_adapter.reconnect)

            self._stats["mysql"]["connection_count"] += 1
            self._stats["mysql"]["last_connected"] = datetime.now(UTC)
            self._mysql_reconnect_attempts = 0  # Reset on success

            logger.info("MySQL reconnection successful")

        except Exception as e:
            self._stats["mysql"]["error_count"] += 1
            logger.error(
                f"MySQL reconnection failed (attempt {self._mysql_reconnect_attempts}): {e}"
            )

    async def _reconnect_mongodb(self) -> None:
        """Reconnect to MongoDB with exponential backoff."""
        if self._mongodb_reconnect_attempts >= constants.DB_RECONNECT_MAX_ATTEMPTS:
            logger.error("Max MongoDB reconnection attempts reached")
            return

        try:
            self._mongodb_reconnect_attempts += 1
            self._stats["mongodb"]["reconnect_attempts"] += 1

            # Exponential backoff
            backoff_delay = (
                constants.DB_RECONNECT_BACKOFF_BASE**self._mongodb_reconnect_attempts
            )
            await asyncio.sleep(backoff_delay)

            # Attempt reconnection
            self.mongodb_adapter = get_adapter(
                "mongodb",
                constants.MONGODB_URL,
                database_name=constants.MONGODB_DB,
                warm_pools=self._warm_pools,
            )
            self.mongodb_adapter.connect()
            await self._stop_warmup()
            self._start_warmup()

            self._stats["mongodb"]["connection_count"] += 1
            self._stats["mongodb"]["last_connected"] = datetime.now(UTC)
            self._mongodb_reconnect_attempts = 0  # Reset on success

            logger.info("MongoDB reconnection successful")

        except Exception as e:
            self._stats["mongodb"]["error_count"] += 1
            logger.error(
                f"MongoDB reconnection failed (attempt {self._mongodb_reconnect_attempts}): {e}"
            )

    def get_connection_stats(self) -> dict[str, Any]:
        """Get detailed connection statistics."""
        return {
            "overall": {
                "initialized": self._initialized,
                "uptime_seconds": (
                    time.time() - self._connection_start_time
                    if self._connection_start_time
                    else 0
                ),
                "last_health_check": self._last_health_check,
            },
            "databases": self._stats,
        }

    def increment_query_count(self, database: str) -> None:
        """Increment query count for a database."""
        if database in self._stats:
            self._stats[database]["query_count"] += 1

    def increment_error_count(self, database: str) -> None:
        """Increment error count for a database."""
        if database in self._stats:
            self._stats[database]["error_count"] += 1

    @property
    def mongodb(self) -> MongoDBAdapter:
        """Get the MongoDB adapter."""
        if not self.mongodb_adapter:
            raise RuntimeError("MongoDB adapter not initialized")
        return self.mongodb_adapter

    @property
    def mysql(self) -> MySQLAdapter:
        """Get the MySQL adapter."""
        if not self.mysql_adapter:
            raise RuntimeError("MySQL adapter not initialized")
        return self.mysql_adapter
