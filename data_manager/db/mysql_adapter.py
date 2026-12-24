"""
MySQL adapter implementation for Data Manager.

Based on petrosa-binance-data-extractor patterns.
"""

import hashlib
import logging
import re
import threading
import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel

try:
    import sqlalchemy as sa
    from sqlalchemy import (
        JSON,
        BigInteger,
        Column,
        DateTime,
        Enum,
        Float,
        Index,
        Integer,
        MetaData,
        Numeric,
        PrimaryKeyConstraint,
        String,
        Table,
        Text,
        UniqueConstraint,
    )
    from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
    from sqlalchemy.engine import Engine
    from sqlalchemy.exc import IntegrityError, SQLAlchemyError
    from sqlalchemy.sql import and_, delete, func, or_, select

    SQLALCHEMY_AVAILABLE = True
except ImportError:
    SQLALCHEMY_AVAILABLE = False

import constants
from data_manager.db.base_adapter import BaseAdapter, DatabaseError, TemporalValueError
from data_manager.db.engine_factory import (
    build_engine,
    create_read_only_engine,
    mark_engine_closing,
    role_options,
)
from data_manager.db.write_result import WriteResult
from data_manager.utils.circuit_breaker import DatabaseCircuitBreaker
from data_manager.utils.retry import is_permanent_data_error, retry_transient

logger = logging.getLogger(__name__)

_WARNING_LOG_COLLECTIONS = frozenset({"cio_decisions", "intents"})
_WARNING_LOG_INTERVAL_S = 60.0
_WARNING_LOG_LOCK = threading.Lock()
_WARNING_LAST_LOGGED: dict[tuple[str, int], float] = {}
_WARNING_SUPPRESSED: dict[tuple[str, int], int] = {}
# Only a plain identifier counts as a column name, so a value can never match.
_WARNING_COLUMN_RE = re.compile(r"for column '(\w{1,64})' at row \d+$")


def _log_insert_warning(collection: str, code: int, message: str) -> None:
    """Log code and column only, once per 60 s per (collection, code).

    The message text is never logged: it can hold a row value. Calls inside the
    window only add to a suppressed count that the next logged line reports.
    """
    key = (collection, code)
    now = time.monotonic()
    with _WARNING_LOG_LOCK:
        last = _WARNING_LAST_LOGGED.get(key)
        if last is not None and now - last < _WARNING_LOG_INTERVAL_S:
            _WARNING_SUPPRESSED[key] = _WARNING_SUPPRESSED.get(key, 0) + 1
            return
        _WARNING_LAST_LOGGED[key] = now
        suppressed = _WARNING_SUPPRESSED.pop(key, 0)
    match = _WARNING_COLUMN_RE.search(message)
    logger.warning(
        "MYSQL_WRITE_WARNING collection=%s code=%d column=%s suppressed=%d",
        collection,
        code,
        match.group(1) if match else "-",
        suppressed,
    )


_IGNORED_FIELD_WARNINGS: set[tuple[str, str]] = set()
_IGNORED_FIELD_WARNINGS_LOCK = threading.Lock()


