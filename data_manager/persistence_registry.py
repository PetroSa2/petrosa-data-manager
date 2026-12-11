"""Machine-readable persistence policy for MongoDB collections."""

from __future__ import annotations

import ast
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import constants


@dataclass(frozen=True)
class PersistenceSpec:
    """Persistence classification for one exact collection or prefix."""

    classification: Literal["durable", "operational", "transient_only"]
    mysql_table: str | None = None
    key: str | None = None
    reason: str | None = None
    pending: bool = False
    min_retention: str | None = None


@dataclass(frozen=True)
class TTLPolicy:
    """TTL index contract for one application collection."""

    field: str
    seconds: int
    partial_filter_expression: dict[str, object] | None = None


def durable(
    *, mysql_table: str, key: str, pending: bool = False, reason: str | None = None
) -> PersistenceSpec:
    """Declare a Mongo collection whose long-lived copy is in MySQL."""

    return PersistenceSpec(
        classification="durable",
        mysql_table=mysql_table,
        key=key,
        reason=reason,
        pending=pending,
    )


def transient_only(*, reason: str) -> PersistenceSpec:
    """Declare a collection that is a cache, coordination store, or recomputable view."""

    return PersistenceSpec(classification="transient_only", reason=reason)


def operational(
    *, reason: str, mysql_table: str | None = None, min_retention: str | None = None
) -> PersistenceSpec:
    """Declare a Mongo collection that is live operational storage."""

    return PersistenceSpec(
        classification="operational",
        mysql_table=mysql_table,
        reason=reason,
        min_retention=min_retention,
    )


#: dm#1056: one-off side copies of funding_rates. They must never expire, so the 30-day default
#: ``_ttl_inserted_at`` index must not land on them. Dropped by hand about 30 days after the backfill.
NO_TTL_COLLECTIONS = frozenset(
    {
        "funding_rates_bak_1056",
        "funding_rates_full_bak_1056",
        "funding_rates_quarantine_1056",
        "funding_rates_pre_1056",
        "funding_rates_manifest_1056",
        "funding_rates_meta_1056",
        "funding_rates_changed_1056",
    }
)

