"""
Health check endpoints for Kubernetes probes and monitoring.
"""

import asyncio
import logging
import time
from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017

from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import constants
import data_manager.api.app as api_module
from data_manager.db.repositories import HealthRepository
from data_manager.observability_metrics import MONGO_POOL_WARMUP_FAIL_OPEN
from data_manager.utils.event_loop_monitor import event_loop_snapshot

logger = logging.getLogger(__name__)

# (monotonic time, ready, components) of the last readiness evaluation. Probes
# within _READINESS_CACHE_SECONDS reuse it, so they never pile up pings.
_READINESS_CACHE_SECONDS = 5.0
_readiness_cache: tuple[float, bool, dict] | None = None
_warmup_fail_open_logged_for: object = None  # warm-up window already reported
_readiness_lock = asyncio.Lock()

router = APIRouter()


def _warmup_state(manager: Any) -> str:
    """The manager's pool warm-up state; anything unexpected counts as off."""
    state_fn = getattr(manager, "warmup_state", None)
    state = state_fn() if callable(state_fn) else "off"
    return state if state in ("warm", "warming", "timed_out") else "off"


def readiness_snapshot() -> dict[str, str]:
    """Return the latest readiness state without performing a probe."""
    if _readiness_cache is None:
        return {"mongodb": "unknown", "mysql": "unknown"}
    components = _readiness_cache[2]
    return {
        "mongodb": str(components.get("mongodb", "unknown")),
        "mysql": str(components.get("mysql", "unknown")),
    }


def _get_health_repo() -> "HealthRepository | None":
    """Build a HealthRepository from the shared db_manager, or None if unavailable."""
    if api_module.db_manager and getattr(api_module.db_manager, "mysql_adapter", None):
        return HealthRepository(
            api_module.db_manager.mysql_adapter,
            getattr(api_module.db_manager, "mongodb_adapter", None),
        )
    return None


class HealthStatus(BaseModel):
    """Health status response."""

    status: str
    timestamp: datetime
    version: str


class ReadinessStatus(BaseModel):
    """Readiness status response."""

    ready: bool
    components: dict
    timestamp: datetime


class DataQualityResponse(BaseModel):
    """Data quality response."""

    pair: str
    period: str | None
    health: dict
    metadata: dict
    parameters: dict


@router.get("/liveness")
async def liveness() -> HealthStatus:
    """
    Kubernetes liveness probe endpoint.
    Returns OK if the service is alive.
    """
    return HealthStatus(
        status="ok",
        timestamp=datetime.now(UTC),
        version="1.0.0",
    )


@router.get("/readiness", response_model=None)
async def readiness() -> ReadinessStatus | JSONResponse:
    """
    Kubernetes readiness probe endpoint.

    Ready iff the database manager exists and a MongoDB ``ping`` answers
    within ``READINESS_MONGO_TIMEOUT_SECONDS``; otherwise 503 with the same
    body. MySQL is historic-only: its status is reported but never gates
    readiness (data-manager#378).
    """
    global _readiness_cache
    now = time.monotonic()
    if _readiness_cache and now - _readiness_cache[0] < _READINESS_CACHE_SECONDS:
        ready, components = _readiness_cache[1], _readiness_cache[2]
    else:
        async with _readiness_lock:
            now = time.monotonic()
            if (
                _readiness_cache
                and now - _readiness_cache[0] < _READINESS_CACHE_SECONDS
            ):
                ready, components = _readiness_cache[1], _readiness_cache[2]
            else:
                components = {
                    "nats": "healthy",
                    "auditor": "healthy",
                    "analytics": "healthy",
                }
                manager = api_module.db_manager
                mongo = getattr(manager, "mongodb_adapter", None) if manager else None
                mysql = getattr(manager, "mysql_adapter", None) if manager else None
                mysql_connected = False
                mysql_started = time.monotonic()
                if mysql is not None:
                    try:
                        mysql_connected = await asyncio.wait_for(
                            asyncio.to_thread(mysql.is_connected),
                            constants.READINESS_MYSQL_TIMEOUT_SECONDS,
                        )
                    except TimeoutError:
                        logger.warning(
                            "MySQL readiness status timed out after %.3fs",
                            constants.READINESS_MYSQL_TIMEOUT_SECONDS,
                        )
                    except Exception:
                        logger.warning(
                            "MySQL readiness status check failed", exc_info=True
                        )
                components["mysql"] = "healthy" if mysql_connected else "unavailable"
                components["mongodb"] = "unavailable"
                ready = False
                mongo_started = time.monotonic()
                readiness_db = (
                    getattr(mongo, "readiness_db", None) if mongo is not None else None
                )
                if readiness_db is None and mongo is not None:
                    readiness_db = getattr(mongo, "db", None)
                if readiness_db is not None:
                    try:
                        await asyncio.wait_for(
                            readiness_db.command("ping"),
                            constants.READINESS_MONGO_TIMEOUT_SECONDS,
                        )
                        components["mongodb"] = "healthy"
                        ready = True
                        warmup = _warmup_state(manager)
                        if warmup == "warming":
                            components["mongo_pools"] = "warming"
                            ready = False
                        elif warmup == "timed_out":
                            components["mongo_pools"] = "cold"
                            global _warmup_fail_open_logged_for
                            window = getattr(manager, "_warmup_started_at", None)
                            if _warmup_fail_open_logged_for is None or (
                                window != _warmup_fail_open_logged_for
                            ):
                                _warmup_fail_open_logged_for = window or object()
                                MONGO_POOL_WARMUP_FAIL_OPEN.add(1)
                                logger.warning(
                                    "Mongo pool warm-up unfinished after %.0fs; readiness fails open",
                                    constants.MONGODB_POOL_WARMUP_FAIL_OPEN_SECONDS,
                                )
                    except Exception:
                        logger.warning("MongoDB readiness ping failed", exc_info=True)
                loop = event_loop_snapshot()
                logger.info(
                    "readiness: stage=dependency_checks outcome=%s "
                    "mysql_duration=%.3fs mongo_duration=%.3fs "
                    "event_loop_state=%s event_loop_lag_ms=%s",
                    "healthy" if ready else "degraded",
                    time.monotonic() - mysql_started,
                    time.monotonic() - mongo_started,
                    loop["state"],
                    loop["lag_ms"],
                )
                _readiness_cache = (time.monotonic(), ready, components)
    payload = ReadinessStatus(
        ready=ready, components=components, timestamp=datetime.now(UTC)
    )
    if not ready:
        return JSONResponse(status_code=503, content=payload.model_dump(mode="json"))
    return payload