class MySQLAdapter(BaseAdapter):
    """
    MySQL/MariaDB implementation of the BaseAdapter interface.

    Uses SQLAlchemy for database operations with circuit breaker for reliability.
    """

    def __init__(self, connection_string: str | None = None, *, role: str, **kwargs):
        """
        Initialize MySQL adapter.

        Args:
            connection_string: MySQL connection string
            role: Declared workload role controlling the connection budget
        """
        if not SQLALCHEMY_AVAILABLE:
            raise ImportError(
                "SQLAlchemy and MySQL driver required. "
                "Install: pip install sqlalchemy pymysql"
            )

        # Use provided connection string or build from constants
        if connection_string is None:
            connection_string = self._build_connection_string()

        super().__init__(connection_string, **kwargs)
        self.role = role

        # SQLAlchemy specific settings
        self.engine: Engine | None = None
        self.metadata = MetaData()
        self.tables: dict[str, Table] = {}
        self._tables_lock = threading.RLock()

        # Circuit breaker for reliability
        self.circuit_breaker = DatabaseCircuitBreaker("mysql")

        # Engine options.
        #
        # petrosa-data-manager#299 (gateway hardening, track C of petrosa_k8s#1059):
        # data-manager is the SOLE holder of a MySQL connection pool once the
        # gateway consolidation lands, so this config is the single most
        # important knob against the shared DBaaS limits (probed live
        # 2026-09-14: max_user_connections=30 shared, wait_timeout=15s).
        #
        # - pool_recycle stays below the per-session wait timeout so pooled
        #   connections are recycled before the server closes them.
        # - pool_size + max_overflow is capped so
        #   (pool_size + max_overflow) * HPA maxReplicas (k8s/data-manager/hpa.yaml, =2)
        #   is derived from the shared budget and deployment shape, leaving
        #   configured headroom for peer MySQL clients. The labelled defaults
        #   yield 3 + 1 = 4/pod * 2 pods = 8.
        allowed_kwargs = {"pool_pre_ping", "pool_recycle", "connect_args"}
        unknown_kwargs = set(kwargs) - allowed_kwargs
        if unknown_kwargs:
            names = ", ".join(sorted(unknown_kwargs))
            raise TypeError(f"Unknown MySQL adapter options: {names}")
        self.pool_options = role_options(role)
        self.engine_options = {
            "pool_pre_ping": True,
            "pool_recycle": constants.MYSQL_POOL_RECYCLE,
            "connect_args": {
                "charset": "utf8mb4",
                "autocommit": False,  # Explicit transaction control
            },
        }
        self.engine_options.update({key: value for key, value in kwargs.items()})
        if connection_string.startswith("mysql"):
            self.engine_options["connect_args"].update(
                {
                    "connect_timeout": constants.DB_CONNECTION_TIMEOUT,
                    "read_timeout": constants.DB_CONNECTION_TIMEOUT,
                    "write_timeout": constants.DB_CONNECTION_TIMEOUT,
                    "init_command": (
                        f"SET SESSION sql_mode='{constants.MYSQL_SESSION_SQL_MODE}', "
                        f"wait_timeout={constants.MYSQL_SESSION_WAIT_TIMEOUT}"
                    ),
                }
            )

    def _build_connection_string(self) -> str:
        """Build MySQL connection string from constants."""
        user = constants.MYSQL_USER if hasattr(constants, "MYSQL_USER") else "root"
        password = (
            constants.MYSQL_PASSWORD if hasattr(constants, "MYSQL_PASSWORD") else ""
        )
        host = constants.MYSQL_HOST if hasattr(constants, "MYSQL_HOST") else "localhost"
        port = constants.MYSQL_PORT if hasattr(constants, "MYSQL_PORT") else 3306
        database = (
            constants.MYSQL_DB
            if hasattr(constants, "MYSQL_DB")
            else "petrosa_data_manager"
        )

        return f"mysql+pymysql://{user}:{password}@{host}:{port}/{database}"

    def connect(self) -> None:
        """Establish connection to MySQL."""
        new_engine: Engine | None = None
        try:
            old_engine = self.engine
            new_engine = build_engine(
                self.connection_string,
                self.role,
                connect_args=self.engine_options.get("connect_args", {}),
                pool_recycle=self.engine_options.get(
                    "pool_recycle", constants.MYSQL_POOL_RECYCLE
                ),
            )
            with new_engine.connect() as conn:
                conn.execute(sa.text("SELECT 1"))
            self.engine = new_engine
            if old_engine is not None:
                mark_engine_closing(old_engine)
            self._connected = True
            logger.info("Connected to MySQL database")

            # Create tables if they don't exist
            self._create_tables()

        except Exception as e:
            if new_engine is not None:
                mark_engine_closing(new_engine)
            raise DatabaseError(f"Failed to connect to MySQL: {e}") from e

    def disconnect(self) -> None:
        """Close MySQL connection."""
        if self.engine:
            mark_engine_closing(self.engine)
            self._connected = False
            logger.info("Disconnected from MySQL")

    def reconnect(self) -> None:
        """Replace this adapter's engine without replacing the adapter object."""
        old_engine = self.engine
        new_engine: Engine | None = None
        try:
            new_engine = build_engine(
                self.connection_string,
                self.role,
                connect_args=self.engine_options.get("connect_args", {}),
                pool_recycle=self.engine_options.get(
                    "pool_recycle", constants.MYSQL_POOL_RECYCLE
                ),
            )
            with new_engine.connect() as conn:
                conn.execute(sa.text("SELECT 1"))
        except Exception:
            if new_engine is not None:
                mark_engine_closing(new_engine)
            raise
        self.engine = new_engine
        if old_engine is not None:
            mark_engine_closing(old_engine)
        self._connected = True

    def _create_tables(self) -> None:
        """Create database tables for metadata, audit, and catalog."""
        # Datasets table
        self.tables["datasets"] = Table(
            "datasets",
            self.metadata,
            Column("dataset_id", String(64), primary_key=True),
            Column("name", String(100), nullable=False),
            Column("description", String(500)),
            Column("category", String(50), nullable=False),
            Column("schema_id", String(64)),
            Column("storage_type", String(20), nullable=False),
            Column("owner", String(100)),
            Column("update_frequency", String(50)),
            Column("created_at", DateTime, nullable=False),
            Column("updated_at", DateTime, nullable=False),
            Index("idx_datasets_category", "category"),
        )

        # Audit logs table
        self.tables["audit_logs"] = Table(
            "audit_logs",
            self.metadata,
            Column("audit_id", String(64), primary_key=True),
            Column("dataset_id", String(64), nullable=False),
            Column("symbol", String(20), nullable=False),
            Column("audit_type", String(50), nullable=False),
            Column("severity", String(20)),
            Column("details", Text),
            Column("timestamp", DateTime, nullable=False),
            Index("idx_audit_logs_symbol_timestamp", "symbol", "timestamp"),
        )

        # Health metrics table
        self.tables["health_metrics"] = Table(
            "health_metrics",
            self.metadata,
            Column("metric_id", String(64), primary_key=True),
            Column("dataset_id", String(64), nullable=False),
            Column("symbol", String(20), nullable=False),
            Column("completeness", Numeric(5, 2)),
            Column("freshness_seconds", Integer),
            Column("gaps_count", Integer, default=0),
            Column("duplicates_count", Integer, default=0),
            Column("quality_score", Numeric(5, 2)),
            Column("timestamp", DateTime, nullable=False),
            Index("idx_health_metrics_symbol_timestamp", "symbol", "timestamp"),
        )

        # Backfill jobs table
        self.tables["backfill_jobs"] = Table(
            "backfill_jobs",
            self.metadata,
            Column("job_id", String(64), primary_key=True),
            Column("symbol", String(20), nullable=False),
            Column("data_type", String(50), nullable=False),
            Column("timeframe", String(10)),
            Column("start_time", DateTime, nullable=False),
            Column("end_time", DateTime, nullable=False),
            Column(
                "status",
                Enum("pending", "running", "completed", "failed"),
                nullable=False,
            ),
            Column("progress", Numeric(5, 2), default=0),
            Column("records_fetched", Integer, default=0),
            Column("records_inserted", Integer, default=0),
            Column("error_message", Text),
            Column("created_at", DateTime, nullable=False),
            Column("started_at", DateTime),
            Column("completed_at", DateTime),
        )

        # Lineage records table
        self.tables["lineage_records"] = Table(
            "lineage_records",
            self.metadata,
            Column("lineage_id", String(64), primary_key=True),
            Column("dataset_id", String(64), nullable=False),
            Column("source_dataset_id", String(64)),
            Column("transformation", String(100), nullable=False),
            Column("input_records", Integer),
            Column("output_records", Integer),
            Column("timestamp", DateTime, nullable=False),
            Index("idx_lineage_records_dataset", "dataset_id"),
        )

        # Schemas table for schema registry
        self.tables["schemas"] = Table(
            "schemas",
            self.metadata,
            Column("schema_id", String(64), primary_key=True),
            Column("name", String(100), nullable=False),
            Column("version", Integer, nullable=False),
            Column("schema_json", Text, nullable=False),
            Column("compatibility_mode", String(20)),
            Column("status", String(20), nullable=False),
            Column("description", Text),
            Column("created_at", DateTime, nullable=False),
            Column("updated_at", DateTime, nullable=False),
            Column("created_by", String(100)),
            Index("idx_schemas_name", "name"),
            Index("idx_schemas_status", "status"),
            Index("idx_schemas_name_version", "name", "version", unique=True),
        )

        # Daily P&L table (petrosa-data-manager#264) — persists tradeengine's
        # per-day realized P&L snapshot (PUT /api/v1/mysql/daily_pnl, filtered
        # by "date"). Unlike positions/trades — which tradeengine provisions
        # externally via petrosa_k8s/k8s/tradeengine/mysql-schema-job.yaml and
        # data-manager only reflects — this table is self-managed here so it
        # self-heals via metadata.create_all() on every connect(): no manual
        # kubectl Job step is required for it to exist or survive environment
        # rebuilds (issue #264 AC4).
        self.tables["daily_pnl"] = Table(
            "daily_pnl",
            self.metadata,
            Column("id", String(64), primary_key=True),
            Column("date", String(10), nullable=False),
            Column("daily_pnl", Numeric(20, 8), nullable=False),
            Column("created_at", DateTime, nullable=False),
            Column("updated_at", DateTime, nullable=False),
            Index("idx_daily_pnl_date", "date", unique=True),
        )

        self.tables["trading_state_mysql_dead_letters"] = Table(
            "trading_state_mysql_dead_letters",
            self.metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=True),
            Column("operation", String(32), nullable=False),
            Column("reason", String(255), nullable=False),
            Column("payload", JSON, nullable=False),
            Column("created_at", MySQLDateTime(fsp=6), nullable=False),
            Index("idx_trading_state_dead_letters_created_at", "created_at"),
            Index("idx_trading_state_dead_letters_operation", "operation"),
            mysql_engine="InnoDB",
        )
        self.tables["trading_state_mysql_versions"] = Table(
            "trading_state_mysql_versions",
            self.metadata,
            Column("copy_key", String(64), primary_key=True),
            Column("version", BigInteger, nullable=False),
            mysql_engine="InnoDB",
        )

        self.tables["trades"] = Table(
            "trades",
            self.metadata,
            Column("id", String(64), primary_key=True),
            Column("symbol", String(20), nullable=False),
            Column("trade_id", BigInteger, nullable=False),
            Column("timestamp", MySQLDateTime(fsp=6), nullable=False),
            Column("price", Numeric(20, 8), nullable=False),
            Column("quantity", Numeric(20, 8), nullable=False),
            Column("quote_quantity", Numeric(20, 8), nullable=False),
            Column("is_buyer_maker", Integer, nullable=False),
            Column("order_id", BigInteger),
            Column("commission", Numeric(20, 8)),
            Column("commission_asset", String(20)),
            Column("trade_time", MySQLDateTime(fsp=6), nullable=False),
            Column("extracted_at", MySQLDateTime(fsp=6), nullable=False),
            Column("extractor_version", String(20), nullable=False),
            Column("source", String(50), nullable=False),
            UniqueConstraint("symbol", "trade_id", name="idx_trades_symbol_trade_id"),
            Index("idx_trades_symbol_timestamp", "symbol", "timestamp"),
        )

        # 2026-09-20 — cio_decisions: the permanent, unbounded historic copy.
        # Mongo `cio_decisions` was cut to a 1-day TTL (see
        # constants.CIO_DECISIONS_TTL_SECONDS) since it has confirmed
        # readers that only need a bounded recent window; this table is the
        # forever archive, dual-written by `decision_consumer.py._persist`.
        # `decision_id` is the natural PK (CIO already assigns it before
        # publishing — same cross-service identifier contract Mongo uses),
        # so no synthetic id/auto-increment is needed. Self-managed (like
        # `daily_pnl` above): self-heals via metadata.create_all() on every
        # connect(), no manual migration step required for it to exist.
        self.tables["cio_decisions"] = Table(
            "cio_decisions",
            self.metadata,
            Column("decision_id", String(128), primary_key=True),
            Column("strategy_id", String(128), nullable=False),
            Column("timestamp", DateTime, nullable=False),
            Column("symbol", String(20)),
            Column("action", String(20)),
            Column("price", Numeric(20, 8)),
            Column("quantity", Numeric(20, 8)),
            Column("confidence", Numeric(6, 5)),
            Column("source", String(50)),
            Column("reasoning", JSON),
            Column("subject", String(150)),
            Column("payload", JSON),
            Column("received_at", DateTime, nullable=False),
            Index("idx_cio_decisions_strategy_timestamp", "strategy_id", "timestamp"),
            Index("idx_cio_decisions_timestamp", "timestamp"),
        )

        # Durable audit copies for event streams. MongoDB remains the primary
        # consumer store; these tables are self-managed permanent archives.
        event_table_args = {
            "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci",
        }
        self.tables["execution_events"] = Table(
            "execution_events",
            self.metadata,
            Column("event_key", String(191), primary_key=True),
            Column("decision_id", String(128), nullable=False),
            Column("strategy_id", String(128), nullable=False),
            Column("order_id", String(128), nullable=False),
            Column("event_type", String(32), nullable=False),
            Column("timestamp", MySQLDateTime(fsp=6), nullable=False),
            Column("reason", Text),
            Column("symbol", String(32)),
            Column("side", String(16)),
            Column("qty", Numeric(20, 8)),
            Column("fill_qty", Numeric(20, 8)),
            Column("fill_quantity", Numeric(20, 8)),
            Column("price", Numeric(20, 8)),
            Column("fill_price", Numeric(20, 8)),
            Column("fill_time", MySQLDateTime(fsp=6)),
            Column("fee", Numeric(20, 8)),
            Column("fee_asset", String(16)),
            Column("pnl", Numeric(20, 8)),
            Column("subject", String(255)),
            Column("payload", JSON, nullable=False),
            Column("received_at", MySQLDateTime(fsp=6), nullable=False),
            Index(
                "idx_execution_events_decision_timestamp", "decision_id", "timestamp"
            ),
            Index(
                "idx_execution_events_strategy_timestamp", "strategy_id", "timestamp"
            ),
            # petrosa-data-manager#823: the round book reads every strategy's fills in a window.
            Index("idx_execution_events_type_timestamp", "event_type", "timestamp"),
            **event_table_args,
        )
        # dm#841: LLM gateway call records; Mongo llm_call_records is the operational copy.
        self.tables["llm_call_records"] = Table(
            "llm_call_records",
            self.metadata,
            Column("record_key", String(191), primary_key=True),
            Column("request_id", String(128), nullable=False),
            Column("attempt_no", Integer, nullable=False),
            Column("caller", String(64), nullable=False),
            Column("priority_class", String(32), nullable=False),
            Column("model_alias", String(64), nullable=False),
            Column("provider_model", String(128)),
            Column("decision_id", String(128)),
            Column("investigation_id", String(128)),
            Column("prompt_version", String(64)),
            Column("started_at", MySQLDateTime(fsp=6), nullable=False),
            Column("queue_wait_ms", Float),
            Column("latency_ms", Float, nullable=False),
            Column("outcome", String(16), nullable=False),
            Column("provider_status", Integer),
            Column("prompt_tokens", Integer),
            Column("completion_tokens", Integer),
            Column("received_at", MySQLDateTime(fsp=6), nullable=False),
            Index("idx_llm_call_records_caller_started", "caller", "started_at"),
            Index("idx_llm_call_records_alias_started", "model_alias", "started_at"),
            Index("idx_llm_call_records_decision", "decision_id"),
            **event_table_args,
        )
        self.tables["pnl_events"] = Table(
            "pnl_events",
            self.metadata,
            Column("event_key", String(191), primary_key=True),
            Column("decision_id", String(128), nullable=False),
            Column("strategy_id", String(128), nullable=False),
            Column("timestamp", MySQLDateTime(fsp=6), nullable=False),
            Column("pnl_kind", String(32), nullable=False),
            Column("realized_pnl_usd", Numeric(20, 8)),
            Column("unrealized_pnl_usd", Numeric(20, 8)),
            Column("currency", String(16)),
            Column("order_id", String(128)),
            Column("position_id", String(128)),
            Column("subject", String(255)),
            Column("payload", JSON, nullable=False),
            Column("received_at", MySQLDateTime(fsp=6), nullable=False),
            Index("idx_pnl_events_decision_timestamp", "decision_id", "timestamp"),
            **event_table_args,
        )

        self.tables["intents"] = Table(
            "intents",
            self.metadata,
            Column("intent_id", String(191), primary_key=True),
            Column("strategy_id", String(128), nullable=False),
            Column("timestamp", MySQLDateTime(fsp=6), nullable=False),
            Column("decision_id", String(128)),
            Column("symbol", String(32)),
            Column("action", String(32)),
            Column("confidence", Numeric(8, 6)),
            Column("subject", String(255)),
            Column("payload", JSON, nullable=False),
            Column("received_at", MySQLDateTime(fsp=6), nullable=False),
            Index("idx_intents_decision_timestamp", "decision_id", "timestamp"),
            **event_table_args,
        )
        self.tables["alerts"] = Table(
            "alerts",
            self.metadata,
            Column("alert_key", String(191), primary_key=True),
            Column("category", String(128), nullable=False),
            Column("severity", String(32), nullable=False),
            Column("subsystem", String(64)),
            Column("strategy_id", String(128)),
            Column("message", Text),
            Column("decision_id", String(128)),
            Column("timestamp", MySQLDateTime(fsp=6), nullable=False),
            Column("delivery_state", String(32), nullable=False),
            Column("payload", JSON, nullable=False),
            Column("delivery_attempts", JSON, nullable=False),
            Column("dedupe_key", String(191), nullable=False),
            Column("summarized_ids", JSON, nullable=False),
            Column("created_at", MySQLDateTime(fsp=6), nullable=False),
            Index("idx_alerts_timestamp", "timestamp"),
            **event_table_args,
        )

        # Create all tables
        if self.engine is not None:
            self.metadata.create_all(self.engine)
            # create_all does not add indexes to an existing table: create these explicitly.
            for index in self.tables["execution_events"].indexes:
                if index.name in (
                    "idx_execution_events_strategy_timestamp",
                    "idx_execution_events_type_timestamp",
                ):
                    try:
                        with self.engine.begin() as connection:
                            # Fail fast instead of queueing the dual-writes behind a metadata lock
                            # (lock_wait_timeout defaults to a year); the next start retries.
                            connection.execute(
                                sa.text("SET SESSION lock_wait_timeout = 5")
                            )
                            index.create(connection, checkfirst=True)
                    except Exception as exc:
                        # Another pod building the same index at startup (a race on checkfirst) or
                        # a slow build must not stop this pod: the index is an optimisation.
                        logger.warning(
                            "MySQL index %s not created now: %s", index.name, exc
                        )
            logger.info("MySQL tables created/verified")

    def _create_klines_table(
        self, interval: str, collection_name: str | None = None
    ) -> "Table":
        """Create or reflect a klines table for specific interval."""
        with self._tables_lock:
            return self._create_klines_table_locked(interval, collection_name)

    def _create_klines_table_locked(
        self, interval: str, collection_name: str | None = None
    ) -> "Table":
        """Create or reflect a klines table while holding the cache lock."""
        # Map binance interval to table suffix (e.g., 1h -> h1)
        suffix = interval
        if interval.endswith("m"):
            suffix = f"m{interval[:-1]}"
        elif interval.endswith("h"):
            suffix = f"h{interval[:-1]}"
        elif interval.endswith("d"):
            suffix = f"d{interval[:-1]}"

        physical_table_name = f"klines_{suffix}"
        # Use requested collection name as the Table object name if provided
        object_name = collection_name or physical_table_name

        if object_name in self.tables:
            return self.tables[object_name]

        table = Table(
            physical_table_name,
            self.metadata,
            Column("id", String(64), nullable=False),
            Column("symbol", String(20), nullable=False),
            Column("timestamp", DateTime, nullable=False),
            Column("open_time", DateTime, nullable=False),
            Column("close_time", DateTime, nullable=False),
            Column("interval", String(10), nullable=False),
            Column("open_price", Numeric(20, 8), nullable=False),
            Column("high_price", Numeric(20, 8), nullable=False),
            Column("low_price", Numeric(20, 8), nullable=False),
            Column("close_price", Numeric(20, 8), nullable=False),
            Column("volume", Numeric(20, 8), nullable=False),
            Column("quote_asset_volume", Numeric(20, 8), nullable=False),
            Column("number_of_trades", Integer, nullable=False),
            Column("taker_buy_base_asset_volume", Numeric(20, 8), nullable=False),
            Column("taker_buy_quote_asset_volume", Numeric(20, 8), nullable=False),
            Column("price_change", Numeric(20, 8), nullable=True),
            Column("price_change_percent", Numeric(10, 4), nullable=True),
            Column("extracted_at", DateTime, nullable=False),
            Column("extractor_version", String(20), nullable=False),
            Column("source", String(50), nullable=False),
            PrimaryKeyConstraint("symbol", "timestamp"),
            UniqueConstraint("id", name=f"uq_{physical_table_name}_id"),
            extend_existing=True,
        )

        self.tables[object_name] = table
        if self.engine is not None:
            table.create(self.engine, checkfirst=True)
            logger.info(
                f"Created/Verified table: {physical_table_name} (mapped to {object_name})"
            )
        return table

    def _time_column(self, table: "Table") -> Any:
        """Return the column used for time-range filtering/ordering.

        Most reflected tables (klines, market data) use a literal
        ``timestamp`` column. Others — e.g. ``positions``, whose schema
        (petrosa_k8s/k8s/tradeengine/mysql-schema-job.yaml) declares
        ``entry_time DATETIME NOT NULL`` with no ``timestamp`` column at
        all — do not. ``query_range``/``query_latest``/``get_record_count``
        previously hardcoded ``table.c.timestamp`` unconditionally, so any
        call against the ``positions`` collection raised
        ``KeyError: 'timestamp'`` on every single invocation (100%
        reproducible, ~7.8/min in production traffic). Fall back through
        known time-column aliases instead of a hardcoded per-collection
        allowlist so any current or future reflected table keeps working.
        """
        for candidate in ("timestamp", "entry_time", "created_at"):
            if candidate in table.c:
                return table.c[candidate]
        raise DatabaseError(
            f"Table {table.name!r} has no recognized time column "
            f"(tried: timestamp, entry_time, created_at)"
        )

    def _get_table(self, collection: str) -> "Table":
        """Get table object for collection. Dynamically create or reflect."""
        with self._tables_lock:
            return self._get_table_locked(collection)

    def _get_table_locked(self, collection: str) -> "Table":
        """Resolve a table while holding the cache lock."""
        if collection in self.tables:
            return self.tables[collection]

        # Handle klines tables specially (e.g., klines_1h -> maps to physical klines_h1)
        if collection.startswith("klines_"):
            suffix = collection.replace("klines_", "")
            interval = suffix
            # Detect if it's already in financial style (e.g. h1) or binance style (e.g. 1h)
            if any(suffix.startswith(x) for x in ["m", "h", "d"]):
                # Already financial style (m15, h1, etc.)
                if suffix.startswith("m"):
                    interval = f"{suffix[1:]}m"
                elif suffix.startswith("h"):
                    interval = f"{suffix[1:]}h"
                elif suffix.startswith("d"):
                    interval = f"{suffix[1:]}d"

            return self._create_klines_table(interval, collection_name=collection)

        # Try to reflect the table dynamically if it exists in the database
        try:
            engine = self._ensure_connected()
            # Check if table already exists in metadata before creating new Table object
            if collection in self.metadata.tables:
                table = self.metadata.tables[collection]
            else:
                table = Table(collection, self.metadata, autoload_with=engine)

            self.tables[collection] = table
            logger.info(f"Dynamically reflected table: {collection}")
            return table
        except Exception as e:
            logger.error(f"Failed to reflect table {collection}: {e}")
            raise DatabaseError(
                f"Unknown collection or failed to reflect: {collection}"
            )

    def _select_table_columns(
        self, table: "Table", columns: Sequence[str] | None
    ) -> Any:
        if columns is None:
            return select(table)

        resolved = [table.c[name] for name in columns if name in table.c]
        if not resolved:
            logger.warning(
                "No requested columns exist on table %s; selecting all columns",
                table.name,
            )
            return select(table)
        return select(*resolved)

    def get_column_names(self, collection: str) -> set[str]:
        """Return the reflected column names for a collection."""
        return set(self._get_table(collection).c.keys())

    def _record_ignored_field(self, collection: str, field: str) -> None:
        """Record an ignored field and warn once for each collection/field pair."""
        try:
            from data_manager.api.middleware import metrics as _metrics

            counter = getattr(_metrics, "MYSQL_WRITE_IGNORED", None)
            if counter is not None:
                counter.labels(collection=collection, reason="unknown_field").inc()
        except Exception:  # pragma: no cover - metrics must never break writes
            logger.debug("Failed to record ignored-field metric", exc_info=True)

        key = (collection, field)
        with _IGNORED_FIELD_WARNINGS_LOCK:
            should_warn = key not in _IGNORED_FIELD_WARNINGS
            if should_warn:
                _IGNORED_FIELD_WARNINGS.add(key)
        if should_warn:
            logger.warning(
                "Ignoring unknown MySQL update field %s for collection %s",
                field,
                collection,
            )

    @staticmethod
    def _normalize_temporal_value(value: Any, column: Any) -> Any:
        """Convert temporal values to the naive UTC representation MySQL expects."""
        if not isinstance(column.type, DateTime):
            return value
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except (TypeError, ValueError) as exc:
                raise TemporalValueError(
                    f"Invalid datetime for column {column.name!r}: {value!r}"
                ) from exc
        else:
            return value
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
        return parsed

    def _count_insert_warnings(self, conn: Any, collection: str) -> None:
        """Count SHOW WARNINGS rows after INSERT IGNORE (coerced values); never raise.

        The reason=warning counter keeps its total. A second counter splits the
        non-1062 warnings by MySQL code, and two collections also log them.
        """
        try:
            rows = conn.execute(sa.text("SHOW WARNINGS")).fetchall()
            # Code 1062 is a plain duplicate, already counted by _record_ignored_insert.
            kept = [r for r in rows if int(r[1]) != 1062]
            if not kept:
                return
            from data_manager.api.middleware import metrics as _metrics

            _metrics.MYSQL_WRITE_IGNORED.labels(
                collection=collection, reason="warning"
            ).inc(len(kept))
            by_code = Counter(int(r[1]) for r in kept)
            for code, n in by_code.items():
                _metrics.MYSQL_WRITE_WARNINGS.labels(
                    collection=collection, code=str(code)
                ).inc(n)
            if collection in _WARNING_LOG_COLLECTIONS:
                first_message: dict[int, str] = {}
                for r in kept:
                    first_message.setdefault(int(r[1]), str(r[2]))
                for code, message in first_message.items():
                    _log_insert_warning(collection, code, message)
        except Exception:  # pragma: no cover - metrics must never break writes
            logger.debug("SHOW WARNINGS count failed", exc_info=True)

    @staticmethod
    def _normalize_numeric_value(value: Any, column: Any) -> Any:
        """Round a float or Decimal to the column's DECIMAL scale (MySQL's half-up rule).

        A float tail past the scale (0.0010999896395939139 into DECIMAL(20,8)) makes MySQL
        warn 1265 'Data truncated' and, in strict mode, reject the row. Rounding here stores
        the value MySQL would have stored. Numeric strings are rounded too. ints, None, bools,
        NaN/inf, non-numeric strings and columns without a scale pass through unchanged.
        """
        scale = getattr(column.type, "scale", None)
        if not isinstance(column.type, Numeric) or scale is None:
            return value
        if isinstance(value, bool) or not isinstance(value, float | Decimal | str):
            return value
        try:
            # repr() gives the shortest decimal that round-trips the float, not its binary tail.
            number = Decimal(repr(value) if isinstance(value, float) else value)
            if not number.is_finite():
                return value
            # MySQL's widest DECIMAL is 65 digits; the default context (28) rejects wide values.
            return number.quantize(
                Decimal(1).scaleb(-scale),
                rounding=ROUND_HALF_UP,
                context=Context(prec=65),
            )
        except InvalidOperation:  # not a number, or too many digits for the column
            return value

    @classmethod
    def _normalize_value(cls, value: Any, column: Any) -> Any:
        """Apply the temporal and numeric normalisations for one column."""
        return cls._normalize_numeric_value(
            cls._normalize_temporal_value(value, column), column
        )

    def _record_ignored_insert(self, collection: str, count: int) -> None:
        """Record rows skipped by INSERT IGNORE without affecting the write."""
        if count <= 0:
            return
        try:
            from data_manager.api.middleware import metrics as _metrics

            counter = getattr(_metrics, "MYSQL_WRITE_IGNORED", None)
            if counter is not None:
                counter.labels(collection=collection, reason="duplicate").inc(count)
        except Exception:  # pragma: no cover - metrics must never break writes
            logger.debug("Failed to record ignored-insert metric", exc_info=True)

    def write(
        self,
        model_instances: list[BaseModel],
        collection: str,
        *,
        insert_only: bool = False,
        natural_key: str | Sequence[str] | None = None,
        data_errors_spare_breaker: bool = False,
    ) -> WriteResult:
        """Write model instances to MySQL with retry + circuit breaker.

        ``data_errors_spare_breaker=True`` (the execution_events re-copy job) keeps an error caused
        by the row's own data (`is_permanent_data_error`) out of the shared breaker's count, so a run
        of poison rows cannot open it for the live writers. Other errors count as always.

        Returns a :class:`WriteResult` carrying explicit ``inserted`` /
        ``duplicates`` / ``failed`` counts so callers can distinguish
        "all-duplicates" from "wrote nothing because it failed" (resolves
        petrosa-data-manager#213 AC2.3). ``WriteResult`` is an ``int``
        subclass valued at ``inserted``, preserving backward compatibility
        for callers that compare the result against a plain integer.

        ``insert_only=True`` never changes an existing row: the caller names the
        ``natural_key`` column (``("symbol", "trade_id")`` for trades, ``event_key`` for
        execution_events) or tuple of columns (``(symbol, timestamp)`` for klines)
        and a collision runs ``natural_key = table.natural_key``,
        a true no-op, so a surrogate primary key such as ``id`` is never rewritten.
        MySQL reports a no-op duplicate as one affected row under the client's
        FOUND_ROWS flag, so the duplicates are counted with a ``SELECT COUNT(*)``
        of the batch keys before the insert instead of from ``rowcount``.

        Retry semantics (per #213 F1):
            * Transient errors (lost connection, deadlock, lock-wait timeout)
              are retried with backoff INSIDE the circuit breaker call. Each
              *exhausted* retry cycle counts as one breaker failure — the
              breaker still opens after ``failure_threshold`` exhausted
              cycles, not 5×3 raw underlying errors.
            * ``IntegrityError`` is NOT retried (#213 AC2.2). The insert-only
              path uses a no-op duplicate update, while the legacy default
              path retains ``INSERT IGNORE`` for its existing callers.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        if not model_instances:
            return WriteResult(0, 0, 0, 0)
        if insert_only and not natural_key:
            raise ValueError("insert_only writes need the natural_key column name")

        # Prepare records once outside the retry loop so a retry never
        # mutates a payload that the previous attempt already normalized.
        table = self._get_table(collection)
        key_names = (
            (natural_key,) if isinstance(natural_key, str) else tuple(natural_key or ())
        )
        missing = [name for name in key_names if name not in table.c]
        if insert_only and missing:
            raise ValueError(f"{collection} has no natural_key column {missing[0]!r}")
        records: list[dict[str, Any]] = []
        for instance in model_instances:
            record = instance.model_dump(
                mode="json" if collection in {"intents", "alerts"} else "python"
            )
            if collection == "alerts" and hasattr(instance, "make_id"):
                record["alert_key"] = instance.make_id()
            if collection == "execution_events" and "event_key" not in record:
                record["event_key"] = f"{record['order_id']}:{record['event_type']}"
            elif collection == "pnl_events" and "event_key" not in record:
                timestamp = record["timestamp"]
                if isinstance(timestamp, datetime):
                    timestamp_micro = int(timestamp.timestamp() * 1_000_000)
                else:
                    timestamp_micro = int(
                        datetime.fromisoformat(str(timestamp)).timestamp() * 1_000_000
                    )
                record["event_key"] = (
                    f"{record['decision_id']}:{record['pnl_kind']}:{timestamp_micro}"
                )
            if "id" in table.c and not record.get("id"):
                if isinstance(table.c["id"].type, sa.Integer):
                    # Auto-increment integer PK (e.g. the reflected `signals`
                    # table, `id int(11) auto_increment`) — never inject a
                    # value here; a UUID string would violate the column
                    # type. Drop the falsy placeholder so MySQL assigns it.
                    record.pop("id", None)
                else:
                    record["id"] = str(uuid.uuid4())
            for key, value in record.items():
                if key in table.c:
                    record[key] = self._normalize_value(value, table.c[key])
            records.append(record)
        total = len(records)

        # klines tables carry `extracted_at`; use ON DUPLICATE KEY UPDATE to
        # avoid MySQL 5.x gap-lock contention that INSERT IGNORE causes on
        # unique-index conflicts (petrosa-data-manager#231).
        uses_on_dup_key = not insert_only and (
            "extracted_at" in table.c
            or collection
            in {
                "execution_events",
                "pnl_events",
            }
        )

        batch_keys = (
            [
                tuple(record[name] for name in key_names)
                if len(key_names) > 1
                else record[key_names[0]]
                for record in records
            ]
            if insert_only
            else []
        )
        existing_rows = 0

        def _write_attempt() -> int:
            """Single write attempt — returns rowcount or raises."""
            nonlocal existing_rows
            from sqlalchemy.dialects.mysql import insert as mysql_insert

            engine = self._ensure_connected()
            with engine.connect() as conn:
                trans = conn.begin()
                try:
                    if insert_only:
                        existing_rows = int(
                            conn.execute(
                                sa.select(sa.func.count())
                                .select_from(table)
                                .where(
                                    sa.tuple_(*(table.c[n] for n in key_names)).in_(
                                        set(batch_keys)
                                    )
                                    if len(key_names) > 1
                                    else table.c[key_names[0]].in_(set(batch_keys))
                                )
                            ).scalar()
                            or 0
                        )
                    if uses_on_dup_key or insert_only:
                        ins = mysql_insert(table)
                        if insert_only:
                            # The column set to itself: a duplicate changes nothing.
                            stmt = ins.on_duplicate_key_update(
                                **{key_names[0]: table.c[key_names[0]]}
                            )
                        elif collection in {"execution_events", "pnl_events"}:
                            updates = {
                                column.name: getattr(ins.inserted, column.name)
                                for column in table.columns
                                if not column.primary_key
                            }
                            stmt = ins.on_duplicate_key_update(**updates)
                        else:
                            stmt = ins.on_duplicate_key_update(
                                extracted_at=ins.inserted.extracted_at
                            )
                    else:
                        stmt = table.insert().prefix_with("IGNORE")
                    result = conn.execute(stmt, records)
                    if (
                        not (uses_on_dup_key or insert_only)
                        and getattr(getattr(conn, "dialect", None), "name", "")
                        == "mysql"
                    ):
                        self._count_insert_warnings(conn, collection)
                    trans.commit()
                    return int(result.rowcount or 0)
                except Exception:
                    trans.rollback()
                    raise

        def _write_with_retry() -> int:
            try:
                return retry_transient(_write_attempt)
            except IntegrityError:
                # Non-transient: FK violation / NOT NULL / similar.
                # The default upsert and insert-only duplicate paths absorb
                # duplicate-key collisions without raising here.
                logger.warning(
                    "Integrity error writing to %s — not a duplicate (absorbed by upsert/ignore)",
                    collection,
                )
                raise
            except DatabaseError:
                raise
            except Exception as exc:
                raise DatabaseError(f"Error in MySQL write: {exc}") from exc

        try:
            if data_errors_spare_breaker:
                rowcount = self.circuit_breaker.call_neutral(
                    _write_with_retry, is_permanent_data_error
                )
            else:
                rowcount = self.circuit_breaker.call(_write_with_retry)
        except IntegrityError:
            self._record_write_failure(collection, "integrity_error")
            return WriteResult(inserted=0, duplicates=0, failed=total, ignored_count=0)
        except DatabaseError:
            self._record_write_failure(collection, "database_error")
            raise
        except Exception:
            # CircuitBreakerOpenError + truly unexpected — let the HTTP
            # boundary classify; still count the failure for observability.
            self._record_write_failure(collection, "circuit_or_unknown")
            raise

        if uses_on_dup_key:
            # ON DUPLICATE KEY UPDATE: MySQL reports 1 per insert, 2 per update.
            # duplicates = rowcount - total; inserts = total - duplicates.
            duplicates = max(0, rowcount - total)
            ignored_count = 0
        elif insert_only:
            # rowcount is unusable here (FOUND_ROWS makes a no-op duplicate report 1): keys already
            # stored plus keys repeated inside the batch are the duplicates.
            duplicates = (total - len(set(batch_keys))) + existing_rows
            ignored_count = 0
        else:
            # Legacy INSERT IGNORE: MySQL reports 1 per insert, 0 per ignored duplicate.
            duplicates = max(0, total - rowcount)
            ignored_count = duplicates
            self._record_ignored_insert(collection, ignored_count)
        inserts = total - duplicates
        return WriteResult(
            inserted=inserts,
            duplicates=duplicates,
            failed=0,
            ignored_count=ignored_count,
        )

    def _record_write_failure(self, collection: str, reason: str) -> None:
        """Increment the write-failure counter — fire-and-forget; never raise."""
        try:
            from data_manager.api.middleware import metrics as _metrics

            counter = getattr(_metrics, "MYSQL_WRITE_FAILURES", None)
            if counter is not None:
                counter.labels(
                    database="mysql", collection=collection, reason=reason
                ).inc()
        except Exception:  # pragma: no cover - metrics must never break writes
            logger.debug("Failed to record write-failure metric", exc_info=True)

    def _record_read_failure(self, collection: str, reason: str) -> None:
        """Increment the read-failure counter — fire-and-forget; never raise."""
        try:
            from data_manager.api.middleware import metrics as _metrics

            counter = getattr(_metrics, "MYSQL_READ_FAILURES", None)
            if counter is not None:
                counter.labels(
                    database="mysql", collection=collection, reason=reason
                ).inc()
        except Exception:  # pragma: no cover - metrics must never break reads
            logger.debug("Failed to record read-failure metric", exc_info=True)

    def _read_with_resilience(self, collection: str, operation: str, read_attempt):
        """Run one read cycle with retry and circuit-breaker protection."""
        max_retries = max(0, constants.DB_RECONNECT_MAX_ATTEMPTS - 1)
        try:
            return self.circuit_breaker.call(
                lambda: retry_transient(
                    read_attempt,
                    max_retries=max_retries,
                    backoff_base=float(constants.DB_RECONNECT_BACKOFF_BASE),
                )
            )
        except Exception as exc:
            reason = (
                "circuit_or_unknown"
                if exc.__class__.__name__ == "CircuitBreakerOpenError"
                else "database_error"
            )
            self._record_read_failure(collection, reason)
            if isinstance(exc, DatabaseError):
                raise
            raise DatabaseError(
                f"Failed to {operation} from {collection}: {exc}"
            ) from exc

    def existing_trade_keys(self, trade_ids: Sequence[int]) -> set[tuple[str, int]]:
        """Return the ``(symbol, trade_id)`` pairs MySQL stores for these trade ids.

        ``trades`` is unique on ``(symbol, trade_id)`` (migration 021). Rows still on the old global
        ``trade_id`` index (before 021 runs) can make an insert-only "duplicate" another symbol's row, so callers
        compare the exact pair before trusting the copy.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")
        table = self._get_table("trades")
        engine = self._ensure_connected()
        with engine.connect() as conn:
            rows = conn.execute(
                sa.select(table.c.symbol, table.c.trade_id).where(
                    table.c.trade_id.in_(set(trade_ids))
                )
            ).all()
        return {(str(row[0]), int(str(row[1]))) for row in rows}

    def write_batch(
        self,
        model_instances: list[BaseModel],
        collection: str,
        batch_size: int = 1000,
        *,
        insert_only: bool = False,
        natural_key: str | Sequence[str] | None = None,
    ) -> WriteResult:
        """Write model instances in batches, aggregating per-batch counts."""
        inserted = 0
        duplicates = 0
        ignored_count = 0
        failed = 0

        for i in range(0, len(model_instances), batch_size):
            batch = model_instances[i : i + batch_size]
            result = self.write(
                batch, collection, insert_only=insert_only, natural_key=natural_key
            )
            inserted += result.inserted
            duplicates += result.duplicates
            ignored_count += result.ignored_count
            failed += result.failed

            if i + batch_size < len(model_instances):
                logger.debug(
                    "Written batch %d: %d inserted / %d duplicates / %d failed to %s",
                    i // batch_size + 1,
                    result.inserted,
                    result.duplicates,
                    result.failed,
                    collection,
                )

        return WriteResult(
            inserted=inserted,
            duplicates=duplicates,
            failed=failed,
            ignored_count=ignored_count,
        )

    def persist_trading_state(
        self, collection: str, data: dict[str, Any], version: int
    ) -> None:
        from sqlalchemy.dialects.mysql import insert as mysql_insert

        from data_manager.db.repositories.ledger_adjustments_repository import (
            POSITION_MUTABLE_COLUMNS,
        )

        if collection not in {"positions", "daily_pnl"} or version < 1:
            raise ValueError("invalid trading state copy")
        table = self._get_table(collection)
        versions = self._get_table("trading_state_mysql_versions")
        key = "date" if collection == "daily_pnl" else "position_id"
        copy_key = hashlib.sha256(f"{collection}:{data[key]}".encode()).hexdigest()
        values = {
            name: self._normalize_value(value, table.c[name])
            for name, value in data.items()
            if name in table.c
        }

        def persist() -> None:
            with self._ensure_connected().begin() as conn:
                condition = table.c[key] == values[key]
                existing = (
                    conn.execute(select(table).where(condition).with_for_update())
                    .mappings()
                    .first()
                )
                if existing and (
                    existing[key] != values[key]
                    or ("id" in values and values["id"] != existing.get("id"))
                ):
                    raise DatabaseError(
                        "trading state identity conflicts with stored row"
                    )
                ins = mysql_insert(versions).values(copy_key=copy_key, version=0)
                conn.execute(ins.on_duplicate_key_update(copy_key=versions.c.copy_key))
                current = conn.execute(
                    select(versions.c.version)
                    .where(versions.c.copy_key == copy_key)
                    .with_for_update()
                ).scalar_one()
                if current >= version:
                    if existing is None:
                        raise DatabaseError("committed trading state target is missing")
                    return
                if existing:
                    updates = {
                        name: value
                        for name, value in values.items()
                        if name not in {key, "id"}
                    }
                    if (
                        collection == "positions"
                        and existing.get("status") == "superseded"
                    ):
                        for name in POSITION_MUTABLE_COLUMNS:
                            updates.pop(name, None)
                    if updates:
                        conn.execute(table.update().where(condition).values(**updates))
                else:
                    inserted = dict(values)
                    if "id" in table.c and isinstance(table.c.id.type, sa.Integer):
                        inserted.pop("id", None)
                    elif "id" in table.c and "id" not in inserted:
                        inserted["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, copy_key))
                    if collection == "daily_pnl":
                        now = datetime.now(UTC).replace(tzinfo=None)
                        inserted.setdefault("created_at", now)
                        inserted.setdefault("updated_at", now)
                    conn.execute(table.insert().values(**inserted))
                conn.execute(
                    versions.update()
                    .where(versions.c.copy_key == copy_key)
                    .values(version=version)
                )

        self.circuit_breaker.call(persist)

    def update(
        self, collection: str, filter_dict: dict[str, Any], data: dict[str, Any]
    ) -> int:
        """Update existing rows in MySQL matching ``filter_dict`` with ``data``.

        Unlike :meth:`write` (INSERT / ON DUPLICATE KEY UPDATE / INSERT IGNORE,
        keyed by the table's unique index), this issues a genuine
        ``UPDATE ... WHERE`` built from equality conditions on ``filter_dict``.
        Required so ``PUT /api/v1/mysql/{collection}`` (``generic.py::update_records``)
        actually persists changes to existing rows instead of only mutating an
        in-memory copy that is discarded (petrosa-data-manager#262).

        Args:
            collection: Table name.
            filter_dict: Equality conditions identifying rows to update. Keys
                that don't match a column on the table are ignored.
            data: Column values to set. Keys that don't match a column on the
                table are ignored.

        Returns:
            Number of rows updated (SQL rowcount).

        Raises:
            DatabaseError: If not connected, if ``filter_dict`` yields no usable
                equality conditions against the table's columns (refuses to run
                an unconditional UPDATE that would touch every row), or if the
                update ultimately fails after retries.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        table = self._get_table(collection)

        conditions = []
        for key, value in filter_dict.items():
            if key.startswith("$") or isinstance(value, dict):
                raise DatabaseError(
                    "update() refused: filter must be a flat equality match, "
                    f"got operator-like entry {key!r}: {value!r}"
                )
            if key not in table.c:
                logger.warning(
                    "update() filter column %s does not exist on %s; 0 rows match",
                    key,
                    collection,
                )
                return 0
            conditions.append(table.c[key] == value)

        if not conditions:
            raise DatabaseError("update() refused: empty filter")

        values: dict[str, Any] = {}
        for key, value in data.items():
            if key not in table.c:
                self._record_ignored_field(collection, key)
                continue
            value = self._normalize_value(value, table.c[key])
            values[key] = value

        if not values:
            return 0

        def _update_attempt() -> int:
            engine = self._ensure_connected()
            with engine.connect() as conn:
                trans = conn.begin()
                try:
                    stmt = table.update().where(and_(*conditions)).values(**values)
                    result = conn.execute(stmt)
                    trans.commit()
                    return int(result.rowcount or 0)
                except Exception:
                    trans.rollback()
                    raise

        def _update_with_retry() -> int:
            try:
                return retry_transient(_update_attempt)
            except IntegrityError:
                logger.warning("Integrity error updating %s — not retried", collection)
                raise
            except DatabaseError:
                raise
            except Exception as exc:
                raise DatabaseError(f"Error in MySQL update: {exc}") from exc

        try:
            return self.circuit_breaker.call(_update_with_retry)
        except IntegrityError:
            self._record_write_failure(collection, "integrity_error")
            raise
        except DatabaseError:
            self._record_write_failure(collection, "database_error")
            raise
        except Exception:
            self._record_write_failure(collection, "circuit_or_unknown")
            raise

    def query_range(
        self,
        collection: str,
        start: datetime,
        end: datetime,
        symbol: str | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
        descending: bool = False,
        columns: Sequence[str] | None = None,
        event_types: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Query records within time range.

        ``limit``/``offset``/``descending`` push the row cap and sort
        direction down to the database (petrosa-data-manager#331) instead of
        the caller fetching the full range and slicing it in Python. When
        ``limit`` is ``None`` the full range is returned, preserving the
        original behaviour for callers that still need every row (e.g. the
        cutover fallback path, analytics calculators).
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            table = self._get_table(collection)
            time_col = self._time_column(table)
            query = self._select_table_columns(table, columns).where(
                and_(time_col >= start, time_col < end)
            )

            if symbol:
                query = query.where(table.c.symbol == symbol)
            if event_types:
                query = query.where(table.c.event_type.in_(list(event_types)))

            query = query.order_by(time_col.desc() if descending else time_col)

            if limit is not None:
                query = query.limit(limit).offset(offset)

            def read_attempt():
                engine = self._ensure_connected()
                with engine.connect() as conn:
                    result = conn.execute(query)
                    return [dict(row._mapping) for row in result]

            return self._read_with_resilience(collection, "query range", read_attempt)
        except DatabaseError:
            raise
        except Exception as e:
            self._record_read_failure(collection, "database_error")
            raise DatabaseError(f"Failed to query range from {collection}: {e}") from e

    def query_latest(
        self,
        collection: str,
        symbol: str | None = None,
        limit: int = 1,
        *,
        columns: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Query most recent records."""
        if not self._connected:
            raise DatabaseError("Not connected to database")

        try:
            table = self._get_table(collection)
            time_col = self._time_column(table)
            query = self._select_table_columns(table, columns)
            if symbol:
                query = query.where(table.c.symbol == symbol)

            query = query.order_by(time_col.desc()).limit(limit)

            def read_attempt():
                engine = self._ensure_connected()
                with engine.connect() as conn:
                    result = conn.execute(query)
                    return [dict(row._mapping) for row in result]

            return self._read_with_resilience(collection, "query latest", read_attempt)
        except DatabaseError:
            raise
        except Exception as e:
            self._record_read_failure(collection, "database_error")
            raise DatabaseError(f"Failed to query latest from {collection}: {e}") from e

    def get_record_count(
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
            table = self._get_table(collection)
            time_col = self._time_column(table) if (start or end) else None
            query = select(func.count()).select_from(table)

            conditions = []
            if start:
                conditions.append(time_col >= start)
            if end:
                conditions.append(time_col < end)
            if symbol:
                conditions.append(table.c.symbol == symbol)

            if conditions:
                query = query.where(and_(*conditions))

            def read_attempt():
                engine = self._ensure_connected()
                with engine.connect() as conn:
                    result = conn.execute(query)
                    count = result.scalar()
                    return count if count is not None else 0

            return self._read_with_resilience(collection, "count records", read_attempt)
        except DatabaseError:
            raise
        except Exception as e:
            self._record_read_failure(collection, "database_error")
            raise DatabaseError(f"Failed to count records in {collection}: {e}") from e

    def delete(self, collection: str, filter_dict: dict[str, Any]) -> int:
        """Delete the rows matching a flat equality ``filter_dict``; return the count.

        Refuses an empty filter and operator-like entries. A filter key that
        is not a column matches no rows, so this returns 0 without deleting,
        as :meth:`find_paginated` does. Dropping that key from the WHERE
        clause, as :meth:`update` does, would delete more rows than asked
        (data-manager#378).
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")
        if not filter_dict:
            raise DatabaseError("delete() refused: empty filter")
        table = self._get_table(collection)
        conditions = []
        for key, value in filter_dict.items():
            if key.startswith("$") or isinstance(value, dict):
                raise DatabaseError(
                    "delete() refused: filter must be a flat equality match, "
                    f"got operator-like entry {key!r}: {value!r}"
                )
            if key not in table.c:
                logger.warning(
                    "delete() filter column %s does not exist on %s; 0 rows match",
                    key,
                    collection,
                )
                return 0
            conditions.append(table.c[key] == value)
        try:
            engine = self._ensure_connected()
            with engine.begin() as conn:
                result = conn.execute(delete(table).where(and_(*conditions)))
                return int(result.rowcount or 0)
        except SQLAlchemyError as e:
            self._record_write_failure(collection, "database_error")
            raise DatabaseError(f"Failed to delete from {collection}: {e}") from e

    def find_paginated(
        self,
        collection: str,
        *,
        filter_dict: dict[str, Any] | None = None,
        sort_list: list[tuple[str, int]] | None = None,
        limit: int = 100,
        offset: int = 0,
        columns: Sequence[str] | None = None,
        cursor: dict[str, Any] | None = None,
        include_cursor: bool = False,
        unique_sort: bool = False,
        include_total: bool = True,
    ) -> (
        tuple[list[dict[str, Any]], int]
        | tuple[list[dict[str, Any]], int, dict[str, Any] | None]
    ):
        """Query a table with filter/sort/limit/offset pushed to the driver.

        Resolves petrosa-data-manager#282: the generic query API previously
        loaded every row via ``query_range(start=datetime.min, end=
        datetime.max)`` and filtered/sorted/paginated the resulting Python
        list — response time scaled with table size instead of ``limit``.
        Here the equivalent ``WHERE``/``ORDER BY``/``LIMIT``/``OFFSET`` are
        executed by MySQL itself, and ``total`` comes from
        ``SELECT COUNT(*)`` rather than ``len(records)``.

        Args:
            collection: Table name.
            filter_dict: Flat equality filter (``{column: value}``). Operator
                keys/dict-valued entries are refused (mirrors :meth:`update`'s
                guard). A key that does not match any column on the table
                short-circuits to ``([], 0)`` — no row can ever match a
                nonexistent column, the same outcome the old in-memory
                ``_apply_filter`` produced for that case.
            sort_list: Ordered ``[(column, direction), ...]`` pairs, direction
                ``1`` = ascending, ``-1`` = descending. Entries naming a
                nonexistent column are skipped (the old ``_apply_sort`` never
                errored on an unknown key either — it just failed to
                differentiate order for it).
            limit: Max rows to return.
            offset: Rows to skip before collecting ``limit``.
            cursor: Keyset cursor from a previous page; implies ``unique_sort``.
            include_cursor: Return ``(records, total, next_cursor_data)``.
            unique_sort: Opt in to keyset pagination: the primary key is
                appended to the ORDER BY as a tiebreaker and one extra row is
                fetched to detect a next page. Off by default, so a plain
                sorted request keeps exactly the caller's ORDER BY and LIMIT.

        Returns:
            ``(records, total_count)`` — ``total_count`` reflects the full
            filtered set, not just the page returned. When ``include_total`` is
            false, the total is ``0`` and only the bounded page query runs.
        """
        if not self._connected:
            raise DatabaseError("Not connected to database")

        table = self._get_table(collection)

        conditions = []
        if filter_dict:
            for key, value in filter_dict.items():
                if key.startswith("$") or isinstance(value, dict):
                    raise DatabaseError(
                        "filter must be a flat equality match, "
                        f"got operator-like entry {key!r}: {value!r}"
                    )
                if key not in table.c:
                    return [], 0
                if isinstance(value, list | tuple | set | frozenset):
                    conditions.append(table.c[key].in_(value))
                else:
                    conditions.append(table.c[key] == value)
        keyset = unique_sort or (bool(cursor) and "sort" in cursor)
        effective_sort = list(sort_list or [])
        if keyset and effective_sort:
            primary_keys = [column.name for column in table.primary_key.columns]
            if primary_keys:
                effective_sort.extend(
                    (key, effective_sort[0][1])
                    for key in primary_keys
                    if key not in {field for field, _ in effective_sort}
                )
        if cursor:
            cursor_sort = [tuple(item) for item in cursor.get("sort", [])]
            cursor_values = cursor.get("values", [])
            if not cursor_sort:
                cursor_sort = [(cursor["field"], cursor["direction"])]
                cursor_values = [cursor["value"]]
            if (
                not table.primary_key.columns
                or cursor_sort != effective_sort
                or len(cursor_values) != len(cursor_sort)
            ):
                raise DatabaseError("cursor does not match the unique sort")
            normalized_values = []
            for (field, _), value in zip(cursor_sort, cursor_values, strict=True):
                if field == "timestamp" and isinstance(value, str):
                    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
                normalized_values.append(value)
            comparisons = []
            for index, (field, direction) in enumerate(cursor_sort):
                if field not in table.c:
                    raise DatabaseError("cursor field is not present in the table")
                value = normalized_values[index]
                prefix = [
                    table.c[name] == normalized_values[pos]
                    for pos, (name, _) in enumerate(cursor_sort[:index])
                ]
                boundary = (
                    table.c[field] > value if direction == 1 else table.c[field] < value
                )
                comparisons.append(and_(*prefix, boundary))
            conditions.append(or_(*comparisons))

        try:

            def read_attempt():
                engine = self._ensure_connected()
                with engine.connect() as conn:
                    total = 0
                    if include_total:
                        count_query = select(func.count()).select_from(table)
                        if conditions:
                            count_query = count_query.where(and_(*conditions))
                        total = conn.execute(count_query).scalar()

                    query = self._select_table_columns(table, columns)
                    if conditions:
                        query = query.where(and_(*conditions))
                    if effective_sort:
                        order_clauses = [
                            (
                                table.c[field].desc()
                                if direction == -1
                                else table.c[field].asc()
                            )
                            for field, direction in effective_sort
                            if field in table.c
                        ]
                        if order_clauses:
                            query = query.order_by(*order_clauses)
                    query = query.limit(
                        limit + 1 if keyset and effective_sort else limit
                    )
                    if not cursor:
                        query = query.offset(offset)

                    result = conn.execute(query)
                    records = [dict(row._mapping) for row in result]
                    has_next = len(records) > limit
                    if has_next:
                        records = records[:limit]
                    next_data = None
                    if keyset and has_next and effective_sort and records:
                        values = [records[-1].get(field) for field, _ in effective_sort]
                        next_data = {
                            "sort": effective_sort,
                            "values": values,
                        }
                    return records, int(total or 0), next_data

            result = self._read_with_resilience(
                collection, "query with pagination", read_attempt
            )
            return result if include_cursor else result[:2]
        except DatabaseError:
            raise
        except Exception as e:
            self._record_read_failure(collection, "database_error")
            raise DatabaseError(
                f"Failed to query {collection} with pagination: {e}"
            ) from e

    def ensure_indexes(self, collection: str) -> None:
        """Ensure indexes exist (handled during table creation)."""
        logger.info("Indexes already exist for table: %s", collection)

    def delete_range(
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
            table = self._get_table(collection)

            conditions = [table.c.timestamp >= start, table.c.timestamp < end]

            if symbol:
                conditions.append(table.c.symbol == symbol)

            stmt = delete(table).where(and_(*conditions))

            engine = self._ensure_connected()
            with engine.connect() as conn:
                trans = conn.begin()
                try:
                    result = conn.execute(stmt)
                    trans.commit()
                    return result.rowcount
                except Exception:
                    trans.rollback()
                    raise

        except Exception as e:
            raise DatabaseError(f"Failed to delete from {collection}: {e}") from e

    def _ensure_connected(self) -> "Engine":
        """Ensure the database engine is connected and return it."""
        if self.engine is None:
            raise DatabaseError("Database engine is not initialized")
        if not self._connected:
            raise DatabaseError("Database is not connected")
        return self.engine

    def get_server_status(self) -> dict[str, int]:
        """Read the connection counters needed for server-level monitoring."""
        engine = self._ensure_connected()
        with engine.connect() as conn:
            status_rows = conn.execute(sa.text("SHOW GLOBAL STATUS")).mappings().all()
            variable_rows = conn.execute(sa.text("SHOW VARIABLES")).mappings().all()
            try:
                process_rows = (
                    conn.execute(
                        sa.text(
                            "SELECT COMMAND, COUNT(*) AS connection_count "
                            "FROM information_schema.PROCESSLIST "
                            "WHERE USER = SUBSTRING_INDEX(CURRENT_USER(), '@', 1) "
                            "GROUP BY COMMAND"
                        )
                    )
                    .mappings()
                    .all()
                )
            except Exception as exc:
                process_rows = []
                logger.warning(
                    "MySQL account process list unavailable exception=%s message=%r",
                    type(exc).__name__,
                    str(exc),
                )

        required_fields = {
            "Threads_connected",
            "Max_used_connections",
            "Aborted_clients",
            "Aborted_connects",
            "max_user_connections",
            "wait_timeout",
        }
        values: dict[str, int] = {}
        invalid_values: list[tuple[str, object]] = []
        for row in [*status_rows, *variable_rows]:
            if not isinstance(row, Mapping):
                continue
            name_value = row.get("Variable_name")
            if name_value is None or "Value" not in row:
                continue
            name = str(name_value)
            if name not in required_fields:
                continue
            try:
                values[name] = int(row["Value"])
            except (TypeError, ValueError):
                invalid_values.append((name, row["Value"]))
        if invalid_values:
            logger.warning(
                "MySQL server status contained non-numeric values fields=%s",
                [name for name, _value in invalid_values],
            )
        result = {
            name: values[name]
            for name in (
                "Threads_connected",
                "Max_used_connections",
                "Aborted_clients",
                "Aborted_connects",
                "max_user_connections",
                "wait_timeout",
            )
            if name in values
        }
        if process_rows:
            total = 0
            idle = 0
            for row in process_rows:
                if not isinstance(row, Mapping):
                    continue
                try:
                    count = int(row["connection_count"])
                except (KeyError, TypeError, ValueError):
                    continue
                total += count
                if str(row.get("COMMAND", "")).lower() == "sleep":
                    idle += count
            result.update(
                {
                    "User_threads_connected": total,
                    "User_idle_connections": idle,
                    "User_active_connections": max(0, total - idle),
                }
            )
        return result


# ---------------------------------------------------------------------------
# Read-only introspection helpers (petrosa_k8s#794 storage-inventory audit)
#
# These module-level helpers DELIBERATELY bypass ``MySQLAdapter.connect()``
# because that method runs ``_create_tables()`` → ``metadata.create_all`` —
# DDL that would mutate the live schema before the audit issues its first
# read. The storage-inventory module imports these directly and never calls
# ``MySQLAdapter.connect()``; together with a ``SELECT``-only DB credential,
# this is the two-layer read-only guarantee from petrosa_k8s#794 AC2/AC10.
#
# Excluded from `information_schema` enumeration: ``mysql``, ``information_schema``,
# ``performance_schema``, ``sys`` — server-internal schemas the audit must not
# touch.
# ---------------------------------------------------------------------------

_SYSTEM_SCHEMAS = frozenset(
    {"mysql", "information_schema", "performance_schema", "sys"}
)


def list_schemas(engine: "Engine") -> list[str]:
    """Return non-system schema names via ``information_schema.SCHEMATA``."""
    stmt = sa.text(
        "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA ORDER BY SCHEMA_NAME"
    )
    with engine.connect() as conn:
        rows = conn.execute(stmt).fetchall()
    return [r[0] for r in rows if r[0] not in _SYSTEM_SCHEMAS]


def table_inventory(engine: "Engine", schema: str) -> list[dict[str, Any]]:
    """Return per-table size info for ``schema`` via ``information_schema.TABLES``.

    Each row carries ``TABLE_TYPE`` so callers can distinguish ``BASE TABLE``
    from ``VIEW`` and avoid double-counting view bytes in storage totals
    (petrosa_k8s#794 AC6). ``TABLE_ROWS`` is an InnoDB estimate — callers
    should label it approximate; ``DATA_LENGTH``/``INDEX_LENGTH`` are the
    storage verdict.
    """
    stmt = sa.text(
        """
        SELECT TABLE_NAME, TABLE_TYPE, TABLE_ROWS,
               COALESCE(DATA_LENGTH, 0) AS DATA_LENGTH,
               COALESCE(INDEX_LENGTH, 0) AS INDEX_LENGTH,
               CREATE_TIME, UPDATE_TIME
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = :schema
        ORDER BY TABLE_NAME
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(stmt, {"schema": schema}).mappings().fetchall()
    return [dict(r) for r in rows]
