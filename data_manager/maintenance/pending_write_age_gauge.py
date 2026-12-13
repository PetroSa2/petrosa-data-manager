"""Age of the oldest open pending write, exported via OTLP (petrosa_k8s#1675).

``data_manager_pending_writes_oldest_age_seconds`` is 0 when no row is open, so a stuck row shows as a
growing value. ``data_manager_pending_writes_open`` is the count of open rows. Both are label-free, so the
Alloy drop rules do not match them.

Same pattern as ``mongo_data_size_gauge``: an async loop (``main.py``) refreshes a cache every
``REFRESH_INTERVAL_SECONDS``; the observable callbacks only read the cache. They never call Mongo and never
log, because they run on the SDK exporter thread. A failed refresh keeps the last values and bumps
``data_manager_pending_writes_age_scrape_errors_total``.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

logger = logging.getLogger(__name__)

REFRESH_INTERVAL_SECONDS = 30

_meter = metrics.get_meter(__name__)

_state_lock = threading.Lock()
_oldest_age_seconds: float = 0.0
_open_count: int = 0
_scrape_errors: int = 0
# Starts at import so a refresh that never succeeds shows as a growing age, not as a healthy 0.
_last_success_monotonic: float = time.monotonic()


def _observe_oldest_age(_options: CallbackOptions) -> Iterable[Observation]:
    try:
        with _state_lock:
            value = _oldest_age_seconds
        return [Observation(value)]
    except Exception:  # noqa: BLE001 - an exporter callback must never raise or log
        return []


def _observe_open_count(_options: CallbackOptions) -> Iterable[Observation]:
    try:
        with _state_lock:
            value = _open_count
        return [Observation(value)]
    except Exception:  # noqa: BLE001
        return []


def _observe_scrape_errors(_options: CallbackOptions) -> Iterable[Observation]:
    try:
        with _state_lock:
            value = _scrape_errors
        return [Observation(value)]
    except Exception:  # noqa: BLE001
        return []


def _observe_last_success_age(_options: CallbackOptions) -> Iterable[Observation]:
    try:
        with _state_lock:
            last = _last_success_monotonic
        return [Observation(max(0.0, time.monotonic() - last))]
    except Exception:  # noqa: BLE001
        return []


def create_instruments(meter: Any) -> tuple[Any, ...]:
    """Create the four instruments on ``meter`` (a parameter so a test can use a reader-backed meter)."""
    return (
        meter.create_observable_gauge(
            "data_manager_pending_writes_oldest_age_seconds",
            callbacks=[_observe_oldest_age],
            description=(
                "Age in seconds of the oldest open pending_writes row; 0 when none is open "
                "(petrosa_k8s#1675)."
            ),
        ),
        meter.create_observable_gauge(
            "data_manager_pending_writes_open",
            callbacks=[_observe_open_count],
            description="Number of open pending_writes rows (petrosa_k8s#1675).",
        ),
        meter.create_observable_counter(
            "data_manager_pending_writes_age_scrape_errors_total",
            callbacks=[_observe_scrape_errors],
            description="Cumulative failed refreshes of the pending-write age gauges.",
        ),
        meter.create_observable_gauge(
            "data_manager_pending_writes_last_success_age_seconds",
            callbacks=[_observe_last_success_age],
            description=(
                "Seconds since the pending-write gauges were last refreshed successfully. "
                "Grows when the refresh keeps failing, so 0 and 0 from a dead refresh is visible."
            ),
        ),
    )


# Module-level reference keeps the instruments (and callbacks) from being garbage-collected.
_instruments = create_instruments(_meter)


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def refresh_pending_write_age(
    repo: Any, *, now: Callable[[], datetime] = _utc_now
) -> float | None:
    """Refresh the cache from Mongo. Returns the age, or None on error. Never raises."""
    global _oldest_age_seconds, _open_count, _scrape_errors, _last_success_monotonic
    try:
        # One clock reading feeds both queries, so the age and the count use the same open definition.
        queried_at = now()
        oldest = await repo.oldest_open_created_at(queried_at)
        open_count = await repo.open_count(queried_at)
        if oldest is None:
            age = 0.0
        else:
            if oldest.tzinfo is None:  # pymongo returns naive UTC by default
                oldest = oldest.replace(tzinfo=UTC)
            age = max(0.0, (queried_at - oldest).total_seconds())
    except Exception as exc:  # noqa: BLE001 - the last values stay in place
        with _state_lock:
            _scrape_errors += 1
        logger.warning(
            "pending_write_age: refresh failed, keeping last values: %s", exc
        )
        return None
    with _state_lock:
        _oldest_age_seconds = age
        _open_count = open_count
        _last_success_monotonic = time.monotonic()
    return age