REGISTRY: dict[str, PersistenceSpec] = {
    **{
        name: operational(
            reason="dm#1056 one-off funding backup/quarantine copy; no TTL, dropped by hand"
        )
        for name in sorted(NO_TTL_COLLECTIONS)
    },
    "report_cache": transient_only(reason="recomputable CIO report response cache"),
    "signals": durable(
        mysql_table="signals",
        key="signal_key",
        reason="point-in-time durable signal record",
    ),
    "cio_decisions": durable(mysql_table="cio_decisions", key="decision_id"),
    "execution_events": durable(
        mysql_table="execution_events",
        key="order_id+event_type+timestamp",
        pending=True,
    ),
    "pnl_events": durable(
        mysql_table="pnl_events", key="decision_id+pnl_kind+timestamp", pending=True
    ),
    "intents": durable(mysql_table="intents", key="intent_id", pending=True),
    "alerts": durable(
        mysql_table="alerts", key="category+dedupe_key+timestamp", pending=True
    ),
    "trades": durable(mysql_table="trades", key="symbol+timestamp", pending=True),
    "positions": durable(mysql_table="positions", key="position_id"),
    "daily_pnl": durable(mysql_table="daily_pnl", key="date"),
    "ledger_exchange_day_revision": durable(
        mysql_table="ledger_exchange_day_revision", key="day+revision"
    ),
    "ledger_exchange_daily": durable(
        mysql_table="ledger_exchange_daily", key="day+revision+symbol+asset"
    ),
    "ledger_exchange_positions_snapshot": durable(
        mysql_table="ledger_exchange_positions_snapshot", key="as_of_ms"
    ),
    "ledger_exchange_positions": durable(
        mysql_table="ledger_exchange_positions", key="as_of_ms+symbol+position_side"
    ),
    "ledger_exchange_metrics": durable(
        mysql_table="ledger_exchange_metrics", key="metric"
    ),
    "ledger_adjustments": durable(
        mysql_table="ledger_adjustments", key="adjustment_id"
    ),
    "leader_election": transient_only(reason="coordination lease; safe to recreate"),
    "distributed_locks": transient_only(reason="coordination lock; safe to recreate"),
    "daily_pnl_duplicates_backup": operational(
        reason="audit copy of daily_pnl rows removed by the startup duplicate merge (#984); "
        "expires 90 days after the copy is written"
    ),
    "strategy_positions": operational(
        reason="live per-strategy position state written by tradeengine through the "
        "data-manager API; state, so its TTL never trips"
    ),
    "position_contributions": operational(
        reason="live strategy-to-exchange position contributions written by tradeengine "
        "through the data-manager API; state, so its TTL never trips"
    ),
    "exchange_positions": operational(
        reason="live exchange-level position state written by tradeengine through the "
        "data-manager API (create/update_exchange_position); state, so its TTL never trips"
    ),
    "pending_entries": operational(
        reason="entries awaiting protective SL/TP legs, written by tradeengine through the "
        "data-manager API (#915); open rows are live state, done/dropped rows expire after 7 days"
    ),
    "pending_writes": operational(
        reason="position writes queued by tradeengine through the data-manager API (#1055); pending and "
        "claimed rows are live state, acked and failed rows expire after 30 days"
    ),
    "trading_state_mysql_sequences": operational(
        reason="per-row MySQL copy version counters for trading state; must outlive "
        "the rows they version, so the TTL index never trips"
    ),
    "service_leases": transient_only(
        reason="coordination lease API; fencing tokens survive release but reset after "
        "expires_at is removed by the 3600-second TTL index"
    ),
    "config_rate_limits": transient_only(
        reason="bounded sliding-window rate-limit cache"
    ),
    "tradeengine_boot_probes": transient_only(reason="diagnostic probe state"),
    "_atlas_quota_probe": transient_only(reason="diagnostic quota probe state"),
    "_p0_unblock_probe": transient_only(reason="diagnostic unblock probe state"),
    "strategy_registry": transient_only(
        reason="operator registry reloadable from configuration"
    ),
    "schemas": transient_only(reason="schema metadata can be recreated from source"),
    "app_config": transient_only(reason="runtime configuration; managed by deployment"),
    "app_config_audit": transient_only(reason="configuration audit view"),
    "service_configs": transient_only(
        reason="runtime configuration; managed via /api/v1/config/services"
    ),
    "service_config_audit": transient_only(
        reason="configuration audit view; managed via /api/v1/config/services"
    ),
    "strategy_configs_global": transient_only(
        reason="runtime configuration; managed by deployment"
    ),
    "strategy_configs_symbol": transient_only(
        reason="runtime configuration; managed by deployment"
    ),
    "strategy_config_audit": transient_only(reason="configuration audit view"),
    "strategy_configs": transient_only(
        reason="retired legacy strategy configuration; retained for migration fallback"
    ),
    "strategy_lifecycle_events": transient_only(
        reason="operational strategy lifecycle state (served via /api/v1/strategies/{id}/lifecycle)"
    ),
    "strategy_lifecycle_states": transient_only(
        reason="operational strategy lifecycle read model served to live strategies"
    ),
    "cio_auto_resume_registry": operational(reason="cio auto-resume durable state"),
    "risk_equity_peak": operational(
        reason="tradeengine equity peak for the drawdown-from-peak rule"
    ),
    "cio_gate_decisions": operational(
        reason="CIO gate decision log (dm#1046); 7-day operational window, no MySQL copy"
    ),
    "position_corrections": operational(
        reason="audit of closed-row P&L corrections (dm#1050); no TTL, MySQL copy is a follow-up"
    ),
    "daily_pnl_adjustments": operational(
        reason="audit of past-day daily_pnl adjustments (dm#1050); no TTL, MySQL copy is a follow-up"
    ),
    "llm_call_records": durable(
        mysql_table="llm_call_records",
        key="request_id+attempt_no",
        reason="LLM gateway call records (dm#841); MySQL holds the historic copy",
    ),
    "strategy_stats_snapshots": transient_only(
        reason="per-strategy stats precomputed from the exchange ground truth (#842); recomputable"
    ),
    "performance_snapshots": transient_only(
        reason="per-strategy netting performance snapshots; recomputable"
    ),
    "trading_configs_global": transient_only(
        reason="runtime configuration; managed by deployment"
    ),
    "trading_configs_symbol": transient_only(
        reason="runtime configuration; managed by deployment"
    ),
    "trading_configs_symbol_side": transient_only(
        reason="runtime configuration; managed by deployment"
    ),
    "trading_configs_audit": transient_only(reason="configuration audit view"),
    "characterizations": transient_only(
        reason="recomputable strategy characterization"
    ),
    "characterization_artifacts": transient_only(
        reason="recomputable characterization artifact"
    ),
    "drawdown_breaches": transient_only(reason="recomputable risk projection"),
    "envelopes": transient_only(reason="versioned runtime configuration"),
    "pending_envelope_changes": transient_only(reason="operator workflow state"),
    "leverage_bounds": transient_only(reason="versioned runtime configuration"),
    "leverage_status": transient_only(reason="recomputable risk status"),
    "envelope_authorship_audit": transient_only(reason="configuration audit view"),
    "leverage_bounds_audit": transient_only(reason="configuration audit view"),
    "restore_exercises": transient_only(reason="operator recovery exercise state"),
    "mysql_index_usage_snapshots": transient_only(
        reason="bounded MySQL userstat trend snapshots with a 90-day TTL"
    ),
    "health_metrics": transient_only(reason="monitoring history; MongoDB TTL 30 days"),
    "candle_quarantine": transient_only(
        reason="invalid candle payloads retained for audit and refetch"
    ),
    "audit_logs": transient_only(reason="monitoring history; MongoDB TTL 30 days"),
    "datasets": transient_only(reason="catalog metadata; rebuilt by catalog registry"),
    "lineage_records": transient_only(
        reason="catalog metadata; rebuilt by catalog registry"
    ),
}

