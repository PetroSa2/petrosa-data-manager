"""Fill-triggered live realized P&L per strategy (petrosa-data-manager#994 step 3, #820).

The exchange-truth snapshot is a 30-day recompute through tradeengine's exchange history routes (about 2 min and
exchange weight), so it runs every 900 s. Between two runs this module keeps each strategy's realized P&L
current from data data-manager already stores: the ``execution_events`` the consumer persists. It makes no
exchange call.

On a persisted fill, the strategy is marked dirty. At most once per ``DEBOUNCE_SECONDS`` per strategy, one bounded
Mongo aggregation sums the ``pnl`` of that strategy's fills since the snapshot window end and the result is written
into the latest snapshot document as ``realized_live.<strategy>``. The next full run writes a new snapshot without
that key, so the full run always wins and ``realized_pnl_usd`` / ``net_pnl_usd`` (the #967 income cross-check) are
never changed: the report adds ``realized_live_delta_usd`` and ``realized_pnl_live_usd`` next to them.

shortcut: the delta takes the fill's own ``pnl`` (set on exit fills) for the strategy that closed it, so a shared
position is not split by rule A until the next full run; fills with no ``pnl`` are counted in
``events_without_pnl``. Upgrade when the publisher sends pnl on every exit.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from data_manager.services.fill_dedupe import drop_order_level_fills
from data_manager.services.strategy_stats_exchange import _as_utc
from data_manager.services.strategy_stats_snapshot_store import COLLECTION

logger = logging.getLogger(__name__)

FILL_EVENT_TYPES = ("filled", "partial_fill")
#: Labelled fallback: one refresh per strategy per this many seconds.
DEBOUNCE_SECONDS = 10.0
#: Labelled fallback: one aggregation over at most ~17 min of one strategy's fills.
FLUSH_TIMEOUT_SECONDS = 5.0


def _key(strategy: str) -> str:
    """A Mongo field name for a strategy id (no dots, no leading $)."""
    return strategy.replace(".", "_").replace("$", "_")


def _trade_ids(row: dict[str, Any]) -> set[str]:
    payload = row.get("payload") or {}
    ids = list(payload.get("trade_ids") or [])
    if payload.get("trade_id") is not None:
        ids.append(payload["trade_id"])
    return {str(i) for i in ids}


def _sum_fills(rows: list[dict[str, Any]]) -> dict[str, float]:
    """Sum fill P&L, counting each exchange trade once (petrosa-data-manager#1009).

    A ``partial_fill`` sums every trade of its order at fetch time, and the later ``filled`` event can carry the
    last of those trades again. Per order, an event whose trade ids are covered by another event of the same order
    is dropped (the larger set wins; equal sets keep the first). Events without trade ids are always counted.

    shortcut: a covered event is dropped whole (its pnl is not split per trade), and tradeengine does not publish
    trade ids on fill events yet, so id-less events still add up; upgrade when it sends ``payload.trade_ids``.
    """
    rows = drop_order_level_fills(rows)
    ids = [_trade_ids(r) for r in rows]
    by_order: dict[Any, list[int]] = {}
    for i, r in enumerate(rows):
        if ids[i] and r.get("order_id") is not None:
            by_order.setdefault(r["order_id"], []).append(i)
    covered: set[int] = set()
    for group in by_order.values():  # compare only inside one order (1 to 3 events)
        for i in group:
            if any(
                j != i and ids[i] <= ids[j] and (ids[i] < ids[j] or j < i)
                for j in group
            ):
                covered.add(i)
    keep = [r for i, r in enumerate(rows) if i not in covered]
    return {
        "delta": sum(float(r.get("pnl") or 0) for r in keep),
        "events": len(keep),
        "with_pnl": sum(1 for r in keep if "pnl" in r),
    }


def _strategy_of(event: Any) -> str:
    payload = getattr(event, "payload", None) or {}
    return str(payload.get("closed_by_strategy_id") or event.strategy_id or "")


class RealizedLiveRefresh:
    """Debounced per-strategy refresh, driven by the consumer's ``on_persisted`` hook."""

    def __init__(
        self,
        db_manager: Any,
        *,
        debounce_seconds: float = DEBOUNCE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._db = db_manager
        self._debounce = debounce_seconds
        self._clock = clock
        self._sleep = sleep
        self._dirty: set[str] = set()
        self._tasks: dict[str, asyncio.Task] = {}
        self._last: dict[str, float] = {}
        self.flushes = 0

    async def on_persisted(self, event: Any) -> None:
        """Consumer hook: never raises, never waits for the refresh."""
        if getattr(event, "event_type", None) not in FILL_EVENT_TYPES:
            return
        strategy = _strategy_of(event)
        if not strategy:
            return
        self._dirty.add(strategy)
        if strategy not in self._tasks:
            self._tasks[strategy] = asyncio.create_task(self._run(strategy))

    async def _run(self, strategy: str) -> None:
        try:
            while strategy in self._dirty:
                wait = self._last.get(strategy, -1e12) + self._debounce - self._clock()
                if wait > 0:
                    await self._sleep(wait)
                self._dirty.discard(strategy)  # a fill during the flush marks it again
                self._last[strategy] = self._clock()
                try:
                    await self.flush(strategy)
                except Exception as exc:  # additive values: never break the consumer
                    logger.warning(
                        "realized_live: refresh of %s failed: %s",
                        strategy,
                        type(exc).__name__,
                    )
        finally:
            self._tasks.pop(strategy, None)

    async def flush(self, strategy: str) -> bool:
        """Sum the strategy's fill P&L since the snapshot window end; store it on the latest snapshot."""
        adapter = getattr(self._db, "mongodb_adapter", None)
        db = getattr(adapter, "db", None)
        if db is None:
            return False
        async with asyncio.timeout(FLUSH_TIMEOUT_SECONDS):
            snapshot = await db[COLLECTION].find_one(
                {}, {"computed_at": 1, "window": 1}, sort=[("computed_at", -1)]
            )
            since = _as_utc(((snapshot or {}).get("window") or {}).get("end"))
            if snapshot is None or since is None:
                return False
            rows = (
                await db["execution_events"]
                .find(
                    {
                        "event_type": {"$in": list(FILL_EVENT_TYPES)},
                        "timestamp": {"$gte": since},
                        "$or": [
                            {"payload.closed_by_strategy_id": strategy},
                            {
                                "payload.closed_by_strategy_id": None,
                                "strategy_id": strategy,
                            },
                        ],
                    },
                    {
                        "order_id": 1,
                        "pnl": 1,
                        "payload.trade_ids": 1,
                        "payload.trade_id": 1,
                        # fill_dedupe needs these to book an order once (#1034).
                        "event_type": 1,
                        "reason": 1,
                        "fill_qty": 1,
                        "fill_quantity": 1,
                        "qty": 1,
                        "payload.reduce_only": 1,
                    },
                )
                .to_list(None)  # no row cap: a cap would silently undercount
            )
            row = _sum_fills(rows)
            await db[COLLECTION].update_one(
                {"_id": snapshot["_id"]},
                {
                    "$set": {
                        f"realized_live.{_key(strategy)}": {
                            "strategy_id": strategy,
                            "delta_usd": float(row["delta"]),
                            "events": int(row["events"]),
                            "events_without_pnl": int(row["events"] - row["with_pnl"]),
                            "since": since,
                            "as_of": datetime.now(UTC),
                        }
                    }
                },
            )
        self.flushes += 1
        return True


def apply_live_overlay(report: dict[str, Any], snapshot: dict[str, Any]) -> None:
    """Add ``realized_live_delta_usd`` and ``realized_pnl_live_usd`` to rows the snapshot has a live delta for.

    Only when the served window reaches the snapshot window end: an older window is closed history. The base
    ``realized_pnl_usd`` and ``net_pnl_usd`` are left as they are.
    """
    live = {
        v.get("strategy_id"): v for v in (snapshot.get("realized_live") or {}).values()
    }
    if not live:
        return
    snapshot_end = _as_utc((snapshot.get("window") or {}).get("end"))
    served_to = _as_utc((report.get("window_served") or {}).get("to"))
    if served_to is not None and snapshot_end is not None and served_to < snapshot_end:
        return
    for row in report.get("strategies") or []:
        entry = live.get(row.get("strategy_id"))
        if entry is None:
            continue
        delta = float(entry.get("delta_usd") or 0.0)
        row["realized_live_delta_usd"] = delta
        row["realized_pnl_live_usd"] = float(row.get("realized_pnl_usd") or 0.0) + delta
        row["realized_live_events"] = entry.get("events", 0)
        row["realized_live_events_without_pnl"] = entry.get("events_without_pnl", 0)
        row["realized_live_as_of"] = entry.get("as_of")
