"""A ``pnl_events`` stand-in that runs the drawdown pipeline without a MongoDB server."""

from __future__ import annotations

from typing import Any

import mongomock

_RUNNING_SUM = {"documents": ["unbounded", "current"]}


class _Cursor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        return self._rows if length is None else self._rows[:length]


class PnlEventsStore:
    """mongomock runs every stage except ``$setWindowFields``, which it lacks.

    That stage is run here, for the two operators the pipeline uses.
    """

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._db = mongomock.MongoClient().db
        if events:
            self._db.pnl_events.insert_many([dict(event) for event in events])

    def aggregate(self, pipeline: list[dict[str, Any]]) -> _Cursor:
        match, window, *rest = pipeline
        spec = window["$setWindowFields"]
        ((sort_field, direction),) = spec["sortBy"].items()
        assert direction == 1
        inputs = {
            name: how.get("$sum", how.get("$locf"))
            for name, how in spec["output"].items()
        }
        rows = list(
            self._db.pnl_events.aggregate(
                [match, {"$project": {"_id": 0, sort_field: 1, **inputs}}]
            )
        )
        if not rows:
            return _Cursor([])  # as a server does; mongomock's $group returns a row
        rows.sort(key=lambda row: row[sort_field])
        for name, how in spec["output"].items():
            _run_window(rows, name, how)
        self._db.windowed.drop()
        self._db.windowed.insert_many(rows)
        return _Cursor(list(self._db.windowed.aggregate(rest)))


def _run_window(rows: list[dict[str, Any]], name: str, how: dict[str, Any]) -> None:
    """Replace each row's own value with the running sum or the last non-null value."""
    value: Any = 0 if "$sum" in how else None
    if "$sum" in how:
        assert how["window"] == _RUNNING_SUM
    for row in rows:
        own = row.get(name)
        if "$sum" in how:
            value += own
        elif own is not None:
            value = own
        row[name] = value