PREFIX_REGISTRY: tuple[tuple[str, PersistenceSpec], ...] = (
    ("app_config", transient_only(reason="runtime configuration state")),
    ("service_config", transient_only(reason="runtime configuration state")),
    ("strategy_config", transient_only(reason="runtime configuration state")),
    ("trading_config", transient_only(reason="runtime configuration state")),
    (
        "funding_rates",
        durable(mysql_table="funding_rates", key="symbol+timestamp", pending=True),
    ),
    (
        "funding_rates_",
        durable(
            mysql_table="funding_rates",
            key="symbol+timestamp",
            pending=True,
            reason="legacy per-symbol funding collections",
        ),
    ),
    ("candles_", transient_only(reason="recomputable from durable MySQL klines")),
    (
        "klines_",
        operational(
            reason="operational candle store (storage pillar); MySQL klines_* hold the historic copy",
            mysql_table="klines_*",
            min_retention=">=400 candles per interval",
        ),
    ),
    (
        "analytics_",
        transient_only(reason="recomputable from klines; Mongo TTL 3 days"),
    ),
    (
        "trades_",
        durable(
            mysql_table="trades",
            key="symbol+timestamp",
            pending=True,
            reason="raw trade copy; no Mongo TTL until the historic copy is proven (data-manager#498)",
        ),
    ),
    (
        "depth_",
        transient_only(reason="market-depth cache; not retained by this service"),
    ),
    (
        "tickers_",
        transient_only(reason="market-ticker cache; not retained by this service"),
    ),
    (
        "admin.",
        transient_only(reason="MongoDB system namespace; never application data"),
    ),
    (
        "config.",
        transient_only(reason="MongoDB system namespace; never application data"),
    ),
    (
        "local.",
        transient_only(reason="MongoDB system namespace; never application data"),
    ),
    (
        "system.",
        transient_only(reason="MongoDB system namespace; never application data"),
    ),
)


def entry_for_collection(collection: str) -> PersistenceSpec | None:
    """Return the exact or prefix policy for ``collection``."""

    if collection in REGISTRY:
        return REGISTRY[collection]
    for prefix, spec in PREFIX_REGISTRY:
        if collection.startswith(prefix):
            return spec
    return None


