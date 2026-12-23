"""dm#1103: the incremental fills read returns the rows of the full read and re-reads only a recent window."""

from datetime import datetime, timedelta

import pytest

from data_manager.services import historic_analytics as ha

T0 = datetime(2026, 12, 1)
BIG = "x" * 400


def _row(i: int, event_type: str = "filled", strategy: str = "s1") -> dict:
    return {
        "timestamp": T0 + timedelta(minutes=6 * i),
        "decision_id": f"d{i}",
        "order_id": str(i),
        "strategy_id": strategy,
        "event_type": event_type,
        "symbol": "BTCUSDT",
        "side": "SELL",
        "fill_qty": "0.0005",
        "price": "47146.4",
        "fee": "0.0094",
        "pnl": "0E-8",
        "payload": {
            "position_id": f"p{i}",
            "position_side": "SHORT",
            "client_order_id": BIG,
        },
    }


class FakeMySQL:
    """Serves fills with find_paginated and a time range with query_range, counting rows served."""

    def __init__(self, rows):
        self.rows = rows
        self.served = 0
        self.full_reads = 0

    def find_paginated(
        self, table, *, filter_dict, sort_list, limit, columns, include_total
    ):
        self.full_reads += 1
        wanted = set(filter_dict["event_type"])
        out = [r for r in self.rows if r["event_type"] in wanted]
        if "strategy_id" in filter_dict:
            out = [r for r in out if r["strategy_id"] == filter_dict["strategy_id"]]
        out = sorted(out, key=lambda r: r["timestamp"])[:limit]
        self.served += len(out)
        return [{**r, "payload": dict(r["payload"])} for r in out], len(out)

    def query_range(self, table, start, end, **kwargs):
        out = sorted(
            (r for r in self.rows if start <= r["timestamp"] < end),
            key=lambda r: r["timestamp"],
        )
        self.served += len(out)
        return [{**r, "payload": dict(r["payload"])} for r in out]


@pytest.fixture(autouse=True)
def _clean_cache():
    ha._INCREMENTAL_CACHE.clear()
    yield
    ha._INCREMENTAL_CACHE.clear()


def _live_shaped(n: int = 5200) -> list[dict]:
    rows = [
        _row(i, "filled" if i % 3 else "partial_fill", f"s{i % 4}") for i in range(n)
    ]
    rows += [_row(n + i, "position_closed") for i in range(50)]  # not fills
    return rows


def test_second_read_serves_only_the_recent_window_and_equals_the_full_read():
    mysql = FakeMySQL(_live_shaped())
    first, _ = ha.read_execution_events_incremental(mysql)
    assert len(first) == 5200
    assert mysql.served == 5200
    mysql.served = 0
    # New fills, a non-fill, and a late fill that is only 3 minutes older than the newest cached row.
    mysql.rows += [_row(6000 + i, "filled", "s1") for i in range(20)]
    mysql.rows.append(_row(6100, "position_closed"))
    late = _row(5199, "filled", "s9")
    late["timestamp"] = T0 + timedelta(minutes=6 * 5199 - 3)
    mysql.rows.append(late)

    second, watermark = ha.read_execution_events_incremental(mysql)

    assert mysql.full_reads == 1
    assert (
        mysql.served < 5200 * 0.2
    )  # main re-reads all 5,200+ rows; this reads the window only
    expected, expected_mark = ha.read_execution_events(FakeMySQL(mysql.rows))
    assert second == expected
    assert watermark == expected_mark
    assert len(second) == 5200 + 20 + 1


def test_strategy_read_equals_the_full_read():
    mysql = FakeMySQL(_live_shaped())
    ha.read_execution_events_incremental(mysql, strategy_id="s2")
    mysql.rows.append(_row(7000, "filled", "s2"))
    mysql.rows.append(_row(7001, "filled", "s3"))
    got, _ = ha.read_execution_events_incremental(mysql, strategy_id="s2")
    expected, _ = ha.read_execution_events(FakeMySQL(mysql.rows), strategy_id="s2")
    assert got == expected
    assert got[-1]["order_id"] == "7000"


def test_a_late_row_older_than_the_window_waits_for_the_full_refresh(monkeypatch):
    mysql = FakeMySQL(_live_shaped(300))
    ha.read_execution_events_incremental(mysql)
    old = _row(1, "filled", "s9")
    old["timestamp"] = T0 + timedelta(seconds=30)
    mysql.rows.append(old)
    # the 24 h window would cover it: shrink the window
    monkeypatch.setattr(ha, "INCREMENTAL_OVERLAP", timedelta(minutes=10))
    missed, _ = ha.read_execution_events_incremental(mysql)
    assert len(missed) == 300
    monkeypatch.setattr(ha, "INCREMENTAL_FULL_REFRESH_SECONDS", 0)
    caught, _ = ha.read_execution_events_incremental(mysql)
    assert len(caught) == 301
    assert caught == ha.read_execution_events(FakeMySQL(mysql.rows))[0]


def test_a_caller_editing_returned_rows_does_not_change_the_cache():
    mysql = FakeMySQL(_live_shaped(50))
    first, _ = ha.read_execution_events_incremental(mysql)
    first[0]["payload"]["position_id"] = "edited"
    first[0]["pnl"] = "edited"
    again, _ = ha.read_execution_events_incremental(mysql)
    assert again[0]["payload"]["position_id"] == "p0"
    assert again[0]["pnl"] == "0E-8"


def test_more_rows_than_the_limit_falls_back_to_the_full_read():
    mysql = FakeMySQL(_live_shaped(100))
    ha.read_execution_events_incremental(mysql, limit=100)
    mysql.rows.append(_row(9000, "filled"))
    rows, _ = ha.read_execution_events_incremental(mysql, limit=100)
    assert rows == ha.read_execution_events(FakeMySQL(mysql.rows), limit=100)[0]
    assert len(rows) == 100
