"""Per-strategy funding and unrealized P&L on the strategy P&L route (petrosa-data-manager#994).

The sums are the point: strategies + unattributed + unallocated must equal the account's funding, and
strategies + unattributed must equal the exchange's unrealized P&L. Each test pins exact numbers.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from data_manager.maintenance import strategy_stats_refresh
from data_manager.services.strategy_pnl_values import (
    allocate_strategy_funding,
    allocate_strategy_unrealized,
    days_of_window,
    funding_for_days,
    unrealized_check,
)
from data_manager.services.strategy_stats_exchange import (
    FUNDING_UNAVAILABLE,
    UNREALIZED_UNAVAILABLE,
    build_strategy_stats,
    strategy_pnl_report,
)

D4, D5 = date(2026, 12, 4), date(2026, 12, 5)


def _ms(day, hour):
    return int(
        datetime(day.year, day.month, day.day, hour, tzinfo=UTC).timestamp() * 1000
    )


def _episode(i, symbol, side, status, shares, open_h, close_h, notional, day=D4):
    return {
        "episode": i,
        "symbol": symbol,
        "position_side": side,
        "status": status,
        "strategy_id": next(iter(shares)) if status == "attributed" else None,
        "strategy_shares": shares,
        "open_time_ms": _ms(day, open_h),
        "close_time_ms": None if close_h is None else _ms(day, close_h),
        "opening_qty": 2.0,
        "entry_notional": notional,
        "net_pnl": 1.0,
        "realized_pnl": 1.1,
        "commission": 0.1,
        "fill_ids": [i],
        "ledger_rows": [],
    }


EPISODES = [
    # open at the 08:00 and 16:00 marks: weight 1000 x 2
    _episode(0, "BTCUSDT", "LONG", "attributed", {"a": 1.0}, 1, 17, 1000.0),
    # open at the 08:00 mark only: weight 3000 x 1, shared a 25 % / b 75 %
    _episode(
        1, "BTCUSDT", "LONG", "multi_strategy", {"a": 0.25, "b": 0.75}, 7, 9, 3000.0
    ),
    # open at the 16:00 mark only, half of its quantity has no strategy
    _episode(2, "ETHUSDT", "SHORT", "unmapped", {"a": 0.5}, 15, 17, 500.0),
]
FUNDING = {
    ("BTCUSDT", D4): Decimal("-0.7"),
    ("ETHUSDT", D4): Decimal("0.2"),
    ("ETHUSDT", D5): Decimal("0.05"),  # no round open: unallocated
}


def test_funding_is_split_by_notional_and_share_and_the_parts_add_up():
    allocation = allocate_strategy_funding(EPISODES, FUNDING)
    # BTC 12-04: ep0 gets 2000/5000 = -0.28, ep1 gets 3000/5000 = -0.42 (a 25 %, b 75 %)
    assert allocation["strategies"]["a"]["2026-12-04"] == pytest.approx(
        -0.28 - 0.42 * 0.25 + 0.1
    )
    assert allocation["strategies"]["b"]["2026-12-04"] == pytest.approx(-0.42 * 0.75)
    # ETH 12-04: +0.2 on the unmapped round, a holds half, the other half has no strategy
    assert allocation["unattributed"]["2026-12-04"] == pytest.approx(0.1)
    assert allocation["unallocated"] == {"2026-12-05": pytest.approx(0.05)}
    assert allocation["account"] == {
        "2026-12-04": pytest.approx(-0.5),
        "2026-12-05": pytest.approx(0.05),
    }
    view = funding_for_days(allocation, ["2026-12-04", "2026-12-05"])
    check = view["check"]
    assert check["account_funding_usd"] == pytest.approx(-0.45)
    assert check["strategies_usd"] == pytest.approx(-0.285 - 0.315)
    assert check["unattributed_usd"] == pytest.approx(0.1)
    assert check["unallocated_usd"] == pytest.approx(0.05)
    assert check["within_tolerance"] is True
    assert view["by_strategy"]["a"] == pytest.approx(-0.285)
    assert view["by_strategy"]["b"] == pytest.approx(-0.315)


def test_funding_sum_check_fails_when_a_part_is_missing():
    allocation = allocate_strategy_funding(EPISODES, FUNDING)
    allocation["unallocated"] = {}  # drop the part that no round held
    check = funding_for_days(allocation, ["2026-12-04", "2026-12-05"])["check"]
    assert check["difference_usd"] == pytest.approx(0.05)
    assert check["within_tolerance"] is False


def test_an_episode_without_notional_is_skipped_and_its_funding_stays_visible():
    episodes = [{**EPISODES[0], "entry_notional": None}]
    allocation = allocate_strategy_funding(episodes, {("BTCUSDT", D4): Decimal("-1")})
    assert allocation["episodes_skipped"] == 1
    assert allocation["strategies"] == {}
    assert allocation["unallocated"] == {"2026-12-04": -1.0}


POSITIONS = {
    "as_of_ms": 1_000,
    "rows": [
        {"symbol": "BTCUSDT", "position_side": "LONG", "unrealized_pnl": 10.0},
        {"symbol": "ETHUSDT", "position_side": "SHORT", "unrealized_pnl": -4.0},
        {"symbol": "SOLUSDT", "position_side": "BOTH", "unrealized_pnl": 1.5},
    ],
}
OPEN_EPISODES = [
    _episode(
        0, "BTCUSDT", "LONG", "open_at_window_end", {"a": 0.5, "b": 0.5}, 1, None, 1.0
    ),
    _episode(1, "ETHUSDT", "SHORT", "open_at_window_end", {"a": 1.0}, 1, None, 1.0),
    _episode(2, "XRPUSDT", "LONG", "open_at_window_end", {"b": 1.0}, 1, None, 1.0),
]


def test_unrealized_is_split_over_open_episodes_and_the_parts_add_up():
    allocation = allocate_strategy_unrealized(OPEN_EPISODES, POSITIONS)
    assert allocation["strategies"] == {
        "a": pytest.approx(5.0 - 4.0),
        "b": pytest.approx(5.0),
    }
    # SOL has an exchange position but no open episode
    assert allocation["unattributed"] == {"no_open_episode": pytest.approx(1.5)}
    check = unrealized_check(allocation)
    assert check["account_unrealized_usd"] == pytest.approx(7.5)
    assert check["strategies_usd"] == pytest.approx(6.0)
    assert check["unattributed_usd"] == pytest.approx(1.5)
    assert check["within_tolerance"] is True
    assert check["as_of_ms"] == 1_000


def test_unrealized_remainder_of_an_unmapped_share_is_unattributed():
    episodes = [
        _episode(0, "BTCUSDT", "LONG", "open_at_window_end", {"a": 0.4}, 1, None, 1.0)
    ]
    allocation = allocate_strategy_unrealized(
        episodes, {"rows": [POSITIONS["rows"][0]]}
    )
    assert allocation["strategies"] == {"a": pytest.approx(4.0)}
    assert allocation["unattributed"] == {"unmapped_share": pytest.approx(6.0)}
    assert unrealized_check(allocation)["within_tolerance"] is True


def _snapshot(*, with_values=True, start=datetime(2026, 11, 5, tzinfo=UTC)):
    end = datetime(2026, 12, 6, tzinfo=UTC)
    funding = allocate_strategy_funding(EPISODES, FUNDING)
    funding["days_present"] = ["2026-12-04", "2026-12-05"]
    unrealized = allocate_strategy_unrealized(OPEN_EPISODES, POSITIONS)
    ground_truth = {"episodes": EPISODES + OPEN_EPISODES}
    snap = {
        "computed_at": end.isoformat(),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "strategies": build_strategy_stats(
            ground_truth,
            window_days=30,
            funding=funding if with_values else None,
            unrealized=unrealized if with_values else None,
        ),
        "episodes_compact": [],
        "reconciliation": {"gap": 0.0},
    }
    if with_values:
        snap["funding_allocation"] = funding
        snap["unrealized_allocation"] = unrealized
    return snap


def _rows(report):
    return {r["strategy_id"]: r for r in report["strategies"]}


def test_route_report_fills_values_for_a_whole_day_window_and_ties_out():
    report = strategy_pnl_report(
        _snapshot(),
        requested_from=datetime(2026, 12, 4, tzinfo=UTC),
        requested_to=datetime(2026, 12, 6, tzinfo=UTC),
    )
    rows = _rows(report)
    assert rows["a"]["funding_usd"] == pytest.approx(-0.285)
    assert rows["b"]["funding_usd"] == pytest.approx(-0.315)
    assert rows["a"]["funding_usd_status"] == "available"
    assert rows["a"]["unrealized_pnl_usd"] == pytest.approx(1.0)
    assert rows["b"]["unrealized_pnl_usd"] == pytest.approx(5.0)
    assert rows["a"]["unrealized_pnl_usd_status"] == "available"
    # the sum check is part of the payload
    funding = report["funding_check"]
    total = (
        sum(r["funding_usd"] for r in report["strategies"])
        + funding["unattributed_usd"]
        + funding["unallocated_usd"]
    )
    assert total == pytest.approx(funding["account_funding_usd"])
    assert funding["within_tolerance"] is True
    assert report["unrealized_check"]["within_tolerance"] is True


def test_funding_for_one_day_only_counts_that_day():
    report = strategy_pnl_report(
        _snapshot(),
        requested_from=datetime(2026, 12, 5, tzinfo=UTC),
        requested_to=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert report["funding_check"]["account_funding_usd"] == pytest.approx(0.05)
    assert _rows(report)["a"]["funding_usd"] == 0.0


def test_window_not_on_utc_days_leaves_funding_null_and_says_why():
    report = strategy_pnl_report(
        _snapshot(),
        requested_from=datetime(2026, 12, 4, 6, tzinfo=UTC),
        requested_to=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert report["funding_check"] == {"status": "window_not_day_aligned"}
    for row in report["strategies"]:
        assert row["funding_usd"] is None
        assert row["funding_usd_status"] == "window_not_day_aligned"
    # unrealized does not depend on the window
    assert _rows(report)["b"]["unrealized_pnl_usd"] == pytest.approx(5.0)


def test_a_day_without_stored_funding_is_incomplete_not_zero():
    report = strategy_pnl_report(
        _snapshot(),
        requested_from=datetime(2026, 12, 3, tzinfo=UTC),
        requested_to=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert report["funding_check"]["status"] == "incomplete"
    assert report["funding_check"]["missing_days"] == ["2026-12-03"]
    assert all(r["funding_usd"] is None for r in report["strategies"])


def test_snapshot_without_stored_values_keeps_the_reasons():
    report = strategy_pnl_report(
        _snapshot(with_values=False),
        requested_from=datetime(2026, 12, 4, tzinfo=UTC),
        requested_to=datetime(2026, 12, 6, tzinfo=UTC),
    )
    assert "funding_check" not in report
    for row in report["strategies"]:
        assert row["funding_usd"] is None
        assert row["funding_usd_status"] == FUNDING_UNAVAILABLE
        assert row["unrealized_pnl_usd"] is None
        assert row["unrealized_pnl_usd_status"] == UNREALIZED_UNAVAILABLE


def test_snapshot_mode_report_uses_the_stored_days():
    snapshot = _snapshot()
    del snapshot["episodes_compact"]  # an older snapshot: no windowed read
    report = strategy_pnl_report(snapshot)
    assert report["window_mode"] == "snapshot"
    assert _rows(report)["a"]["funding_usd"] == pytest.approx(-0.285)
    assert report["funding_check"]["within_tolerance"] is True


def test_build_strategy_stats_exposes_the_values_to_the_contract_cio_reads():
    stats = _snapshot()["strategies"]
    assert stats["a"]["performance"]["funding_pnl"] == pytest.approx(-0.285)
    assert stats["b"]["performance"]["unrealized_pnl"] == pytest.approx(5.0)
    without = build_strategy_stats({"episodes": EPISODES}, window_days=30)
    assert without["a"]["performance"]["funding_pnl"] is None
    assert without["a"]["performance"]["unrealized_pnl"] is None


def test_days_of_window():
    assert days_of_window(
        datetime(2026, 12, 4, tzinfo=UTC), datetime(2026, 12, 6, tzinfo=UTC)
    ) == ["2026-12-04", "2026-12-05"]


class _FakeLedger:
    positions: object = POSITIONS
    funding_error: Exception | None = None

    def __init__(self, mysql, _other):
        pass

    def funding_by_symbol_day(self, first, last):
        if self.funding_error:
            raise self.funding_error
        return FUNDING, {D4, D5}

    def latest_positions(self):
        return self.positions


def _read(monkeypatch, **attrs):
    import data_manager.db.repositories.ledger_repository as repo

    fake = type("Fake", (_FakeLedger,), attrs)
    monkeypatch.setattr(repo, "LedgerRepository", fake)
    window = {
        "start": datetime(2026, 12, 4, tzinfo=UTC).isoformat(),
        "end": datetime(2026, 12, 6, tzinfo=UTC).isoformat(),
    }
    db = SimpleNamespace(mysql_adapter=object())
    return asyncio.run(
        strategy_stats_refresh._read_values(db, window, EPISODES + OPEN_EPISODES)
    )


def test_refresh_reads_the_stored_ledger_and_returns_both_allocations(monkeypatch):
    funding, unrealized = _read(monkeypatch)
    assert funding["days_present"] == ["2026-12-04", "2026-12-05"]
    # the open episodes also hold BTC at the marks, so they take a slice: b gets a little more than -0.315
    assert funding["strategies"]["b"]["2026-12-04"] == pytest.approx(-0.315, abs=0.001)
    assert funding["strategies"]["b"]["2026-12-04"] != pytest.approx(-0.315, abs=1e-6)
    check = funding_for_days(funding, ["2026-12-04", "2026-12-05"])["check"]
    assert check["account_funding_usd"] == pytest.approx(-0.45)
    assert check["within_tolerance"] is True
    assert unrealized["strategies"]["b"] == pytest.approx(5.0)


def test_refresh_keeps_unrealized_when_the_funding_read_fails(monkeypatch):
    funding, unrealized = _read(monkeypatch, funding_error=RuntimeError("down"))
    assert funding is None
    assert unrealized["as_of_ms"] == 1_000


def test_refresh_without_stored_positions_gives_no_unrealized(monkeypatch):
    funding, unrealized = _read(monkeypatch, positions={"as_of_ms": None, "rows": []})
    assert funding is not None
    assert unrealized is None


def test_refresh_without_a_mysql_adapter_returns_nothing():
    db = SimpleNamespace(mysql_adapter=None)
    assert asyncio.run(strategy_stats_refresh._read_values(db, {}, [])) == (None, None)


def test_unrealized_of_one_position_is_split_by_opening_quantity_over_open_episodes():
    one = {
        **_episode(
            0, "BTCUSDT", "LONG", "open_at_window_end", {"a": 1.0}, 1, None, 1.0
        ),
        "opening_qty": 1.0,
    }
    three = {
        **_episode(
            1, "BTCUSDT", "LONG", "open_at_window_end", {"b": 1.0}, 1, None, 1.0
        ),
        "opening_qty": 3.0,
    }
    allocation = allocate_strategy_unrealized(
        [one, three], {"rows": [POSITIONS["rows"][0]]}
    )
    assert allocation["strategies"] == {
        "a": pytest.approx(2.5),
        "b": pytest.approx(7.5),
    }
    assert unrealized_check(allocation)["within_tolerance"] is True


def test_episode_record_carries_the_entry_notional_that_weights_funding():
    from tests.test_exchange_episodes_844 import _fill, _report

    fills = [
        _fill(1, 10, "BUY", "0.4", "100", 0),
        _fill(2, 11, "BUY", "0.6", "101", 1),
        _fill(3, 20, "SELL", "1.0", "103", 5, pnl="2.4", fee="0.02"),
    ]
    (episode,) = _report(fills, {"10": "a", "11": "a"})["episodes"]
    assert episode["entry_notional"] == pytest.approx(0.4 * 100 + 0.6 * 101)


def test_latest_positions_reads_the_newest_snapshot_rows():
    from tests.test_ledger_routes import FakeLedgerRepository, Result

    rows = [
        {
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "quantity": Decimal("1"),
            "entry_price": Decimal("2"),
            "mark_price": Decimal("3"),
            "unrealized_pnl": Decimal("1"),
        }
    ]
    repo = FakeLedgerRepository([Result({"as_of_ms": 5000}), Result(rows)])
    assert repo.latest_positions() == {
        "as_of_ms": 5000,
        "rows": [
            {
                "symbol": "BTCUSDT",
                "position_side": "LONG",
                "quantity": 1.0,
                "entry_price": 2.0,
                "mark_price": 3.0,
                "unrealized_pnl": 1.0,
            }
        ],
    }
    empty = FakeLedgerRepository([Result(None)])
    assert empty.latest_positions() == {"as_of_ms": None, "rows": []}