_STATE_COLLECTION_PREFIXES = (
    "app_config",
    "service_config",
    "strategy_config",
    "trading_config",
)
_STATE_COLLECTIONS = frozenset(
    {
        "positions",
        "daily_pnl",
        "leader_election",
        "distributed_locks",
        "service_leases",
        "config_rate_limits",
        "strategy_lifecycle_states",
        "cio_auto_resume_registry",
        "risk_equity_peak",
        "envelopes",
        "pending_envelope_changes",
        "leverage_bounds",
        "leverage_status",
        "restore_exercises",
        "trading_state_mysql_sequences",
        "exchange_positions",
        "strategy_positions",
        "position_contributions",
        "position_corrections",
        "daily_pnl_adjustments",
    }
)


#: dm#841, labelled fallback: LLM call records stay in Mongo 7 days once copied to MySQL (the history).
LLM_CALL_RECORDS_TTL_SECONDS = int(
    os.getenv("LLM_CALL_RECORDS_TTL_SECONDS", str(7 * 86400))
)

#: Labelled fallback: 6 h, far above two 15-minute refresh cycles of the stats snapshot (#842).
STRATEGY_STATS_SNAPSHOT_TTL_SECONDS = int(
    os.getenv("STRATEGY_STATS_SNAPSHOT_TTL_SECONDS", "21600")
)


def ttl_policy_for_collection(collection: str) -> TTLPolicy | None:
    """Return the retention contract for a registered application collection."""

    if entry_for_collection(collection) is None:
        return None
    if collection in NO_TTL_COLLECTIONS:
        return None
    if collection == "intents":
        return TTLPolicy("received_at", constants.INTENTS_TTL_SECONDS)
    if collection == "cio_decisions":
        return TTLPolicy("received_at", constants.CIO_DECISIONS_TTL_SECONDS)
    if collection == "cio_gate_decisions":
        return TTLPolicy("decided_at", constants.CIO_GATE_DECISIONS_TTL_SECONDS)
    if collection == "alerts":
        return TTLPolicy("_ttl_inserted_at", constants.ALERTS_TTL_SECONDS)
    if collection == "health_metrics":
        return TTLPolicy("timestamp", constants.HEALTH_METRICS_TTL_SECONDS)
    if collection == "audit_logs":
        return TTLPolicy("timestamp", constants.AUDIT_LOGS_TTL_SECONDS)
    if collection.startswith("analytics_"):
        return TTLPolicy("metadata.computed_at", constants.ANALYTICS_TTL_SECONDS)
    if collection.startswith("klines_"):
        interval_seconds = {
            "1m": 60,
            "5m": 300,
            "15m": 900,
            "30m": 1800,
            "1h": 3600,
            "4h": 14400,
            "1d": 86400,
        }.get(collection.removeprefix("klines_"), 86400)
        return TTLPolicy("timestamp", 400 * interval_seconds + 86400)
    if collection.startswith("trades"):
        return TTLPolicy(
            "timestamp",
            constants.TRADES_TTL_SECONDS,
            {"mysql_copied_at": {"$exists": True}},
        )
    if collection == "execution_events":
        return TTLPolicy(
            "timestamp",
            constants.EXECUTION_EVENTS_TTL_SECONDS,
            {"mysql_copied_at": {"$exists": True}},
        )
    if collection == "llm_call_records":
        # Only once the MySQL historic copy exists (``mysql_copied_at``), as for execution_events (dm#841).
        return TTLPolicy(
            "started_at",
            LLM_CALL_RECORDS_TTL_SECONDS,
            {"mysql_copied_at": {"$exists": True}},
        )
    if collection == "strategy_stats_snapshots":
        # Longer than two refresh cycles (15 min each), so staleness is decided by the serving logic
        # ("unavailable" after two missed cycles), never by a document expiring underneath it (#842).
        return TTLPolicy("computed_at", STRATEGY_STATS_SNAPSHOT_TTL_SECONDS)
    if collection == "performance_snapshots":
        return TTLPolicy("computed_at", STRATEGY_STATS_SNAPSHOT_TTL_SECONDS)
    if collection == "config_rate_limits":
        return TTLPolicy(
            "timestamp",
            int(os.getenv("MONGODB_CONFIG_RATE_LIMITS_TTL_SECONDS", "3600")),
        )
    if collection == "pending_entries":
        # Stamped only when a row turns done or dropped, so an open entry never expires (tradeengine#915).
        return TTLPolicy("_ttl_done_at", 7 * 86400, {"_ttl_done_at": {"$exists": True}})
    if collection == "pending_writes":
        # Stamped only when a row turns acked or failed, so a pending or leased row never expires (#1055).
        return TTLPolicy(
            "_ttl_done_at", 30 * 86400, {"_ttl_done_at": {"$exists": True}}
        )
    if collection in _STATE_COLLECTIONS or collection.startswith(
        _STATE_COLLECTION_PREFIXES
    ):
        return TTLPolicy(
            "_ttl_expires_at",
            30 * 86400,
            {"_ttl_expires_at": {"$exists": True}},
        )
    if collection == "daily_pnl_duplicates_backup":
        # 90 days: long enough to audit a removed daily_pnl value, short enough to stay temporary.
        return TTLPolicy("_ttl_inserted_at", 90 * 86400)
    if collection == "pnl_events":
        # Only once the MySQL historic copy exists (``mysql_copied_at``), as for execution_events (dm#892).
        return TTLPolicy(
            "_ttl_inserted_at",
            30 * 86400,
            {"mysql_copied_at": {"$exists": True}},
        )
    if collection == "signals":
        return TTLPolicy("_ttl_inserted_at", 30 * 86400)
    if collection == "funding_rates":
        return TTLPolicy(
            "timestamp",
            30 * 86400,
            {"mysql_copied_at": {"$exists": True}},
        )
    return TTLPolicy("_ttl_inserted_at", 30 * 86400)


