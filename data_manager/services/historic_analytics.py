"""Bounded readers for analytics data in the durable MySQL copy."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from data_manager.services.round_book import FILL_EVENT_TYPES

MAX_ANALYTICS_ROWS = 200_000
EXECUTION_EVENT_ANALYTICS_COLUMNS = (
    "timestamp",
    "decision_id",
    "order_id",
    "strategy_id",
    "event_type",
    "symbol",
    "side",
    "qty",
    "fill_qty",
    "fill_quantity",
    "price",
    "fill_price",
    "fill_time",
    "reason",
    "fee",
    "fee_asset",
    "pnl",
    "payload",
)


def get_mysql_adapter(manager: Any) -> Any:
    adapter = getattr(manager, "__dict__", {}).get("mysql_adapter") if manager else None
    if adapter is None:
        return None
    if not callable(getattr(adapter, "query_range", None)):
        return None
    return adapter


def is_historic_analytics_adapter(adapter: Any) -> bool:
    """Return whether an adapter supports the bounded analytics read API."""
    return callable(getattr(adapter, "find_paginated", None))


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _watermark(rows: list[dict[str, Any]]) -> str | None:
    dates = [parsed for row in rows if (parsed := _as_datetime(row.get("timestamp")))]
    return max(dates).isoformat() if dates else None


def _filter_events(
    rows: list[dict[str, Any]],
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    strategy_id: str | None = None,
    event_types: set[str] = FILL_EVENT_TYPES,
) -> list[dict[str, Any]]:
    selected = []
    for row in rows:
        if row.get("event_type") not in event_types:
            continue
        if strategy_id is not None and str(row.get("strategy_id") or "") != strategy_id:
            continue
        timestamp = _as_datetime(row.get("timestamp"))
        if start and (timestamp is None or timestamp < start):
            continue
        if end and (timestamp is None or timestamp >= end):
            continue
        selected.append(row)
    return selected


def read_execution_events(
    mysql: Any,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    strategy_id: str | None = None,
    limit: int = MAX_ANALYTICS_ROWS,
    event_types: set[str] = FILL_EVENT_TYPES,
) -> tuple[list[dict[str, Any]], str | None]:
    if start is not None and end is not None:
        rows = mysql.query_range("execution_events", start, end, limit=limit)
    else:
        rows, _ = mysql.find_paginated(
            "execution_events",
            filter_dict={
                **({"strategy_id": strategy_id} if strategy_id else {}),
                "event_type": sorted(event_types),
            },
            sort_list=[("timestamp", 1)],
            limit=limit,
            columns=EXECUTION_EVENT_ANALYTICS_COLUMNS,
            include_total=False,
        )
    selected = _filter_events(
        rows,
        start=start,
        end=end,
        strategy_id=strategy_id,
        event_types=event_types,
    )
    return selected, _watermark(selected)


#: dm#1103: the full fills read costs 7 to 8.5 s live for 5,180 rows (row lookups plus the off-page JSON
#: ``payload``). Between full reads, one shared read of the fills of the last ``WINDOW_OVERLAP`` replaces the
#: cached rows of that window. The cut-off is the CLOCK, never a row timestamp (the first try, dm#1106, used the
#: strategy's last fill and re-read weeks of rows for a strategy that had not traded lately).
WINDOW_OVERLAP = timedelta(hours=24)
FULL_REFRESH_SECONDS = 6 * 3600
WINDOW_MAX_ROWS = 20_000
_WINDOW_LOCK = threading.Lock()
# shortcut: one entry per (adapter, limit), shared by every strategy; never pruned, there are few keys.
_WINDOW_CACHE: dict[tuple[int, int], tuple[Any, float, list[dict[str, Any]]]] = {}
_KEYED_COLUMNS = ("event_key", *EXECUTION_EVENT_ANALYTICS_COLUMNS)


def _public(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies without ``event_key``, so a caller cannot change the cache and sees the same shape as the full read."""
    out = []
    for r in rows:
        c = {k: v for k, v in r.items() if k != "event_key"}
        if isinstance(c.get("payload"), dict):
            c["payload"] = dict(c["payload"])
        out.append(c)
    return out


