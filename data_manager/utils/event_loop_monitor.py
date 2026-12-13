"""Opt-in asyncio event-loop lag diagnostics (petrosa-data-manager#370).

Two cooperating parts:

* A coroutine on the event loop sleeps ``interval_s`` in a loop and measures
  how late each wake-up is. Lateness at or above ``warning_threshold_ms`` is
  logged as ``EVENT_LOOP_LAG ms=<n>`` at WARNING once the loop runs again.
* A daemon watchdog thread watches the coroutine's heartbeat. When the
  heartbeat is overdue by ``warning_threshold_ms``, the loop is blocked right
  now, so the watchdog samples the loop thread's stack with
  ``sys._current_frames()`` and logs it, at most once per
  ``report_interval_s``.

The stack has to be sampled from another thread. When the coroutine itself
runs again, the blocking code has already returned, and the loop thread's
stack is only the monitor's own frames.
"""

import asyncio
import gc
import logging
import sys
import threading
import time
import traceback
from collections import deque

from opentelemetry import metrics as _otel_metrics

try:
    from petrosa_otel import get_meter
except ImportError:  # pragma: no cover
    get_meter = _otel_metrics.get_meter

logger = logging.getLogger(__name__)

# Lateness of every monitor wake-up (#1006): the p99 acceptance of a lag fix is read from this, not from the log lines.
EVENT_LOOP_LAG_MS = get_meter(__name__).create_histogram(
    "data_manager_event_loop_lag_ms",
    description="How late the event loop woke the lag monitor",
    unit="ms",
)

GC_PAUSE_MS = get_meter(__name__).create_histogram(
    "data_manager_gc_pause_ms",
    description="Duration of garbage-collector pauses",
    unit="ms",
)
GC_PAUSE_WARNING_MS = 200.0

_last_lag_ms: float | None = None
_last_lag_at: float | None = None

WATCHDOG_THREAD_NAME = "event-loop-lag-watchdog"
_STACK_LIMIT = 20


def event_loop_snapshot() -> dict[str, float | str | None]:
    """Return the latest event-loop state without touching the event loop."""
    if _last_lag_ms is None or _last_lag_at is None:
        return {"state": "unknown", "lag_ms": None}
    age_s = time.monotonic() - _last_lag_at
    if age_s > 120:
        return {"state": "stale", "lag_ms": _last_lag_ms}
    return {
        "state": "lagging" if _last_lag_ms >= 500 else "healthy",
        "lag_ms": _last_lag_ms,
    }


# GC pauses wait here for the monitor loop. The gc callback runs inside a collection, so it must not take a lock,
# log or touch OpenTelemetry: a collection started inside the SDK's own locked section would deadlock (#1006).
_gc_pauses: deque[tuple[int, float]] = deque(maxlen=1024)


def make_gc_callback():
    """Return a ``gc.callbacks`` hook that only appends ``(generation, ms)`` to ``_gc_pauses``."""
    started: dict[str, float] = {}

    def callback(phase: str, info: dict) -> None:
        try:
            if phase == "start":
                started["t"] = time.perf_counter()
                return
            t0 = started.pop("t", None)
            if t0 is not None:
                _gc_pauses.append(
                    (info.get("generation", -1), (time.perf_counter() - t0) * 1000)
                )
        except Exception:  # never raise inside a collection
            pass

    return callback


def drain_gc_pauses(threshold_ms: float = GC_PAUSE_WARNING_MS) -> int:
    """Record queued pauses in the histogram and log those at or above ``threshold_ms``. Returns the count."""
    count = 0
    while True:
        try:
            gen, ms = _gc_pauses.popleft()
        except IndexError:
            return count
        count += 1
        GC_PAUSE_MS.record(ms)
        if ms >= threshold_ms:
            logger.warning("GC_PAUSE gen=%s ms=%.1f", gen, ms)


class LoopWatchdog:
    """Log the event-loop thread's stack while the loop is blocked."""

    def __init__(
        self,
        *,
        loop_thread_id: int,
        stall_after_s: float,
        report_interval_s: float,
        poll_s: float,
    ) -> None:
        self._loop_thread_id = loop_thread_id
        self._stall_after_s = stall_after_s
        self._report_interval_s = report_interval_s
        self._poll_s = poll_s
        self._last_beat = time.monotonic()
        self._last_report: float | None = None
        self._stopped = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=WATCHDOG_THREAD_NAME, daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()

    def beat(self, now: float) -> None:
        """Record that the event loop ran the monitor coroutine at ``now``."""
        self._last_beat = now

    def check(self, now: float) -> bool:
        """Log the loop thread's stack if the heartbeat is overdue.

        Returns True when a stack was logged. Called from the watchdog
        thread; it is a separate method so tests can drive it directly.
        """
        stalled_s = now - self._last_beat
        if stalled_s < self._stall_after_s:
            return False
        if (
            self._last_report is not None
            and now - self._last_report < self._report_interval_s
        ):
            return False
        frame = sys._current_frames().get(self._loop_thread_id)
        if frame is None:
            return False
        self._last_report = now
        stack = "".join(traceback.format_stack(frame, limit=_STACK_LIMIT))
        # A loop thread idle in the selector means the stall is elsewhere (CPU wait, or another thread holding the
        # GIL): list what the other threads run, innermost frame only.
        others = "".join(
            f"  thread {tid}: {traceback.format_stack(f, limit=1)[-1].strip()}\n"
            for tid, f in sys._current_frames().items()
            if tid not in (self._loop_thread_id, threading.get_ident())
        )
        logger.warning(
            "EVENT_LOOP_LAG stack (loop blocked %.0f ms):\n%s%s",
            stalled_s * 1000,
            stack,
            f"other threads:\n{others}" if others else "",
        )
        return True

    def _run(self) -> None:
        while not self._stopped.wait(self._poll_s):
            self.check(time.monotonic())


async def monitor_event_loop_lag(
    *,
    stop_event: asyncio.Event,
    interval_s: float = 0.5,
    warning_threshold_ms: float = 500.0,
    report_interval_s: float = 60.0,
) -> None:
    """Report scheduling pauses and what the loop thread was doing.

    The application leaves this off by default (``DM_LOOP_LAG_MONITOR``).
    ``stop_event`` makes shutdown deterministic in tests and at process
    termination; cancelling the task works too.
    """
    threshold_s = warning_threshold_ms / 1000
    watchdog = LoopWatchdog(
        loop_thread_id=threading.get_ident(),
        # Beats are interval_s apart when the loop is healthy.
        stall_after_s=interval_s + threshold_s,
        report_interval_s=report_interval_s,
        # Poll often enough to catch a stall while it is still in progress.
        poll_s=max(threshold_s / 5, 0.01),
    )
    watchdog.start()
    gc_callback = make_gc_callback()
    gc.callbacks.append(gc_callback)
    expected = time.monotonic() + interval_s
    try:
        while not stop_event.is_set():
            await asyncio.sleep(interval_s)
            now = time.monotonic()
            watchdog.beat(now)
            lag_ms = max(0.0, (now - expected) * 1000)
            expected = now + interval_s
            global _last_lag_at, _last_lag_ms
            _last_lag_at = now
            _last_lag_ms = lag_ms
            EVENT_LOOP_LAG_MS.record(lag_ms)
            drain_gc_pauses()
            if lag_ms >= warning_threshold_ms:
                logger.warning("EVENT_LOOP_LAG ms=%.1f", lag_ms)
    finally:
        watchdog.stop()
        if gc_callback in gc.callbacks:
            gc.callbacks.remove(gc_callback)
