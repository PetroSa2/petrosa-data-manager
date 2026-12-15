"""
Metrics collection middleware for detailed API monitoring.
"""

import time
from collections.abc import Callable

from fastapi import Request, Response
from prometheus_client import Counter, Gauge, Histogram
from starlette.middleware.base import BaseHTTPMiddleware

from data_manager.observability.mongo_metrics import reset_source, set_source

logger = __import__("logging").getLogger(__name__)

# Prometheus metrics
REQUEST_COUNT = Counter(
    "data_manager_requests_total",
    "Total number of API requests",
    ["method", "endpoint", "status_code"],
)

REQUEST_DURATION = Histogram(
    "data_manager_request_duration_seconds",
    "Request duration in seconds",
    ["method", "endpoint"],
    buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 30.0, 60.0],
)

REQUEST_SIZE = Histogram(
    "data_manager_request_size_bytes",
    "Request size in bytes",
    ["method", "endpoint"],
    buckets=[100, 1000, 10000, 100000, 1000000],
)

RESPONSE_SIZE = Histogram(
    "data_manager_response_size_bytes",
    "Response size in bytes",
    ["method", "endpoint"],
    buckets=[100, 1000, 10000, 100000, 1000000],
)

ERROR_RATE = Counter(
    "data_manager_errors_total",
    "Total number of API errors",
    ["method", "endpoint", "error_type"],
)

DATABASE_OPERATIONS = Counter(
    "data_manager_database_operations_total",
    "Total number of database operations",
    ["database", "operation", "status"],
)

# Per petrosa-data-manager#213 AC2.5 — explicit MySQL write-failure counter
# so the OPEN-circuit / IntegrityError / unexpected-DB-error paths are
# observable in Prometheus, distinct from generic request errors.
MYSQL_WRITE_FAILURES = Counter(
    "data_manager_mysql_write_failures_total",
    "MySQL write failures that did not produce inserted rows",
    ["database", "collection", "reason"],
)

MYSQL_WRITE_IGNORED = Counter(
    "data_manager_mysql_write_ignored_total",
    "MySQL writes ignored because of duplicate rows or unknown fields",
    ["collection", "reason"],
)

MYSQL_WRITE_WARNINGS = Counter(
    "data_manager_mysql_write_warnings_total",
    "Non-duplicate MySQL warnings after INSERT IGNORE, by MySQL warning code",
    ["collection", "code"],
)

MYSQL_READ_FAILURES = Counter(
    "data_manager_mysql_read_failures_total",
    "MySQL read failures that did not return rows",
    ["database", "collection", "reason"],
)

MYSQL_PERSIST_FAILURES = Counter(
    "data_manager_mysql_persist_failures_total",
    "Failures writing durable consumer event copies to MySQL",
    ["collection"],
)

EXECUTION_EVENTS_RECOPY_SKIPPED = Counter(
    "data_manager_execution_events_recopy_skipped_total",
    "execution_events documents the MySQL re-copy skips (reason: invalid_document, mysql_rejected)",
    ["reason"],
)

MYSQL_ARCHIVE_RECOPY_SKIPPED = Counter(
    "data_manager_mysql_archive_recopy_skipped_total",
    "pnl_events/funding_rates documents the MySQL re-copy skips (reason: invalid_document, mysql_rejected)",
    ["collection", "reason"],
)

MYSQL_UNSTAMPED_PAST_TTL_DOCS = Gauge(
    "data_manager_mysql_unstamped_past_ttl_docs",
    "Mongo documents older than their TTL window that carry no mysql_copied_at, so the TTL index cannot expire them",
    ["collection"],
)