def _window_merge(
    mysql: Any, cached_rows: list[dict[str, Any]], limit: int
) -> list[dict[str, Any]] | None:
    """The cached fills with the last ``WINDOW_OVERLAP`` replaced by a fresh read; ``None`` on any doubt."""
    if not cached_rows:
        return None
    sample = cached_rows[0].get("timestamp")
    if not isinstance(sample, datetime):
        return None
    tz = sample.tzinfo
    if any(
        not isinstance(r.get("timestamp"), datetime)
        or r["timestamp"].tzinfo != tz
        or not isinstance(r.get("event_key"), str)
        for r in cached_rows
    ):
        return None
    cutoff = datetime.now(UTC) - WINDOW_OVERLAP
    if tz is None:
        cutoff = cutoff.replace(tzinfo=None)
    try:
        recent = mysql.query_range(
            "execution_events",
            cutoff,
            datetime(9999, 1, 1, tzinfo=tz),
            limit=WINDOW_MAX_ROWS,
            columns=_KEYED_COLUMNS,
            event_types=sorted(FILL_EVENT_TYPES),
        )
    except TypeError:  # an adapter without the event_types filter
        return None
    if len(recent) >= WINDOW_MAX_ROWS:
        return None
    fresh = _filter_events(recent)
    if len(fresh) != len(recent) or any(
        not isinstance(r.get("event_key"), str)
        or not isinstance(r.get("timestamp"), datetime)
        or r["timestamp"].tzinfo != tz
        or r["timestamp"] < cutoff
        for r in fresh
    ):
        return None
    fresh_keys = {r["event_key"] for r in fresh}
    kept = [
        r
        for r in cached_rows
        if r["timestamp"] < cutoff and r["event_key"] not in fresh_keys
    ]
    rows = kept + fresh
    return rows if len(rows) < limit else None


def read_execution_events_incremental(
    mysql: Any,
    *,
    strategy_id: str | None = None,
    limit: int = MAX_ANALYTICS_ROWS,
) -> tuple[list[dict[str, Any]], str | None]:
    """Same rows as :func:`read_execution_events` (fills, oldest first), without re-reading old fills.

    The first read, a read older than ``FULL_REFRESH_SECONDS`` and any read the window cannot serve do the
    full read. Otherwise the fills older than now minus ``WINDOW_OVERLAP`` come from the cache and the rest
    are read again by row key, so edited rows replace and deleted rows drop out. A row stamped older than
    that window that changes later is missed until the next full read. Rows with equal timestamps may
    come in another order than the full read gives them.
    """
    key = (id(mysql), limit)
    with _WINDOW_LOCK:
        cached = _WINDOW_CACHE.get(key)
    rows: list[dict[str, Any]] | None = None
    started = time.monotonic()
    # The entry holds the adapter itself, so a reused ``id`` of a dead adapter never matches.
    if (
        cached is not None
        and cached[0] is mysql
        and started - cached[1] < FULL_REFRESH_SECONDS
    ):
        rows = _window_merge(mysql, cached[2], limit)
        if rows is not None:
            with _WINDOW_LOCK:
                _WINDOW_CACHE[key] = (mysql, cached[1], rows)
    if rows is None:
        rows, _ = mysql.find_paginated(
            "execution_events",
            filter_dict={"event_type": sorted(FILL_EVENT_TYPES)},
            sort_list=[("timestamp", 1)],
            limit=limit,
            columns=_KEYED_COLUMNS,
            include_total=False,
        )
        rows = _filter_events(rows)
        if len(rows) >= limit:
            # The limit would cut a per-strategy read differently, so do not share this read.
            with _WINDOW_LOCK:
                _WINDOW_CACHE.pop(key, None)
            return read_execution_events(mysql, strategy_id=strategy_id, limit=limit)
        with _WINDOW_LOCK:
            _WINDOW_CACHE[key] = (mysql, started, rows)
    selected = _filter_events(rows, strategy_id=strategy_id)
    return _public(selected), _watermark(selected)


def read_traded_strategy_ids(
    mysql: Any, *, limit: int = MAX_ANALYTICS_ROWS
) -> list[str]:
    """The strategy ids of the newest fills, reading only that column (dm#1100).

    The performance seed needs the ids, not the rows. ``read_execution_events`` selects the JSON ``payload``
    of every fill, about 7 s live for 5,000 fills, and its cost grows with the table.
    """
    rows, _ = mysql.find_paginated(
        "execution_events",
        filter_dict={"event_type": sorted(FILL_EVENT_TYPES)},
        sort_list=[("timestamp", -1)],
        limit=limit,
        columns=("strategy_id",),
        include_total=False,
    )
    return list(
        dict.fromkeys(str(r["strategy_id"]) for r in rows if r.get("strategy_id"))
    )


def read_table(
    mysql: Any, table: str, *, limit: int = MAX_ANALYTICS_ROWS
) -> list[dict[str, Any]]:
    rows, _ = mysql.find_paginated(table, sort_list=[("timestamp", 1)], limit=limit)
    return rows
