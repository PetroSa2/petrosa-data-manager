from datetime import UTC, datetime, timedelta

from data_manager.maintenance import funding_rates_rates_quarantine_1056 as m


def test_within_tolerance_edges():
    assert m.within_tolerance(900, 900)
    assert m.within_tolerance(855, 900)
    assert not m.within_tolerance(854, 900)
    assert not m.within_tolerance(1000, 900)


def test_max_gap_hours():
    t = datetime(2026, 8, 21, tzinfo=UTC)
    times = [t, t + timedelta(hours=8), t + timedelta(hours=24)]
    assert m.max_gap_hours(times) == 16.0
    assert m.max_gap_hours([t]) == 0.0
