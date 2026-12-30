"""Inputs for the exchange ground truth (dm#844), read on demand: no new collection.

- **Strategy position rows**: Mongo ``strategy_positions`` (the live store; the MySQL copy
  is frozen), the rows whose entry or exit falls in the window.
- **Repaired position rows**: Mongo ``positions``, only for orders the two sources above
  leave without a strategy (:func:`read_position_strategies`).
- **Order journal**: MySQL ``execution_events`` (the historic copy of every execution
  event, indexed by strategy and time). It gives order -> strategy for ``placed`` /
  ``filled`` / ``position_closed`` events, and entry order -> exit orders from
  ``position_closed`` payloads.
- **Exchange history**: fills and orders per symbol from tradeengine's read-only routes
  (:mod:`data_manager.services.exchange_history_client`).

The report itself is built from the exchange's own flat-to-flat episodes
(:mod:`data_manager.services.exchange_episodes`); ledger rows only annotate them.

Nothing is written anywhere.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from prometheus_client import Counter, Gauge
from sqlalchemy import bindparam, text

from data_manager.services.exchange_episodes import (
    build_episodes,
    build_ground_truth_v2,
)
from data_manager.services.exchange_history_client import ExchangeHistoryClient

logger = logging.getLogger(__name__)

# Read caps: exceeding one is an explicit error, never a silently cut window.
MAX_POSITION_ROWS = 50_000
# petrosa-data-manager#867: the strategy_positions read is fetched in small batches. One default batch
# (the whole ~6.5 MB collection) takes ~7 s on Atlas, longer than the client's 5 s socket timeout, so every
# refresh failed with NetworkTimeout and CIO got null stats. With 200-row batches each round trip stays well
# under the timeout (measured 2026-11-23: 2,677 rows in ~17 s, no timeout). Labelled fallback, env-overridable.
POSITION_READ_BATCH_SIZE = int(
    os.getenv("GROUND_TRUTH_POSITION_READ_BATCH_SIZE", "200")
)
# Order ids per ``positions`` lookup. Its first round trip costs about 1 ms per id, so one query for thousands
# of ids could pass the client's 5 s socket timeout.
POSITION_ORDER_CHUNK = 500
MAX_JOURNAL_ROWS = 200_000
# The journal is read with a margin around the window: an order placed just before the
# window can be closed inside it.
JOURNAL_MARGIN = timedelta(days=1)
_JOURNAL_EVENTS = ("placed", "filled", "position_closed")
_POSITION_FIELDS = {
    "_id": 0,
    "strategy_position_id": 1,
    "strategy_id": 1,
    "symbol": 1,
    "side": 1,
    "status": 1,
    "entry_order_id": 1,
    "exit_order_id": 1,
    "tp_order_id": 1,
    "sl_order_id": 1,
    "entry_time": 1,
    "exit_time": 1,
    "entry_quantity": 1,
    # Risk at entry for the exchange-truth net R (petrosa-data-manager#842): the entry price and the stop the
    # row carried. Entries are reliable on these rows; te#838 only affects exits.
    "entry_price": 1,
    "stop_loss_price": 1,
    "close_reason": 1,
}


class GroundTruthInputError(RuntimeError):
    """An input could not be read completely."""


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return None


def _in_window(row: dict[str, Any], start: datetime, end: datetime) -> bool:
    entry = _as_utc(row.get("entry_time"))
    exit_ = _as_utc(row.get("exit_time"))
    return any(t is not None and start <= t <= end for t in (entry, exit_))


# The query-side pre-filter is wider than the window so it can only over-select:
# an ISO string carries its own UTC offset (at most a day either way), and its text
# form may differ from ours after the date ("T" or " ", fractions, "Z" or "+00:00").
_PREFILTER_MARGIN = timedelta(days=2)


def _window_prefilter(start: datetime, end: datetime) -> dict[str, Any]:
    """A Mongo filter matching every row ``_in_window`` can accept, datetimes and ISO strings alike."""
    low = (start if start.tzinfo else start.replace(tzinfo=UTC)) - _PREFILTER_MARGIN
    high = (end if end.tzinfo else end.replace(tzinfo=UTC)) + _PREFILTER_MARGIN
    low_text = low.astimezone(UTC).date().isoformat()
    # Every string dated on the last day sorts below the next day's date prefix.
    high_text = (high.astimezone(UTC).date() + timedelta(days=1)).isoformat()
    clauses: list[dict[str, Any]] = []
    for field in ("entry_time", "exit_time"):
        clauses.append({field: {"$gte": low, "$lte": high}})
        clauses.append({field: {"$gte": low_text, "$lt": high_text}})
        # fromisoformat also accepts forms without the dashed date prefix (compact
        # "20261120T120000Z", week dates "2026-W47-5"); they do not sort into the text
        # range, so always return them and let _in_window decide.
        clauses.append(
            {field: {"$type": "string", "$not": {"$regex": r"^\d{4}-\d{2}-\d{2}"}}}
        )
    return {"$or": clauses}


async def _fetch_rows(mongodb: Any, query: dict[str, Any], fields: dict[str, Any]):
    cursor = (
        mongodb.db["strategy_positions"]
        .find(query, fields)
        .batch_size(POSITION_READ_BATCH_SIZE)
    )
    rows = await cursor.limit(MAX_POSITION_ROWS + 1).to_list(
        length=MAX_POSITION_ROWS + 1
    )
    if len(rows) > MAX_POSITION_ROWS:
        raise GroundTruthInputError(
            f"strategy_positions read exceeded {MAX_POSITION_ROWS} rows"
        )
    return rows


async def read_position_rows(
    mongodb: Any,
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    """Strategy position rows with an entry or exit in ``[start, end]``.

    The stored times mix datetimes and ISO strings, and a typed range filter would
    silently miss one kind. So the query pre-filters on both kinds with a margin
    (petrosa-data-manager#911: only the window crosses the network, not the whole
    collection), and ``_in_window`` keeps the exact semantics on what comes back.
    """
    rows = await _fetch_rows(mongodb, _window_prefilter(start, end), _POSITION_FIELDS)
    return [row for row in rows if _in_window(row, start, end)]


# petrosa-data-manager#962: the 30-day read is bandwidth-bound (~16 s), so refreshes after the first read only
# the rows changed since the previous read and merge them into a process-level copy.
# Clock-skew margin on the incremental cut, a full re-read to correct drift (deleted rows inside the window),
# and the oldest copy that is still served when a read fails. Labelled fallbacks.
INCREMENTAL_MARGIN = timedelta(seconds=60)
FULL_REREAD_INTERVAL = timedelta(hours=6)
MAX_STALE_AGE = timedelta(hours=24)
# One copy per window length (the stats refresh and the report routes use different ones). The bound counts the
# pinned window too. Over the bound, the least recently refreshed copy of another window is dropped first: the
# copy of the production window (the stats refresh, 30 days) is never evicted by other window lengths.
MAX_CACHED_WINDOWS = 3
PINNED_WINDOW_SECONDS = 30 * 86400.0
# petrosa-data-manager#1006: a copy of a span nobody asks for again would hold up to MAX_POSITION_ROWS rows
# forever, so non-pinned copies not refreshed for this long are dropped on the next read.
INACTIVE_WINDOW_TTL = timedelta(hours=24)

position_read_total = Counter(
    "data_manager_ground_truth_position_read_total",
    "strategy_positions reads for the exchange ground truth by mode and result",
    ["mode", "result"],
)
position_read_seconds = Gauge(
    "data_manager_ground_truth_position_read_last_seconds",
    "Duration of the last successful strategy_positions read by mode",
    ["mode"],
)
position_cache_rows = Gauge(
    "data_manager_ground_truth_position_cache_rows",
    "Rows held in the strategy_positions copy, by window length in days",
    ["window_days"],
)


def _now() -> datetime:
    return datetime.now(UTC)


def _row_key(row: dict[str, Any]) -> str:
    key = row.get("strategy_position_id")
    return str(key) if key else f"_id:{row.get('_id')}"


class _WindowCopy:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.read_started: datetime = _now()  # start of the last successful read
        self.full_started: datetime = self.read_started  # start of the last full read
        self.end: datetime | None = None


class PositionRowCache:
    """Process-level copy of the window rows, refreshed incrementally.

    The rows returned equal ``read_position_rows`` for the same window: same ids, same values. Documents
    deleted from the collection leave the copy when they fall out of the window or at the next full re-read
    (at most ``FULL_REREAD_INTERVAL``). Known limits: a delete is visible only after that full re-read, and a
    write whose ``_updated_at`` lags the previous read start by more than ``INCREMENTAL_MARGIN`` (clock skew)
    is missed until then. Each pod holds its own copy.
    """

    def __init__(self) -> None:
        self._owner: Any = None
        self._copies: dict[float, _WindowCopy] = {}
        self._lock = asyncio.Lock()

    async def read(
        self, mongodb: Any, start: datetime, end: datetime
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """The rows plus ``{"source": "fresh"|"last_good", "age_seconds": float}``."""
        async with self._lock:
            if mongodb is not self._owner:
                self._owner, self._copies = mongodb, {}
            span = (end - start).total_seconds()
            copy = self._copies.get(span)
            now = _now()
            full = (
                copy is None
                or (copy.end is not None and end < copy.end)
                or now - copy.full_started >= FULL_REREAD_INTERVAL
            )
            mode = "full" if full else "incremental"
            began = time.monotonic()
            try:
                rows = await self._refresh(mongodb, start, end, copy, full, now, span)
            except GroundTruthInputError:
                position_read_total.labels(mode, "failure").inc()
                raise
            except Exception as exc:
                position_read_total.labels(mode, "failure").inc()
                if copy is None or now - copy.read_started > MAX_STALE_AGE:
                    raise
                age = (now - copy.read_started).total_seconds()
                logger.error(
                    "strategy_positions %s read failed (%s: %s); serving the copy from %.0f s ago",
                    mode,
                    type(exc).__name__,
                    exc,
                    age,
                )
                served = [r for r in copy.rows.values() if _in_window(r, start, end)]
                return served, {"source": "last_good", "age_seconds": round(age, 1)}
            seconds = time.monotonic() - began
            position_read_total.labels(mode, "success").inc()
            position_read_seconds.labels(mode).set(seconds)
            logger.info(
                "strategy_positions %s read: %d rows in %.2f s",
                mode,
                len(rows),
                seconds,
            )
            self._drop_inactive(now)
            return rows, {"source": "fresh", "age_seconds": 0.0}

    def _drop_inactive(self, now: datetime) -> None:
        for key in [
            k
            for k, c in self._copies.items()
            if k != PINNED_WINDOW_SECONDS and now - c.read_started > INACTIVE_WINDOW_TTL
        ]:
            del self._copies[key]
            position_cache_rows.remove(f"{key / 86400:g}")

    async def _refresh(
        self,
        mongodb: Any,
        start: datetime,
        end: datetime,
        copy: _WindowCopy | None,
        full: bool,
        now: datetime,
        span: float,
    ) -> list[dict[str, Any]]:
        fields = {**_POSITION_FIELDS, "_id": 1}
        if full or copy is None:
            fetched = await _fetch_rows(mongodb, _window_prefilter(start, end), fields)
            merged: dict[str, dict[str, Any]] = {}
        else:
            since = copy.read_started - INCREMENTAL_MARGIN
            # Rows changed since the last read, and rows that predate the stamp and are new.
            query = {
                "$or": [
                    {"_updated_at": {"$gte": since}},
                    {"_updated_at": {"$exists": False}, "timestamp": {"$gte": since}},
                ]
            }
            fetched = await _fetch_rows(mongodb, query, fields)
            merged = dict(copy.rows)
        for row in fetched:
            key = _row_key(row)
            row.pop("_id", None)
            if _in_window(row, start, end):
                merged[key] = row
            else:  # a changed row that left the window
                merged.pop(key, None)
        merged = {k: r for k, r in merged.items() if _in_window(r, start, end)}
        if len(merged) > MAX_POSITION_ROWS:
            raise GroundTruthInputError(
                f"strategy_positions read exceeded {MAX_POSITION_ROWS} rows"
            )
        new = _WindowCopy()
        new.rows, new.read_started, new.end = merged, now, end
        new.full_started = now if full or copy is None else copy.full_started
        self._copies.pop(
            span, None
        )  # re-insert last: the dict order is least recently refreshed first
        self._copies[span] = new
        while len(self._copies) > MAX_CACHED_WINDOWS:
            # More than one over the bound cannot happen, so a non-pinned copy always exists.
            victim = next(k for k in self._copies if k != PINNED_WINDOW_SECONDS)
            del self._copies[victim]
            position_cache_rows.remove(f"{victim / 86400:g}")
        position_cache_rows.labels(f"{span / 86400:g}").set(len(merged))
        return list(merged.values())


POSITION_CACHE = PositionRowCache()


def read_order_journal(
    mysql: Any, start: datetime, end: datetime
) -> tuple[dict[str, str], dict[str, set[str]], set[str], list[str]]:
    """Order -> strategy, entry order -> exit orders, symbols, and conflicting orders."""
    engine = mysql._ensure_connected()
    statement = text(
        "SELECT order_id, strategy_id, event_type, symbol, payload "
        "FROM execution_events "
        "WHERE timestamp >= :start AND timestamp <= :end "
        "AND event_type IN :events "
        "LIMIT :cap"
    ).bindparams(bindparam("events", expanding=True))
    params = {
        "events": list(_JOURNAL_EVENTS),
        "start": (start - JOURNAL_MARGIN).replace(tzinfo=None),
        "end": (end + JOURNAL_MARGIN).replace(tzinfo=None),
        "cap": MAX_JOURNAL_ROWS + 1,
    }
    with engine.begin() as connection:
        rows = connection.execute(statement, params).mappings().all()
    if len(rows) > MAX_JOURNAL_ROWS:
        raise GroundTruthInputError(
            f"execution_events read exceeded {MAX_JOURNAL_ROWS} rows"
        )

    order_strategy: dict[str, str] = {}
    conflicts: set[str] = set()
    exits: dict[str, set[str]] = {}
    symbols: set[str] = set()
    for row in rows:
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        if row.get("symbol"):
            symbols.add(str(row["symbol"]))
        strategy = str(row.get("strategy_id") or "")
        order_ids = [str(row.get("order_id") or "")]
        if row.get("event_type") == "position_closed":
            entry = payload.get("entry_order_id")
            exit_ = payload.get("exit_order_id")
            if entry and exit_:
                exits.setdefault(str(entry), set()).add(str(exit_))
            order_ids.append(str(exit_ or ""))
        for order_id in order_ids:
            if not order_id or order_id.startswith("reconcile-"):
                continue
            if not strategy or strategy == "unknown":
                continue
            known = order_strategy.get(order_id)
            if known is not None and known != strategy:
                conflicts.add(order_id)
            order_strategy.setdefault(order_id, strategy)
    for order_id in conflicts:
        order_strategy.pop(order_id, None)
    return order_strategy, exits, symbols, sorted(conflicts)


def _known_strategy(value: Any) -> str:
    """The strategy id, or "" when the row names none: ``unknown`` is a missing value, never a strategy."""
    strategy = str(value or "")
    return "" if strategy == "unknown" else strategy


async def read_position_strategies(mongodb: Any, order_ids: set[str]) -> dict[str, str]:
    """Order -> strategy from the ``positions`` rows opened by ``order_ids``.

    An audited repair (``PUT /positions/{id}``) writes only this collection, so without this read a corrected
    ``strategy_id`` never reached the stats. It is read on every call and never cached: a repair counts on the
    next refresh. An order whose rows name two strategies stays unmapped. The ids are looked up in chunks of
    ``POSITION_ORDER_CHUNK``; a failed chunk fails the whole read.
    """
    wanted = sorted(order_ids)
    rows: list[dict[str, Any]] = []
    for start in range(0, len(wanted), POSITION_ORDER_CHUNK):
        ids: list[Any] = list(wanted[start : start + POSITION_ORDER_CHUNK])
        ids += [int(i) for i in ids if i.isdecimal()]
        cursor = (
            mongodb.db["positions"]
            .find(
                # The status range matches every status. It is there so the read can use the
                # (status, entry_order_id) index instead of a collection scan (#955).
                {"status": {"$gte": ""}, "entry_order_id": {"$in": ids}},
                {"_id": 0, "entry_order_id": 1, "strategy_id": 1},
            )
            .batch_size(POSITION_READ_BATCH_SIZE)
        )
        # The row cap is for all chunks together.
        room = MAX_POSITION_ROWS + 1 - len(rows)
        rows += await cursor.limit(room).to_list(length=room)
        if len(rows) > MAX_POSITION_ROWS:
            raise GroundTruthInputError(
                f"positions read exceeded {MAX_POSITION_ROWS} rows"
            )
    found: dict[str, set[str]] = {}
    for row in rows:
        strategy = _known_strategy(row.get("strategy_id"))
        if strategy:
            found.setdefault(str(row["entry_order_id"]), set()).add(strategy)
    return {order: next(iter(s)) for order, s in found.items() if len(s) == 1}


async def compute_ground_truth(
    db_manager: Any,
    window_days: float,
    client: ExchangeHistoryClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read every input for the window and build the report."""
    mongodb = getattr(db_manager, "mongodb_adapter", None)
    mysql = getattr(db_manager, "mysql_adapter", None)
    if mongodb is None or mysql is None:
        raise GroundTruthInputError("MongoDB and MySQL are both required")
    end = now or datetime.now(UTC)
    start = end - timedelta(days=window_days)
    client = client or ExchangeHistoryClient()

    rows, position_info = await POSITION_CACHE.read(mongodb, start, end)
    order_strategy, _journal_exits, symbols, conflicts = await asyncio.to_thread(
        read_order_journal, mysql, start, end
    )
    symbols |= {str(r["symbol"]) for r in rows if r.get("symbol")}

    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    fills: list[dict[str, Any]] = []
    orders: list[dict[str, Any]] = []
    history_started = time.monotonic()
    for symbol in sorted(symbols):
        fills += await client.fills(symbol, start_ms, end_ms)
        orders += await client.orders(symbol, start_ms, end_ms)
    logger.info(
        "ground truth: exchange history read in %.1f s (symbols=%d, fills=%d, orders=%d)",
        time.monotonic() - history_started,
        len(symbols),
        len(fills),
        len(orders),
    )

    # The ledger's entry orders are a second source for order -> strategy; the
    # journal wins, and an order claimed by two strategies stays unmapped.
    for row in rows:
        order_id = str(row.get("entry_order_id") or "")
        strategy = _known_strategy(row.get("strategy_id"))
        if order_id and strategy and order_id not in conflicts:
            known = order_strategy.setdefault(order_id, strategy)
            if known != strategy:
                conflicts.append(order_id)
                order_strategy.pop(order_id, None)
    # Only opening legs carry a strategy (see exchange_episodes), so closing orders are not looked up.
    opening = {
        leg.order_id
        for episode in build_episodes(fills)
        for leg in episode.legs
        if leg.opening
    }
    unmapped = opening - set(order_strategy) - set(conflicts)
    repaired: dict[str, str] | None
    try:
        repaired = await read_position_strategies(mongodb, unmapped)
    except Exception as exc:  # those orders stay unmapped, as they were without it
        repaired = None
        logger.warning(
            "ground truth: positions read for %d unmapped opening orders failed: %s",
            len(unmapped),
            type(exc).__name__,
        )
    order_strategy.update(repaired or {})
    report = build_ground_truth_v2(fills, orders, order_strategy, rows)
    report["metadata"] = {
        "calculated_at": datetime.now(UTC).isoformat(),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "symbols": sorted(symbols),
        "position_rows": len(rows),
        "orders": len(orders),
        "order_strategy_conflicts": sorted(set(conflicts)),
        # Orders only a ``positions`` row could name; None when that read failed.
        "orders_mapped_by_positions": None if repaired is None else len(repaired),
        "method": "exchange flat-to-flat episodes (v2)",
        "source": "binance-testnet-userTrades-via-tradeengine",
    }
    if position_info["source"] != "fresh":
        report["metadata"]["position_rows_source"] = position_info["source"]
        report["metadata"]["position_rows_age_seconds"] = position_info["age_seconds"]
    return report
