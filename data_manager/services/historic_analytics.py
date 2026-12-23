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
#: ``payload``; JSON_REMOVE or JSON_EXTRACT of payload keys measured 5.4 to 9.6 s, so no key projection helps
#: without an index or schema change). Later reads only re-read the newest window and keep older rows.
INCREMENTAL_OVERLAP = timedelta(hours=24)
INCREMENTAL_FULL_REFRESH_SECONDS = 6 * 3600
_INCREMENTAL_LOCK = threading.Lock()
# shortcut: one entry per (adapter, strategy, limit); few keys exist, so it is never pruned.
_INCREMENTAL_CACHE: dict[
    tuple[int, str | None, int], tuple[Any, float, list[dict[str, Any]]]
] = {}


def _copy_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fresh dicts (and payload dicts) so a caller that edits a row cannot change the cache."""
    return [
        {**r, "payload": dict(r["payload"])}
        if isinstance(r, dict) and isinstance(r.get("payload"), dict)
        else dict(r)
        if isinstance(r, dict)
        else r
        for r in rows
    ]


def read_execution_events_incremental(
    mysql: Any,
    *,
    strategy_id: str | None = None,
    limit: int = MAX_ANALYTICS_ROWS,
) -> tuple[list[dict[str, Any]], str | None]:
    """Same rows as :func:`read_execution_events` (fills, oldest first), re-reading only a recent window.

    The first read, a read older than ``INCREMENTAL_FULL_REFRESH_SECONDS`` and any read the window cannot
    serve (no datetime timestamps, more rows than ``limit``) do the full read. Otherwise rows older than
    ``INCREMENTAL_OVERLAP`` before the newest cached row come from the cache, the rest are read again, so a
    row that lands late is picked up when it is at most that old.
    """
    key = (id(mysql), strategy_id, limit)
    with _INCREMENTAL_LOCK:
        cached = _INCREMENTAL_CACHE.get(key)
    now = time.monotonic()
    # The entry holds the adapter itself, so a reused ``id`` of a dead adapter never matches.
    if (
        cached is not None
        and cached[0] is mysql
        and now - cached[1] < INCREMENTAL_FULL_REFRESH_SECONDS
    ):
        stamps = [v for r in cached[2] if isinstance(v := r.get("timestamp"), datetime)]
        if stamps and len(stamps) == len(cached[2]):
            cutoff: datetime = max(stamps) - INCREMENTAL_OVERLAP
            recent = mysql.query_range(
                "execution_events",
                cutoff,
                datetime(9999, 1, 1, tzinfo=cutoff.tzinfo),
                columns=EXECUTION_EVENT_ANALYTICS_COLUMNS,
            )
            fresh = _filter_events(recent, strategy_id=strategy_id)
            if all(isinstance(r.get("timestamp"), datetime) for r in fresh):
                rows = [r for r in cached[2] if r["timestamp"] < cutoff] + fresh
                if len(rows) <= limit:
                    with _INCREMENTAL_LOCK:
                        _INCREMENTAL_CACHE[key] = (mysql, cached[1], rows)
                    return _copy_rows(rows), _watermark(rows)
    rows, mark = read_execution_events(mysql, strategy_id=strategy_id, limit=limit)
    with _INCREMENTAL_LOCK:
        _INCREMENTAL_CACHE[key] = (mysql, now, rows)
    return _copy_rows(rows), mark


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
