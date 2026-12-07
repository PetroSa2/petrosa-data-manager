"""Per-strategy funding and unrealized P&L from stored data (petrosa-data-manager#994, step 2)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from data_manager.services.strategy_stats_exchange import (
    AVAILABLE,
    FUNDING_NO_WHOLE_DAY,
    POSITIONS_UNAVAILABLE,
    UNATTRIBUTED,
    allocate_strategy_funding,
    allocate_unrealized,
    build_strategy_stats,
    strategy_pnl_report,
)

D1 = date(2026, 12, 1)
D2 = date(2026, 12, 2)


def _ms(day: date, hour: int) -> int:
    return int(
        datetime(day.year, day.month, day.day, hour, tzinfo=UTC).timestamp() * 1000
    )


def _ep(n, symbol, side, opened, closed, notional, shares, status="multi_strategy"):
    return {
        "episode": n,
        "symbol": symbol,
        "position_side": side,
        "status": status,
        "strategy_id": None,
        "strategy_shares": shares,
        "open_time_ms": opened,
        "close_time_ms": closed,
        "entry_notional": notional,
        "realized_pnl": 1.0,
        "commission": 0.1,
        "net_pnl": 0.9,
        "fill_ids": [1, 2],
    }


GROUND_TRUTH = {
    "episodes": [
        # BTC: 75 % A, 25 % B, open over the 08:00 and 16:00 marks of D1
        _ep(
            0,
            "BTCUSDT",
            "BOTH",
            _ms(D1, 6),
            _ms(D1, 20),
            1000.0,
            {"A": 0.75, "B": 0.25},
        ),
        # ETH: only 80 % of its opening quantity is mapped to a strategy, still open
        _ep(1, "ETHUSDT", "BOTH", _ms(D1, 6), None, 500.0, {"A": 0.8}),
    ]
}
FUNDING = {
    ("BTCUSDT", D1): Decimal("-2.00"),
    ("ETHUSDT", D1): Decimal("-1.00"),
    ("SOLUSDT", D1): Decimal("-0.50"),  # no episode held SOL: unattributed
}


def test_funding_per_strategy_adds_up_to_the_account_funding():
    daily = allocate_strategy_funding(GROUND_TRUTH, FUNDING)["2026-12-01"]
    assert daily["A"] == -1.5 + -0.8
    assert daily["B"] == -0.5
    # 20 % of ETH (unmapped share) plus all of SOL
    assert abs(daily[UNATTRIBUTED] - (-0.2 - 0.5)) < 1e-9
    assert abs(sum(daily.values()) - (-3.5)) < 1e-9


def test_a_day_without_funding_stays_out():
    assert (
        allocate_strategy_funding(GROUND_TRUTH, {("BTCUSDT", D2): Decimal("0")}) == {}
    )


def test_unrealized_is_split_by_share_and_the_rest_is_unattributed():
    rows = [
        {"symbol": "ETHUSDT", "position_side": "BOTH", "unrealized_pnl": "10"},
        {"symbol": "XRPUSDT", "position_side": "BOTH", "unrealized_pnl": "-4"},
    ]
    now = _ms(D1, 12)
    result = allocate_unrealized(
        GROUND_TRUTH, {"as_of_ms": now - 1000, "rows": rows}, now_ms=now
    )
    assert result["by_strategy"] == {"A": 8.0}
    assert abs(result["unattributed_usd"] - (2.0 - 4.0)) < 1e-9
    assert result["exchange_total_usd"] == 6.0


def test_unrealized_is_unknown_without_a_fresh_snapshot():
    now = _ms(D1, 12)
    assert allocate_unrealized(GROUND_TRUTH, None, now_ms=now) is None
    old = {"as_of_ms": now - 3_600_000, "rows": []}
    assert allocate_unrealized(GROUND_TRUTH, old, now_ms=now) is None


def _snapshot():
    daily = allocate_strategy_funding(GROUND_TRUTH, FUNDING)
    now = _ms(D2, 12)
    unrealized = allocate_unrealized(
        GROUND_TRUTH,
        {
            "as_of_ms": now,
            "rows": [
                {"symbol": "ETHUSDT", "position_side": "BOTH", "unrealized_pnl": "10"}
            ],
        },
        now_ms=now,
    )
    return {
        "episodes_compact": [
            {
                "close_time_ms": _ms(D1, 20),
                "status": "multi_strategy",
                "shares": {"A": 0.75, "B": 0.25},
                "net_pnl": 0.9,
                "realized_pnl": 1.0,
                "commission": 0.1,
            }
        ],
        "window": {"start": _ms_iso(D1, 0), "end": _ms_iso(D2, 23)},
        "strategies": build_strategy_stats(
            GROUND_TRUTH, window_days=30, funding_daily=daily, unrealized=unrealized
        ),
        "funding_daily": daily,
        "funding_days": ["2026-12-01"],
        "income_daily": {
            "2026-12-01": {
                "realized_pnl": 0,
                "commission": 0,
                "funding_fee": -3.5,
                "is_final": True,
            }
        },
        "unrealized": unrealized,
    }


def _ms_iso(day, hour):
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC).isoformat()


def test_window_rows_carry_funding_and_unrealized_and_the_sum_check_ties():
    report = strategy_pnl_report(
        _snapshot(),
        requested_from=datetime(2026, 12, 1, tzinfo=UTC),
        requested_to=datetime(2026, 12, 2, tzinfo=UTC),
    )
    rows = {r["strategy_id"]: r for r in report["strategies"]}
    assert rows["A"]["funding_usd"] == -2.3
    assert rows["A"]["funding_usd_status"] == AVAILABLE
    assert rows["B"]["funding_usd"] == -0.5
    assert rows["A"]["unrealized_pnl_usd"] == 8.0
    assert rows["B"]["unrealized_pnl_usd"] == 0.0
    funding = report["funding"]
    assert funding["within_tolerance"] is True
    assert abs(funding["ledger_funding_usd"] - (-3.5)) < 1e-9
    assert abs(report["unrealized"]["difference_usd"]) < 1e-9
    # funding and unrealized stay out of the net that the income ledger check compares
    assert rows["A"]["net_pnl_usd"] == 0.9 * 0.75


def test_a_window_without_a_whole_day_says_why():
    report = strategy_pnl_report(
        _snapshot(),
        requested_from=datetime(2026, 12, 1, 6, tzinfo=UTC),
        requested_to=datetime(2026, 12, 1, 22, tzinfo=UTC),
    )
    row = next(r for r in report["strategies"] if r["strategy_id"] == "A")
    assert row["funding_usd"] is None
    assert row["funding_usd_status"] == FUNDING_NO_WHOLE_DAY


def test_snapshot_rows_and_missing_positions_keep_reasons():
    snapshot = _snapshot()
    rows = {r["strategy_id"]: r for r in strategy_pnl_report(snapshot)["strategies"]}
    assert rows["A"]["funding_usd"] == -2.3
    assert rows["A"]["unrealized_pnl_usd"] == 8.0
    snapshot["unrealized"] = None
    snapshot["strategies"] = build_strategy_stats(
        GROUND_TRUTH, window_days=30, funding_daily=snapshot["funding_daily"]
    )
    row = next(
        r
        for r in strategy_pnl_report(snapshot)["strategies"]
        if r["strategy_id"] == "A"
    )
    assert row["unrealized_pnl_usd"] is None
    assert row["unrealized_pnl_usd_status"] == POSITIONS_UNAVAILABLE


def test_latest_positions_unrealized_reads_the_newest_snapshot():
    from unittest.mock import MagicMock

    from data_manager.db.repositories.ledger_repository import LedgerRepository

    repo = LedgerRepository(MagicMock(), None)
    answers = iter(
        [
            [{"as_of_ms": 5}],
            [{"symbol": "BTCUSDT", "position_side": "BOTH", "unrealized_pnl": 1}],
        ]
    )

    class _Result:
        def __init__(self, rows):
            self.rows = rows

        def mappings(self):
            return self

        def first(self):
            return self.rows[0] if self.rows else None

        def all(self):
            return self.rows

    repo._run = lambda *_a, **_k: _Result(next(answers))  # type: ignore[method-assign]
    result = repo.latest_positions_unrealized()
    assert result["as_of_ms"] == 5
    assert result["rows"][0]["symbol"] == "BTCUSDT"