def durable_mysql_tables() -> frozenset[str]:
    """Return MySQL tables protected from destructive maintenance jobs."""

    specs = (*REGISTRY.values(), *(spec for _, spec in PREFIX_REGISTRY))
    return frozenset(spec.mysql_table for spec in specs if spec.mysql_table is not None)


def _literal_strings(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.List, ast.Set, ast.Tuple)):  # noqa: UP038
        values: set[str] = set()
        for element in node.elts:
            values.update(_literal_strings(element))
        return values
    return set()


#: Helper methods that take a collection name and return ``db[name]`` (for example
#: ``TradingStateRepository._collection``). A name passed to them is a collection name too.
_COLLECTION_ACCESSORS = frozenset({"_collection", "get_collection"})


def scan_mongo_collection_names(root: str | Path) -> set[str]:
    """Find static Mongo collection names used by ``data_manager``."""

    found: set[str] = set()
    for path in sorted(Path(root).rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError):
            continue

        constants: dict[str, set[str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):  # noqa: UP038
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                value = node.value
                if value is None:
                    continue
                for target in targets:
                    if (
                        isinstance(target, ast.Name)
                        and "COLLECTION" in target.id.upper()
                    ):
                        values = _literal_strings(value)
                        if values:
                            constants[target.id] = values
                            found.update(values)

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _COLLECTION_ACCESSORS
                and node.args
            ):
                found.update(_literal_strings(node.args[0]))
                continue
            if not isinstance(node, ast.Subscript):
                continue
            base = node.value
            is_db_access = isinstance(base, ast.Name) and base.id == "db"
            is_db_access = is_db_access or (
                isinstance(base, ast.Attribute) and base.attr == "db"
            )
            if not is_db_access:
                continue
            if isinstance(node.slice, ast.Name):
                found.update(constants.get(node.slice.id, set()))
            else:
                found.update(_literal_strings(node.slice))
    return found


def unregistered_collections(root: str | Path) -> set[str]:
    """Return static collection names without an exact or prefix policy."""

    return {
        name
        for name in scan_mongo_collection_names(root)
        if entry_for_collection(name) is None
    }


__all__ = [
    "PREFIX_REGISTRY",
    "REGISTRY",
    "PersistenceSpec",
    "TTLPolicy",
    "durable",
    "durable_mysql_tables",
    "entry_for_collection",
    "scan_mongo_collection_names",
    "transient_only",
    "ttl_policy_for_collection",
    "operational",
    "unregistered_collections",
]
