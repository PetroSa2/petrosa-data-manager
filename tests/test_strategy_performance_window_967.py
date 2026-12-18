"""strategy/performance honours from/to and reports an unattributed row (petrosa-data-manager#967)."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from data_manager.services.strategy_stats_exchange import (
    WindowNotServed,
    build_strategy_stats,
    compact_episodes,
    serve_window,
    strategy_pnl_report,
)

END = datetime(2026, 12, 5, 22, 0, tzinfo=UTC)
START = END - timedelta(days=30)


def _ms(hours_ago: float) -> int:
    return int((END - timedelta(hours=hours_ago)).timestamp() * 1000)


def _ep(i, hours_ago, status, net, *, strategy=None, shares=None, realized=None):
    return {
        "episode": i,
        "status": status,
        "strategy_id": strategy,
        "strategy_shares": shares or ({strategy: 1.0} if strategy else {}),
        "open_time_ms": _ms(hours_ago + 1),
        "close_time_ms": None if status == "open_at_window_end" else _ms(hours_ago),
        "net_pnl": net,
        "realized_pnl": net + 0.1 if net is not None else 5.0,
        "commission": 0.1,
        "fill_ids": [i],
        "ledger_rows": [],
    }


def _snapshot():
    ground_truth = {
        "episodes": [
            _ep(
                1, 100, "attributed", 4.0, strategy="a"
            ),  # old: only in the 30 day read
            _ep(2, 30, "attributed", -1.0, strategy="a"),
            _ep(3, 10, "attributed", 2.0, strategy="b"),
            _ep(4, 5, "multi_strategy", 10.0, shares={"a": 0.25, "b": 0.75}),
            _ep(
                5, 4, "unmapped", -3.0, shares={"a": 0.5}
            ),  # half of it has no strategy
            _ep(6, 3, "unmapped", -2.0),  # all of it has no strategy
            _ep(7, 2, "attributed", None, strategy="b"),  # non USDT fee: net unknown
            _ep(8, 1, "open_at_window_end", None, shares={"b": 1.0}),
            _ep(9, 0.5, "started_before_window", 9.0),
        ]
    }
    return {
        "computed_at": END.isoformat(),
        "window": {"start": START.isoformat(), "end": END.isoformat()},
        "strategies": build_strategy_stats(ground_truth, window_days=30),
        "episodes_compact": compact_episodes(ground_truth),
        "reconciliation": {"gap": 0.0},
    }


def _rows(report):
    return {r["strategy_id"]: r for r in report["strategies"]}


def test_compact_episodes_keeps_only_closed_episodes():
    kept = compact_episodes(
        {
            "episodes": [
                _ep(1, 5, "attributed", 1.0, strategy="a"),
                _ep(2, 5, "open_at_window_end", None, shares={"a": 1.0}),
                _ep(3, 5, "started_before_window", 1.0),
            ]
        }
    )
    assert len(kept) == 1
    assert kept[0]["shares"] == {"a": 1.0}


def test_two_windows_give_different_rows_and_say_which_window():
    snapshot = _snapshot()
    month = strategy_pnl_report(snapshot, requested_from=START, requested_to=END)
    day = strategy_pnl_report(
        snapshot, requested_from=END - timedelta(hours=24), requested_to=END
    )

    assert _rows(month)["a"]["trade_count"] == 4  # eps 1, 2, 4, 5
    assert _rows(day)["a"]["trade_count"] == 2  # eps 4, 5 (ep 2 is 30 h old)
    assert _rows(day)["a"]["trade_count"] != _rows(month)["a"]["trade_count"]
    assert month["window_served"]["from"] == START.isoformat()
    assert day["window_served"]["from"] == (END - timedelta(hours=24)).isoformat()
    assert day["window_mode"] == "requested"
    assert (
        day["window"] == snapshot["window"]
    )  # the snapshot's own window stays as it was


def test_unattributed_row_closes_the_ledger_for_each_window():
    snapshot = _snapshot()
    for hours in (24, 24 * 30):
        report = strategy_pnl_report(
            snapshot,
            requested_from=END - timedelta(hours=hours),
            requested_to=END,
        )
        ledger = report["ledger"]
        strategy_net = sum(r["net_pnl_usd"] for r in report["strategies"])
        assert ledger["within_tolerance"] is True
        assert strategy_net + report["unattributed"]["net_pnl_usd"] == pytest.approx(
            ledger["net_pnl_usd"], abs=ledger["tolerance_usd"]
        )

    day = strategy_pnl_report(
        snapshot, requested_from=END - timedelta(hours=24), requested_to=END
    )
    unattributed = day["unattributed"]
    assert unattributed["by_reason"]["unmapped"] == {"count": 1, "net_pnl_usd": -2.0}
    assert unattributed["by_reason"]["unmapped_share"] == {
        "count": 1,
        "net_pnl_usd": -1.5,
    }
    assert unattributed["net_pnl_usd"] == pytest.approx(-3.5)
    assert unattributed["count"] == 2
    # ledger: eps 3 (2) + 4 (10) + 5 (-3) + 6 (-2); ep 7 has no net
    assert day["ledger"]["net_pnl_usd"] == pytest.approx(7.0)
    assert day["ledger"]["net_unknown_episodes"] == 1
    assert _rows(day)["b"]["net_unknown"] == 1


def test_window_rows_use_quantity_share_and_shared_outcome():
    day = strategy_pnl_report(
        _snapshot(),
        requested_from=END - timedelta(hours=24),
        requested_to=END,
    )
    a = _rows(day)["a"]
    assert a["net_pnl_usd"] == pytest.approx(0.25 * 10.0 + 0.5 * -3.0)
    assert a["win_rate"] == pytest.approx(1 / 2)
    assert a["unrealized_pnl_usd"] is None
    assert a["unrealized_pnl_usd_status"] == "no_mark_price_in_ground_truth"
    assert a["funding_usd"] is None
    assert a["funding_usd_status"] == "no_per_strategy_funding_in_ground_truth"


def test_to_is_exclusive_and_clamped_to_the_snapshot():
    snapshot = _snapshot()
    report = strategy_pnl_report(
        snapshot,
        requested_from=END - timedelta(hours=30),
        requested_to=END + timedelta(hours=5),
    )
    assert report["window_served"]["to"] == END.isoformat()
    cut = strategy_pnl_report(
        snapshot,
        requested_from=END - timedelta(hours=24),
        requested_to=datetime.fromtimestamp(_ms(10) / 1000, tz=UTC),
    )
    assert "b" not in _rows(cut)  # ep 3 closes exactly at `to`: excluded


def test_window_the_snapshot_cannot_serve_is_refused():
    snapshot = _snapshot()
    with pytest.raises(WindowNotServed):
        serve_window(snapshot, START - timedelta(days=2), END)
    with pytest.raises(WindowNotServed):
        serve_window(snapshot, END + timedelta(hours=1), END + timedelta(hours=2))
    with pytest.raises(WindowNotServed):
        serve_window({"window": None}, START, END)
    # a start a few minutes before the snapshot window (it slides on every refresh) is served
    assert serve_window(snapshot, START - timedelta(minutes=20), END)[0] == START


def test_snapshot_without_episodes_keeps_the_old_body():
    snapshot = _snapshot()
    snapshot.pop("episodes_compact")
    report = strategy_pnl_report(snapshot, requested_from=START, requested_to=END)
    assert report["window_mode"] == "snapshot"
    assert "unattributed" not in report
    assert "window_served" not in report


@pytest.mark.asyncio
async def test_route_answers_422_for_a_window_outside_the_snapshot(monkeypatch):
    import data_manager.api.routes.strategy_performance as route
    from data_manager.services import strategy_stats_source

    async def ground_truth(_db):
        return strategy_stats_source.GROUND_TRUTH

    class Store:
        def __init__(self, _adapter):
            pass

        async def latest(self):
            return {**_snapshot(), "computed_at": datetime.now(UTC)}

    monkeypatch.setattr(strategy_stats_source, "get_source", ground_truth)
    monkeypatch.setattr(route, "StrategyStatsSnapshotStore", Store)
    monkeypatch.setattr(route, "is_stale", lambda _s: False)
    monkeypatch.setattr(
        route.api_module, "db_manager", type("D", (), {"mongodb_adapter": object()})()
    )
    monkeypatch.setattr(route, "_last_snapshot", None)

    with pytest.raises(HTTPException) as err:
        await route.get_strategy_performance(from_=START - timedelta(days=5), to=END)
    assert err.value.status_code == 422


def test_window_start_is_inclusive_and_an_empty_window_is_refused():
    snapshot = _snapshot()
    at = datetime.fromtimestamp(_ms(10) / 1000, tz=UTC)  # ep 3 closes exactly here
    report = strategy_pnl_report(snapshot, requested_from=at, requested_to=END)
    # ep 3 closes at the window start but opened an hour before it (#820), so only ep 4 is a round of the window;
    # its P&L still counts (the inclusive start is what this test pins)
    assert _rows(report)["b"]["trade_count"] == 1
    assert _rows(report)["b"]["net_pnl_usd"] == pytest.approx(2.0 + 7.5)
    with pytest.raises(WindowNotServed):
        serve_window(snapshot, END, END)


def test_payoff_and_win_rate_follow_the_sign_of_the_net():
    day = strategy_pnl_report(
        _snapshot(), requested_from=END - timedelta(hours=24), requested_to=END
    )
    # a: win 2.5 (ep 4, share 0.25 of 10), loss 1.5 (ep 5, share 0.5 of -3)
    assert _rows(day)["a"]["payoff"] == pytest.approx(2.5 / 1.5)
    assert _rows(day)["b"]["win_rate"] == 1.0


def test_shares_above_one_break_the_ledger_check():
    snapshot = _snapshot()
    snapshot["episodes_compact"] = [
        {
            "close_time_ms": _ms(1),
            "status": "multi_strategy",
            "shares": {"a": 0.7, "b": 0.7},
            "net_pnl": 10.0,
            "realized_pnl": 10.1,
            "commission": 0.1,
        }
    ]
    report = strategy_pnl_report(
        snapshot, requested_from=END - timedelta(hours=24), requested_to=END
    )
    assert report["ledger"]["within_tolerance"] is False
    assert report["ledger"]["difference_usd"] == pytest.approx(-4.0)


# --- the exchange income ledger check (petrosa-data-manager#967, scope item 3) ---------------------------------
DAY_FROM = datetime(2026, 12, 3, tzinfo=UTC)
DAY_TO = datetime(
    2026, 12, 5, tzinfo=UTC
)  # episode 2 (net -1.0, realized -0.9, fee 0.1) closes inside


def _income(day, realized, commission, final=True):
    return {
        "realized_pnl": realized,
        "commission": commission,
        "funding_fee": 0.25,
        "is_final": final,
    }


def _with_income(days):
    snap = _snapshot()
    snap["income_daily"] = days
    return snap


def _check(snap, start=DAY_FROM, end=DAY_TO):
    return strategy_pnl_report(snap, requested_from=start, requested_to=end)[
        "income_ledger"
    ]


def test_income_ledger_ties_to_the_episode_net_for_whole_days():
    check = _check(
        _with_income(
            {
                "2026-12-03": _income("d", -0.4, -0.04),
                "2026-12-04": _income("d", -0.5, -0.06),
            }
        )
    )
    assert check["status"] == "compared"
    assert check["net_pnl_usd"] == pytest.approx(-1.0)  # realized + the negative fee
    assert check["episode_net_pnl_usd"] == pytest.approx(-1.0)
    assert check["difference_usd"] == pytest.approx(0.0)
    assert check["within_tolerance"] is True
    assert check["funding_usd"] == pytest.approx(0.5)
    assert check["tolerance_usd"] == 2.0 and check["days"] == 2


def test_income_ledger_flags_a_difference_over_the_tolerance():
    check = _check(
        _with_income(
            {
                "2026-12-03": _income("d", 4.0, -0.04),
                "2026-12-04": _income("d", 0.0, -0.06),
            }
        )
    )
    assert check["difference_usd"] == pytest.approx(-4.9)
    assert check["within_tolerance"] is False


def test_income_ledger_names_a_missing_day():
    check = _check(_with_income({"2026-12-03": _income("d", 0, 0)}))
    assert check["status"] == "incomplete"
    assert check["missing_days"] == ["2026-12-04"]


def test_income_ledger_needs_whole_utc_days():
    snap = _with_income({"2026-12-03": _income("d", 0, 0)})
    check = _check(snap, DAY_FROM + timedelta(hours=1), DAY_TO)
    assert check["status"] == "window_not_day_aligned"


def test_income_ledger_unavailable_without_daily_rows():
    assert _check(_snapshot())["status"] == "unavailable"
    assert _check(_with_income(None))["status"] == "unavailable"


def test_income_by_day_maps_the_latest_revision_rows():
    from datetime import date
    from decimal import Decimal
    from unittest.mock import MagicMock

    from data_manager.db.repositories.ledger_repository import LedgerRepository

    repo = LedgerRepository(MagicMock(), None)
    row = {
        "day": date(2026, 12, 4),
        "is_final": 1,
        "realized_pnl": Decimal("1.5"),
        "commission": Decimal("-0.25"),
        "funding_fee": Decimal("0.1"),
    }
    repo._run = lambda sql, params=None: MagicMock(
        mappings=lambda: MagicMock(all=lambda: [row])
    )
    out = repo.income_by_day(date(2026, 12, 1), date(2026, 12, 5))
    assert out == {
        "2026-12-04": {
            "realized_pnl": 1.5,
            "commission": -0.25,
            "funding_fee": 0.1,
            "is_final": True,
        }
    }


def test_income_ledger_converts_the_window_to_utc_before_the_day_check():
    from datetime import timezone

    snap = _with_income(
        {
            "2026-12-02": _income("d", 0, 0),
            "2026-12-03": _income("d", 0, 0),
            "2026-12-04": _income("d", 0, 0),
        }
    )
    plus2 = timezone(timedelta(hours=2))
    # 2026-12-03T00:00+02:00 is 2026-12-02T22:00Z: not a UTC day boundary
    check = _check(
        snap,
        datetime(2026, 12, 3, tzinfo=plus2),
        datetime(2026, 12, 5, tzinfo=plus2),
    )
    assert check["status"] == "window_not_day_aligned"
    # a +02:00 window that IS whole UTC days (02:00+02:00 = 00:00Z) is compared on the UTC days
    ok = _check(
        snap,
        datetime(2026, 12, 3, 2, tzinfo=plus2),
        datetime(2026, 12, 5, 2, tzinfo=plus2),
    )
    assert ok["status"] == "compared" and ok["days"] == 2


def test_income_ledger_treats_a_naive_window_as_utc():
    snap = _with_income(
        {"2026-12-03": _income("d", 0, 0), "2026-12-04": _income("d", 0, 0)}
    )
    check = _check(snap, datetime(2026, 12, 3), datetime(2026, 12, 5))
    assert check["status"] == "compared" and check["days"] == 2
    off = _check(snap, datetime(2026, 12, 3, 1), datetime(2026, 12, 5))
    assert off["status"] == "window_not_day_aligned"
