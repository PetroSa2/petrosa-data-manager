"""dm#1103: the shared, clock-based window read of fills equals the full read."""

from datetime import UTC, datetime, timedelta

from data_manager.services import historic_analytics as ha

NOW = datetime.now(UTC).replace(tzinfo=None)


def _row(key, strategy, minutes_ago, typ="filled", price=1):
    return {
        "event_key": key,
        "strategy_id": strategy,
        "event_type": typ,
        "timestamp": NOW - timedelta(minutes=minutes_ago),
        "price": price,
        "payload": {"k": key},
    }


class FakeMysql:
    def __init__(self, rows):
        self.rows = rows
        self.window_calls = []
        self.full_calls = 0

    def find_paginated(self, table, *, filter_dict, limit, **_kw):
        self.full_calls += 1
        out = [r for r in self.rows if r["event_type"] in filter_dict["event_type"]]
        return sorted(out, key=lambda r: r["timestamp"])[:limit], 0

    def query_range(self, table, start, end, *, limit, event_types, **_kw):
        self.window_calls.append(start)
        out = [
            r
            for r in self.rows
            if r["event_type"] in event_types and start <= r["timestamp"] < end
        ]
        return sorted(out, key=lambda r: r["timestamp"])[:limit]


def _same(db, strategy):
    got = ha.read_execution_events_incremental(db, strategy_id=strategy)
    want = ha.read_execution_events(db, strategy_id=strategy)
    got_rows = [{k: v for k, v in r.items() if k != "event_key"} for r in got[0]]
    want_rows = [{k: v for k, v in r.items() if k != "event_key"} for r in want[0]]
    assert got_rows == want_rows and got[1] == want[1]


def _db():
    return FakeMysql(
        [
            _row("a", "old", 60 * 24 * 30),  # last fill of "old" is 30 days back
            _row("b", "new", 60 * 30),
            _row("c", "new", 90),
            _row("r", "new", 10, typ="rejected"),
        ]
    )


def test_cutoff_comes_from_the_clock_not_a_row():
    db = _db()
    ha.read_execution_events_incremental(db, strategy_id="old")
    ha.read_execution_events_incremental(db, strategy_id="old")
    assert db.full_calls == 1 and len(db.window_calls) == 1
    age = datetime.now(UTC).replace(tzinfo=None) - db.window_calls[0]
    assert timedelta(hours=23, minutes=59) < age < timedelta(hours=24, minutes=1)


def test_late_edited_and_deleted_rows_match_the_full_read():
    db = _db()
    for s in ("old", "new", None):
        _same(db, s)
    db.rows.append(_row("late", "old", 180))  # late row inside the overlap
    db.rows[2]["price"] = 9  # edited row inside the window
    for s in ("old", "new", None):
        _same(db, s)
    db.rows.remove(db.rows[2])  # deleted row inside the window
    for s in ("old", "new", None):
        _same(db, s)
    assert len(db.window_calls) >= 6


def test_row_older_than_the_window_is_missed_until_the_full_refresh():
    db = _db()
    ha.read_execution_events_incremental(db)
    db.rows.append(_row("very_late", "new", 60 * 24 * 3))
    rows, _ = ha.read_execution_events_incremental(db)
    assert len(rows) == 3
    key = (id(db), ha.MAX_ANALYTICS_ROWS)
    entry = ha._WINDOW_CACHE[key]
    ha._WINDOW_CACHE[key] = (entry[0], entry[1] - 7 * 3600, entry[2])
    assert len(ha.read_execution_events_incremental(db)[0]) == 4


def test_callers_cannot_change_the_cache_and_event_key_is_hidden():
    db = _db()
    rows, _ = ha.read_execution_events_incremental(db)
    rows[0]["payload"]["k"] = "changed"
    assert "event_key" not in rows[0]
    assert ha.read_execution_events_incremental(db)[0][0]["payload"]["k"] == "a"


def test_doubts_fall_back_to_the_full_read():
    db = _db()
    ha.read_execution_events_incremental(db, limit=3)  # limit reached: not cached
    ha.read_execution_events_incremental(db, limit=3)
    assert db.full_calls == 4 and db.window_calls == []

    class NoFilter:
        def __init__(self, rows):
            self.inner = FakeMysql(rows)
            self.full_calls = 0

        def find_paginated(self, *a, **k):
            self.full_calls += 1
            return self.inner.find_paginated(*a, **k)

        def query_range(self, table, start, end, *, limit):  # no event_types
            return []

    nf = NoFilter(_db().rows)
    ha.read_execution_events_incremental(nf)
    assert len(ha.read_execution_events_incremental(nf)[0]) == 3
    assert nf.full_calls == 2
