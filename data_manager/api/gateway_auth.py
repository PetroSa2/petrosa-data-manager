"""Service authentication dependency for the data-manager gateway."""

from __future__ import annotations

import hmac
import json
import logging
import math
import os
import time
from collections import OrderedDict
from functools import lru_cache

from fastapi import HTTPException, Request
from prometheus_client import Counter

logger = logging.getLogger(__name__)

GATEWAY_REQUESTS = Counter(
    "data_manager_gateway_requests_total",
    "Generic gateway requests by caller and policy decision",
    ["service", "database", "collection", "op", "decision"],
)

GATEWAY_AUTH_REQUESTS = Counter(
    "data_manager_gateway_auth_requests_total",
    "Gateway auth checks by caller and result",
    ["service", "result"],
)

_EXEMPT_PREFIXES = ("/health/",)
_EXEMPT_PATHS = frozenset({"/metrics", "/docs", "/openapi.json"})
_AUDIT_LOGGED: OrderedDict[tuple[str, str], float] = OrderedDict()
_AUDIT_LOGGED_MAX = 1024
_USER_AGENT_LOG_MAX = 120
_PATH_LOG_MAX = 120
# Cap for a client-supplied name (service, database, collection, op) in a log line.
CLIENT_VALUE_LOG_MAX = 64


@lru_cache(maxsize=1)
def _settings() -> tuple[str, dict[str, str]]:
    mode = os.environ.get("DM_AUTH_MODE", "audit").lower()
    if mode not in {"off", "audit", "enforce"}:
        logger.warning("Invalid DM_AUTH_MODE=%s; using audit", mode)
        mode = "audit"
    try:
        tokens = json.loads(os.environ.get("DM_SERVICE_TOKENS", "{}"))
    except json.JSONDecodeError:
        logger.error("DM_SERVICE_TOKENS is not valid JSON")
        tokens = {}
    return mode, tokens if isinstance(tokens, dict) else {}


def _is_exempt(path: str) -> bool:
    return path in _EXEMPT_PATHS or any(
        path.startswith(prefix) for prefix in _EXEMPT_PREFIXES
    )


def _metric_service(service: str, tokens: dict[str, str]) -> str:
    """Bound the metric label to configured names, `none` or `unknown`."""
    if service == "none":
        return "none"
    for name in (service, service.removeprefix("petrosa-")):
        if name in tokens:
            return name
    return "unknown"


def _audit_unverified(service: str, path: str, request: Request) -> None:
    """Log an unverified caller at most once per service and route in 300 s.

    The service, the path (raw when no route matched) and the User-Agent are caller-controlled: each is
    cut and logged with %r so it cannot forge a line.
    """
    now = time.monotonic()
    key = (service, path)
    if now - _AUDIT_LOGGED.get(key, -math.inf) >= 300:
        logger.info(
            "gateway_auth_unverified service=%r path=%r client_ip=%s user_agent=%r",
            service[:CLIENT_VALUE_LOG_MAX],
            path[:_PATH_LOG_MAX],
            request.client.host if request.client else None,
            request.headers.get("User-Agent", "")[:_USER_AGENT_LOG_MAX],
        )
        _AUDIT_LOGGED.pop(key, None)
        _AUDIT_LOGGED[key] = now
        while len(_AUDIT_LOGGED) > _AUDIT_LOGGED_MAX:
            _AUDIT_LOGGED.popitem(last=False)


def _audit_route(request: Request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", None) or request.url.path


async def require_service(request: Request) -> str:
    """Authenticate a service caller according to the configured gateway mode."""
    mode, tokens = _settings()
    service = request.headers.get("X-Petrosa-Service") or "none"
    authorization = request.headers.get("Authorization", "")
    presented = authorization.removeprefix("Bearer ").strip()
    expected = tokens.get(service)
    valid = bool(
        expected and presented and hmac.compare_digest(str(expected), presented)
    )

    if _is_exempt(request.url.path) or mode == "off":
        request.state.gateway_service = service
        request.state.gateway_auth_verified = True
        return service
    GATEWAY_AUTH_REQUESTS.labels(
        _metric_service(service, tokens), "verified" if valid else "unverified"
    ).inc()
    if valid:
        request.state.gateway_service = service
        request.state.gateway_auth_verified = True
        return service

    if mode == "enforce":
        raise HTTPException(
            status_code=401, detail="valid service authentication required"
        )

    _audit_unverified(service, _audit_route(request), request)
    request.state.gateway_service = service
    request.state.gateway_auth_verified = False
    return service


def record_gateway_request(
    request: Request, database: str, collection: str, op: str, decision: str
) -> None:
    """Record a generic gateway decision without exposing credentials.

    The service is caller-controlled, so its label is bounded here. The caller of this function
    bounds the other labels.
    """
    service = _metric_service(
        getattr(request.state, "gateway_service", "none"), _settings()[1]
    )
    GATEWAY_REQUESTS.labels(service, database, collection, op, decision).inc()


def auth_mode() -> str:
    """Return the cached authentication mode for policy enforcement."""
    return _settings()[0]


__all__ = [
    "CLIENT_VALUE_LOG_MAX",
    "GATEWAY_AUTH_REQUESTS",
    "GATEWAY_REQUESTS",
    "auth_mode",
    "record_gateway_request",
    "require_service",
]
