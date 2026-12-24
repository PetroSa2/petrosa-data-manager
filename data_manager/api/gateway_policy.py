"""Allowlist policy for generic database gateway operations."""

from __future__ import annotations

import logging

from fastapi import HTTPException, Request

import constants
from data_manager.api.gateway_auth import (
    CLIENT_VALUE_LOG_MAX,
    auth_mode,
    record_gateway_request,
)
from data_manager.persistence_registry import PREFIX_REGISTRY, REGISTRY

logger = logging.getLogger(__name__)

GENERIC_POLICY: dict[str, dict[str, set[str]]] = {
    "mongodb": {
        "signals": {"read", "insert"},
        "klines_*": {"read", "insert"},
        "funding_*": {"read", "insert"},
        "heartbeat_state": {"read", "upsert"},
        "risk_equity_peak": {"read", "upsert"},
        "strategy_configs_global": {"read", "insert", "upsert", "update", "delete"},
        "strategy_configs_symbol": {"read", "insert", "upsert", "update", "delete"},
        "strategy_config_audit": {"read", "insert", "upsert", "update", "delete"},
        "trading_configs_*": {"read", "insert", "upsert", "update", "delete"},
        "characterization_artifacts": {"read", "insert"},
        "config_rate_limits": {"read", "insert"},
        "strategy_lifecycle_events": {"read", "insert"},
        "strategy_lifecycle_states": {"read", "update", "upsert"},
        "tradeengine_boot_probes": {"read", "insert"},
    },
    "mysql": {
        "signals": {"read"},
        "positions": {"read"},
        "daily_pnl": {"read"},
        "ledger_exchange_day_revision": {"read"},
        "ledger_exchange_daily": {"read"},
        "ledger_exchange_positions_snapshot": {"read"},
        "ledger_exchange_positions": {"read"},
        "ledger_exchange_metrics": {"read"},
        "ledger_adjustments": {"read"},
        "*": {"read"},
    },
}

# dm#1104, dm#1109: operations only the named services may make through the
# generic routes. The service is the verified identity (enforce) or the
# claimed one (audit). The QA identity makes the same calls as production.
_TRADEENGINE_POLICY: dict[str, set[str]] = {
    "positions": {"read", "insert", "update", "upsert"},
    "strategy_positions": {"read", "insert", "update"},
    "exchange_positions": {"insert", "update"},
    "position_contributions": {"read", "insert", "update"},
}
SERVICE_POLICY: dict[str, dict[str, dict[str, set[str]]]] = {
    "mongodb": {
        "tradeengine": _TRADEENGINE_POLICY,
        "tradeengine-qa": _TRADEENGINE_POLICY,
    },
}

_POLICY_REGISTRY_KEYS = {
    key for key in REGISTRY if key not in GENERIC_POLICY["mongodb"]
}
DENY_BY_DESIGN = frozenset(_POLICY_REGISTRY_KEYS)

# dm#1120: the metric labels are built from these fixed sets, never from the caller's own text.
_METRIC_OPS = frozenset({"read", "insert", "upsert", "update", "delete", "batch"})
_POLICY_NAMES = {
    name
    for policy in (
        *GENERIC_POLICY.values(),
        *(
            scoped
            for services in SERVICE_POLICY.values()
            for scoped in services.values()
        ),
    )
    for name in policy
}
_METRIC_COLLECTIONS = frozenset(REGISTRY) | {
    name for name in _POLICY_NAMES if not name.endswith("*")
}
# Longest first, so a name gets its closest family. The MySQL catch-all "*" is not a family.
_METRIC_FAMILIES = tuple(
    sorted(
        {name[:-1] for name in _POLICY_NAMES if name.endswith("*") and name != "*"}
        | {prefix for prefix, _ in PREFIX_REGISTRY},
        key=lambda prefix: (-len(prefix), prefix),
    )
)


def _metric_collection(collection: str) -> str:
    """The collection's own name if known, its family (``klines_*``), or ``other``."""
    if collection in _METRIC_COLLECTIONS:
        return collection
    for prefix in _METRIC_FAMILIES:
        if collection.startswith(prefix):
            return f"{prefix}*"
    return "other"


def _record(
    request: Request, database: str, collection: str, op: str, decision: str
) -> None:
    """Count a decision under bounded labels."""
    record_gateway_request(
        request,
        database if database in GENERIC_POLICY else "other",
        _metric_collection(collection),
        op if op in _METRIC_OPS else "other",
        decision,
    )


def _operations_for(database: str, collection: str) -> set[str]:
    database_policy = GENERIC_POLICY.get(database, {})
    if collection in database_policy:
        return database_policy[collection]
    for key, operations in database_policy.items():
        if key.endswith("*") and collection.startswith(key[:-1]):
            return operations
    return set()


def check_generic(
    database: str, collection: str, op: str, service: str | None = None
) -> bool:
    """Return whether a generic gateway operation is allowlisted."""
    scoped = SERVICE_POLICY.get(database, {}).get(service or "", {})
    if op in scoped.get(collection, ()):
        return True
    return op in _operations_for(database, collection) or (
        database == "mysql"
        and collection
        not in {
            "positions",
            "daily_pnl",
            "ledger_exchange_day_revision",
            "ledger_exchange_daily",
            "ledger_exchange_positions_snapshot",
            "ledger_exchange_positions",
            "ledger_exchange_metrics",
            "ledger_adjustments",
        }
        and op == "read"
    )


def authorize_generic(
    request: Request, database: str, collection: str, op: str
) -> None:
    """Record and enforce a generic route policy decision."""
    if (
        database == "mysql"
        and op != "read"
        and not constants.GENERIC_MYSQL_WRITES_ENABLED
    ):
        _record(request, database, collection, op, "denied")
        logger.warning(
            "generic_mysql_write_rejected collection=%r op=%r",
            collection[:CLIENT_VALUE_LOG_MAX],
            op[:CLIENT_VALUE_LOG_MAX],
        )
        raise HTTPException(
            status_code=403,
            detail=(
                "generic MySQL writes are disabled: MySQL is historic-only; "
                "use the typed API"
            ),
        )

    service = getattr(request.state, "gateway_service", None)
    allowed = check_generic(database, collection, op, service)
    verified = getattr(request.state, "gateway_auth_verified", True)
    decision = "allowed" if allowed else "denied"
    if not verified and auth_mode() == "audit":
        decision = "unverified" if allowed else "denied"
    _record(request, database, collection, op, decision)
    if not allowed:
        logger.warning(
            "gateway_policy_denied database=%r collection=%r op=%r",
            database[:CLIENT_VALUE_LOG_MAX],
            collection[:CLIENT_VALUE_LOG_MAX],
            op[:CLIENT_VALUE_LOG_MAX],
        )
        if auth_mode() == "enforce":
            raise HTTPException(
                status_code=403,
                detail=f"collection not allowed: {database}.{collection}:{op}",
            )


__all__ = [
    "DENY_BY_DESIGN",
    "GENERIC_POLICY",
    "SERVICE_POLICY",
    "authorize_generic",
    "check_generic",
]