@router.get("/databases")
async def database_health():
    """
    Detailed database connection health status.

    Returns individual database connection status with metrics.
    """
    if not api_module.db_manager:
        return {
            "error": "Database manager not available",
            "timestamp": datetime.now(UTC).isoformat(),
        }

    health = api_module.db_manager.health_check()
    stats = api_module.db_manager.get_connection_stats()

    return {
        "databases": health,
        "statistics": stats,
        "timestamp": datetime.now(UTC).isoformat(),
    }


@router.get("/connections")
async def connection_stats():
    """
    Database connection pool statistics.

    Returns detailed connection pool metrics and statistics.
    """
    if not api_module.db_manager:
        return {
            "error": "Database manager not available",
            "timestamp": datetime.now(UTC).isoformat(),
        }

    stats = api_module.db_manager.get_connection_stats()

    # Add connection pool information from the role-aware factory settings.
    mysql_adapter = getattr(api_module.db_manager, "mysql_adapter", None)
    pool_options = getattr(mysql_adapter, "pool_options", None) or {}
    mysql_engine_options = getattr(mysql_adapter, "engine_options", None) or {}
    connection_info = {
        "mysql": {
            "pool_size": pool_options.get("pool_size", 5),
            "max_overflow": pool_options.get("max_overflow", 7),
            "pool_timeout": pool_options.get("pool_timeout", 5),
            "pool_recycle": mysql_engine_options.get(
                "pool_recycle", constants.MYSQL_POOL_RECYCLE
            ),
        },
        "mongodb": {
            "max_pool_size": 100,
            "min_pool_size": 0,
            "max_idle_time_ms": 0,
        },
    }

    return {
        "statistics": stats,
        "pool_configuration": connection_info,
        "timestamp": datetime.now(UTC).isoformat(),
    }


@router.get("/summary")
async def health_summary():
    """
    Overall system health status summary.
    """
    # TODO: Implement actual health summary aggregation
    return {
        "data": {
            "total_datasets": 0,
            "healthy_datasets": 0,
            "degraded_datasets": 0,
            "unhealthy_datasets": 0,
            "overall_score": 100.0,
        },
        "metadata": {
            "last_updated": datetime.now(UTC).isoformat(),
            "source": "data-manager",
        },
        "parameters": {},
    }