DATABASE_OPERATION_DURATION = Histogram(
    "data_manager_database_operation_duration_seconds",
    "Database operation duration in seconds",
    ["database", "operation"],
    buckets=[0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
)


class MetricsMiddleware(BaseHTTPMiddleware):
    """
    Middleware for collecting detailed API metrics.

    Tracks request counts, durations, sizes, error rates,
    and database operation metrics.
    """

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Process request and collect metrics."""
        # Start timing
        start_time = time.time()

        # Extract endpoint info
        method = request.method
        endpoint = self._extract_endpoint(request)

        # Get request size
        request_size = await self._get_request_size(request)

        # Process request
        source_token = set_source(self._extract_mongo_source(request, endpoint))
        try:
            response = await call_next(request)
            status_code = response.status_code

            # Get response size
            response_size = self._get_response_size(response)

            # Record success metrics
            self._record_success_metrics(
                method, endpoint, status_code, start_time, request_size, response_size
            )

            return response

        except Exception as e:
            # Record error metrics
            self._record_error_metrics(method, endpoint, e, start_time, request_size)
            raise
        finally:
            reset_source(source_token)

    def _extract_endpoint(self, request: Request) -> str:
        """Extract endpoint name from request path."""
        path = request.url.path

        # Normalize endpoint names
        if path.startswith("/api/v1/"):
            # Generic API endpoints
            parts = path.split("/")
            if len(parts) >= 5 and parts[3] == "leases":
                # Lease names carry random suffixes (signal_spread_liquidity_ETHUSDT_fa2bf3d866cf):
                # one bounded label, or each new lease adds a series set (petrosa_k8s#1527).
                return "/api/v1/leases/{name}"
            if len(parts) >= 5:
                return f"/api/v1/{parts[3]}/{parts[4]}"
            elif len(parts) >= 4:
                return f"/api/v1/{parts[3]}"
        elif path.startswith("/data/"):
            # Domain-specific endpoints
            return path
        elif path.startswith("/health/"):
            # Health endpoints
            return path
        elif path.startswith("/raw/"):
            # Raw query endpoints
            return path

        return path

    def _extract_mongo_source(self, request: Request, endpoint: str) -> str:
        """Return a bounded source label for Mongo command metrics."""
        if endpoint.startswith(("/api/v1/", "/data/", "/health/", "/raw/")):
            return endpoint
        parts = request.url.path.strip("/").split("/")
        return f"/{parts[0]}" if parts and parts[0] else "/unknown"

    async def _get_request_size(self, request: Request) -> int:
        """Get request body size."""
        try:
            if hasattr(request, "_body"):
                return len(request._body)
            elif hasattr(request, "body"):
                body = await request.body()
                return len(body)
            return 0
        except Exception:
            return 0

    def _get_response_size(self, response: Response) -> int:
        """Get response body size."""
        try:
            if hasattr(response, "body"):
                return len(response.body)
            return 0
        except Exception:
            return 0

    def _record_success_metrics(
        self,
        method: str,
        endpoint: str,
        status_code: int,
        start_time: float,
        request_size: int,
        response_size: int,
    ) -> None:
        """Record successful request metrics."""
        duration = time.time() - start_time

        # Record request metrics
        REQUEST_COUNT.labels(
            method=method, endpoint=endpoint, status_code=str(status_code)
        ).inc()
        REQUEST_DURATION.labels(method=method, endpoint=endpoint).observe(duration)
        REQUEST_SIZE.labels(method=method, endpoint=endpoint).observe(request_size)
        RESPONSE_SIZE.labels(method=method, endpoint=endpoint).observe(response_size)

        # Record error rate (0 for successful requests)
        if status_code >= 400:
            error_type = "client_error" if status_code < 500 else "server_error"
            ERROR_RATE.labels(
                method=method, endpoint=endpoint, error_type=error_type
            ).inc()

    def _record_error_metrics(
        self,
        method: str,
        endpoint: str,
        error: Exception,
        start_time: float,
        request_size: int,
    ) -> None:
        """Record error metrics."""
        duration = time.time() - start_time
        error_type = type(error).__name__

        # Record error metrics
        ERROR_RATE.labels(method=method, endpoint=endpoint, error_type=error_type).inc()
        REQUEST_DURATION.labels(method=method, endpoint=endpoint).observe(duration)
        REQUEST_SIZE.labels(method=method, endpoint=endpoint).observe(request_size)


def record_database_operation(
    database: str, operation: str, status: str, duration: float
) -> None:
    """Record database operation metrics."""
    DATABASE_OPERATIONS.labels(
        database=database, operation=operation, status=status
    ).inc()
    DATABASE_OPERATION_DURATION.labels(database=database, operation=operation).observe(
        duration
    )