@router.get("/calibration")
async def calibration_health():
    """Report whether the latest confidence calibration data is fresh."""
    manager = api_module.db_manager
    mongodb = getattr(manager, "mongodb_adapter", None) if manager else None
    if mongodb is None:
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "fresh": False},
        )
    from data_manager.services.calibration_service import get_latest_calibration

    try:
        report = await get_latest_calibration(
            mongodb,
            mysql_adapter=getattr(manager, "mysql_adapter", None),
            strict_history=False,
        )
    except Exception:
        logger.warning("calibration health query failed", exc_info=True)
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "fresh": False},
        )
    return {
        "status": "healthy" if report["fresh"] else "degraded",
        "fresh": report["fresh"],
        "latest_at": report["latest_at"],
        "max_age_minutes": report["max_age_minutes"],
        "age_minutes": report["age_minutes"],
        "history_unavailable": report.get("history_unavailable", False),
    }


@router.get("/leader")
async def leader_status():
    """
    Get leader election status.

    Returns information about the current leader pod and this pod's status.
    """
    try:
        # Access leader election manager from main app

        # Try to get the app instance (if available)
        # This is a simple approach - in production you might use dependency injection
        leader_election = getattr(api_module, "leader_election", None)

        if leader_election:
            status = leader_election.get_status()
            return {
                "enabled": True,
                "pod_id": status["pod_id"],
                "is_leader": status["is_leader"],
                "leader_pod_id": status["leader_pod_id"],
                "running": status["running"],
                "heartbeat_interval": status["heartbeat_interval"],
                "election_timeout": status["election_timeout"],
                "timestamp": datetime.now(UTC).isoformat(),
            }
        else:
            return {
                "enabled": False,
                "message": "Leader election not initialized or disabled",
                "timestamp": datetime.now(UTC).isoformat(),
            }
    except Exception as e:
        logger.error(f"Error getting leader status: {e}")
        return {
            "enabled": False,
            "error": str(e),
            "timestamp": datetime.now(UTC).isoformat(),
        }


@router.get("/audit-status")
async def audit_status():
    """
    Get audit scheduler status.

    Returns information about the audit scheduler including last run time,
    leader status, and configuration.
    """
    try:
        # Access audit scheduler status
        audit_scheduler = getattr(api_module, "audit_scheduler", None)

        if audit_scheduler:
            status = audit_scheduler.get_status()
            return {
                "enabled": True,
                "running": status["running"],
                "last_audit_time": status.get("last_audit_time"),
                "is_leader": status.get("is_leader", False),
                "leader_pod_id": status.get("leader_pod_id"),
                "pod_id": status.get("pod_id"),
                "timestamp": datetime.now(UTC).isoformat(),
            }
        else:
            return {
                "enabled": False,
                "message": "Audit scheduler not initialized or disabled",
                "timestamp": datetime.now(UTC).isoformat(),
            }
    except Exception as e:
        logger.error(f"Error getting audit status: {e}")
        return {
            "enabled": False,
            "error": str(e),
            "timestamp": datetime.now(UTC).isoformat(),
        }


@router.get("")
async def data_health(
    pair: str = Query(..., description="Trading pair symbol"),
    period: str | None = Query(None, description="Data period/timeframe"),
) -> DataQualityResponse:
    """
    Get data quality metrics for a specific pair and period.

    Returns completeness, freshness, gaps, and duplicates information.
    """
    health_repo = _get_health_repo()
    latest = (
        await health_repo.get_latest_health(dataset_id=pair, symbol=pair)
        if health_repo
        else None
    )

    if latest:
        gaps = int(latest.get("gaps_count") or 0)
        duplicates = int(latest.get("duplicates_count") or 0)
        health = {
            "completeness": float(latest.get("completeness") or 0.0),
            "completeness_ratio": float(latest.get("completeness") or 0.0) / 100.0,
            "freshness_sec": int(latest.get("freshness_seconds") or 0),
            "gaps": gaps,
            "duplicates": duplicates,
            "consistency_score": max(0.0, 100.0 - gaps - duplicates),
            "quality_score": float(latest.get("quality_score") or 0.0),
        }
        timestamp = latest.get("timestamp")
        last_audit = (
            timestamp.isoformat()
            if isinstance(timestamp, datetime)
            else datetime.now(UTC).isoformat()
        )
        metadata = {"last_audit": last_audit, "data_source": "mongodb"}
    else:
        # No recorded health_metrics row yet (or db unavailable) — surface a
        # neutral, explicitly-flagged "no data" response instead of the
        # previous hardcoded "everything is perfect" fake values (#281).
        health = {
            "completeness": 0.0,
            "completeness_ratio": 0.0,
            "freshness_sec": 0,
            "gaps": 0,
            "duplicates": 0,
            "consistency_score": 0.0,
            "quality_score": 0.0,
        }
        metadata = {
            "last_audit": None,
            "data_source": "mongodb",
            "no_data": True,
        }

    return DataQualityResponse(
        pair=pair,
        period=period,
        health=health,
        metadata=metadata,
        parameters={
            "pair": pair,
            "period": period,
        },
    )
