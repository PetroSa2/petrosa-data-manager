"""Every fill ends in a closed round, the open round or an explicit unattributed bucket (dm#537)."""

import asyncio
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from mongomock_motor import AsyncMongoMockClient
from pymongo.errors import NetworkTimeout, OperationFailure

from data_manager.maintenance import round_report
from data_manager.services.round_book import (
    RoundBook,
    _number,
    build_report,
    build_synthetic_exits,
    replay_book,
)

T0 = datetime(2026, 10, 1, tzinfo=UTC)
NOW = datetime(2026, 10, 7, tzinfo=UTC)


def _fill(strategy, side, qty, price, minutes, symbol="ETHUSDT", **extra):
    return {
        "event_type": "filled",
        "strategy_id": strategy,
        "symbol": symbol,
        "side": side,
        "fill_qty": qty,
        "fill_price": price,
        "fill_time": T0 + timedelta(minutes=minutes),
        **extra,
    }


def _report(rows, **kwargs):
    return build_report(rows, now=NOW, **kwargs)


def _snapshot(at=NOW, rows=None):
    return {
        "as_of_ms": int(at.timestamp() * 1000),
        "rows": rows or [],
    }


INTEGER_FLOAT_BOOK_GOLDEN = {
    "accounted": True,
    "strategies": {
        "s1": {
            "fills": 2,
            "entry_fills": 1,
            "exit_fills": 1,
            "fills_in_closed_rounds": 0,
            "fills_in_open_rounds": 2,
            "closed_rounds": 0,
            "open_rounds": 1,
            "window_days": 30.0,
            "closed_rounds_in_window": 0,
            "closed_round_rate_per_day": 0.0,
            "median_holding_seconds": None,
            "n": 0,
            "realized_pnl_closed_rounds": 0,
            "wins": 0,
            "losses": 0,
            "first_fill_at": "2026-10-01T00:00:00+00:00",
            "last_closed_at": None,
            "oldest_open_round_opened_at": "2026-10-01T00:00:00+00:00",
            "position_side_unknown": 2,
            "legacy_exit_side_mapped": 0,
        },
        "s2": {
            "fills": 2,
            "entry_fills": 1,
            "exit_fills": 1,
            "fills_in_closed_rounds": 0,
            "fills_in_open_rounds": 2,
            "closed_rounds": 0,
            "open_rounds": 1,
            "window_days": 30.0,
            "closed_rounds_in_window": 0,
            "closed_round_rate_per_day": 0.0,
            "median_holding_seconds": None,
            "n": 0,
            "realized_pnl_closed_rounds": 0,
            "wins": 0,
            "losses": 0,
            "first_fill_at": "2026-10-01T00:00:00+00:00",
            "last_closed_at": None,
            "oldest_open_round_opened_at": "2026-10-01T00:00:00+00:00",
            "position_side_unknown": 0,
            "legacy_exit_side_mapped": 0,
        },
    },
    "totals": {
        "fills": 4,
        "attributed_to_a_strategy": 4,
        "unattributed": 0,
        "position_side_unknown": 2,
        "legacy_exit_side_mapped": 0,
    },
    "unattributed": {},
}


def _accounting_projection(result):
    return {
        "accounted": result["accounted"],
        "strategies": {
            strategy_id: {
                key: value
                for key, value in strategy.items()
                if key in INTEGER_FLOAT_BOOK_GOLDEN["strategies"][strategy_id]
            }
            for strategy_id, strategy in result["strategies"].items()
        },
        "totals": result["totals"],
        "unattributed": result["unattributed"],
    }


def test_orphan_overlay_allocates_exchange_quantity_newest_first_across_strategies():
    rows = [
        _fill("old", "buy", 1.0, 100.0, 0, symbol="BTCUSDT", order_id="old-order"),
        _fill("new", "buy", 1.0, 101.0, 60, symbol="BTCUSDT", order_id="new-order"),
    ]
    report = _report(
        rows,
        exchange=_snapshot(
            rows=[{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}]
        ),
        closed_entry_orders=set(),
    )

    old_leg = report["strategies"]["old"]["legs"]["BTCUSDT"]["LONG"]
    new_leg = report["strategies"]["new"]["legs"]["BTCUSDT"]["LONG"]
    assert old_leg["orphaned_quantity"] == pytest.approx(1.0)
    assert new_leg["held_quantity"] == pytest.approx(1.0)
    assert old_leg["open_lot_quantity"] == pytest.approx(
        old_leg["held_quantity"]
        + old_leg["orphaned_quantity"]
        + old_leg["ledger_closed_quantity"]
    )


def test_orphan_overlay_stale_snapshot_marks_nothing_and_preserves_statistics():
    rows = [_fill("s1", "buy", 1.0, 100.0, 0, order_id="entry")]
    before = _report(rows)
    after = _report(
        rows,
        exchange=_snapshot(NOW - timedelta(seconds=1801), []),
        closed_entry_orders=set(),
    )
    assert after["orphan_overlay"] == "disabled_stale"
    assert after["strategies"]["s1"]["orphaned_quantity"] == 0
    assert (
        after["strategies"]["s1"]["closed_rounds"]
        == before["strategies"]["s1"]["closed_rounds"]
    )


def test_orphan_overlay_handles_flat_snapshot_and_ledger_closed_lots():
    rows = [_fill("s1", "buy", 1.0, 100.0, 0, order_id="closed")]
    report = _report(
        rows,
        exchange=_snapshot(rows=[]),
        closed_entry_orders={"closed"},
    )
    leg = report["strategies"]["s1"]["legs"]["ETHUSDT"]["LONG"]
    assert leg["ledger_closed_quantity"] == pytest.approx(1.0)
    assert leg["orphaned_quantity"] == pytest.approx(0.0)


def test_orphan_overlay_maps_both_signs_and_holds_lots_newer_than_snapshot():
    snapshot_at = NOW - timedelta(minutes=5)
    rows = [
        _fill("long", "buy", 1.0, 100.0, 0, symbol="BTCUSDT", order_id="long"),
        _fill("short", "sell", 1.0, 100.0, 1, symbol="ETHUSDT", order_id="short"),
        _fill(
            "fresh",
            "buy",
            1.0,
            100.0,
            (NOW - T0).total_seconds() / 60,
            symbol="BTCUSDT",
            order_id="fresh",
        ),
    ]
    report = _report(
        rows,
        exchange=_snapshot(
            snapshot_at,
            [
                {"symbol": "BTCUSDT", "position_side": "BOTH", "quantity": "1"},
                {"symbol": "ETHUSDT", "position_side": "BOTH", "quantity": "-1"},
            ],
        ),
        closed_entry_orders=set(),
    )
    assert (
        report["strategies"]["short"]["legs"]["ETHUSDT"]["SHORT"]["exchange_quantity"]
        == 1
    )
    assert (
        report["strategies"]["fresh"]["legs"]["BTCUSDT"]["LONG"]["held_quantity"] == 1
    )


def test_orphan_overlay_does_not_mutate_book_or_closed_rounds():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0, order_id="entry"),
        _fill("s1", "sell", 1.0, 101.0, 5, order_id="exit"),
    ]
    book = RoundBook()
    for row in rows:
        book.apply(row)
    before = repr(book._books)
    baseline = book.report(now=NOW)
    with_overlay = book.report(
        now=NOW,
        exchange=_snapshot(rows=[]),
        closed_entry_orders=set(),
    )
    assert repr(book._books) == before
    assert (
        with_overlay["strategies"]["s1"]["closed_rounds"]
        == baseline["strategies"]["s1"]["closed_rounds"]
    )
    assert (
        with_overlay["strategies"]["s1"]["wins"] == baseline["strategies"]["s1"]["wins"]
    )


def test_report_mode_preserves_open_round_fields_until_apply():
    rows = [_fill("s1", "buy", 1.0, 100.0, 0, order_id="entry")]
    baseline = _report(rows)
    report_mode = _report(
        rows,
        exchange=_snapshot(rows=[]),
        closed_entry_orders=set(),
    )
    apply_mode = _report(
        rows,
        exchange=_snapshot(rows=[]),
        closed_entry_orders=set(),
        apply_overlay=True,
    )
    base_stats = baseline["strategies"]["s1"]
    report_stats = report_mode["strategies"]["s1"]
    assert {key: report_stats[key] for key in base_stats} == base_stats
    assert apply_mode["strategies"]["s1"]["open_rounds"] == 0


def test_apply_mode_preserves_open_rounds_when_snapshot_is_not_usable():
    rows = [_fill("s1", "buy", 1.0, 100.0, 0, order_id="entry")]
    baseline = _report(rows)["strategies"]["s1"]
    for snapshot in (
        _snapshot(NOW - timedelta(seconds=1801)),
        {"as_of_ms": None, "rows": []},
    ):
        applied = _report(
            rows,
            exchange=snapshot,
            closed_entry_orders=set(),
            apply_overlay=True,
        )["strategies"]["s1"]
        assert applied["open_rounds"] == baseline["open_rounds"]
        assert (
            applied["oldest_open_round_opened_at"]
            == baseline["oldest_open_round_opened_at"]
        )


def test_apply_mode_keeps_a_partly_held_lot_in_the_open_round():
    rows = [_fill("s1", "buy", 2.0, 100.0, 0, symbol="BTCUSDT", order_id="entry")]
    report = _report(
        rows,
        exchange=_snapshot(
            rows=[{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}]
        ),
        closed_entry_orders=set(),
        apply_overlay=True,
    )
    stats = report["strategies"]["s1"]
    leg = stats["legs"]["BTCUSDT"]["LONG"]
    assert stats["open_rounds"] == 1
    assert stats["oldest_open_round_opened_at"] == (T0).isoformat()
    assert leg["held_quantity"] == pytest.approx(1.0)
    assert leg["orphaned_quantity"] == pytest.approx(1.0)


def test_orphan_overlay_uses_relative_quantity_tolerance():
    rows = [_fill("s1", "buy", 1.0, 100.0, 0, symbol="BTCUSDT")]
    report = _report(
        rows,
        exchange=_snapshot(
            rows=[
                {
                    "symbol": "BTCUSDT",
                    "position_side": "LONG",
                    "quantity": "0.99999999995",
                }
            ]
        ),
        closed_entry_orders=set(),
    )
    assert report["strategies"]["s1"]["orphaned_quantity"] == 0


def test_late_exit_closes_a_book_even_when_the_overlay_would_have_orphaned_it():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0, symbol="BTCUSDT"),
        _fill("s1", "sell", 1.0, 101.0, 1, symbol="BTCUSDT"),
    ]
    report = _report(
        rows,
        exchange=_snapshot(
            rows=[{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "0"}]
        ),
        closed_entry_orders=set(),
        apply_overlay=True,
    )
    assert report["strategies"]["s1"]["closed_rounds"] == 1
    assert report["strategies"]["s1"]["orphaned_lots"] == 0


def test_overlay_keeps_same_leg_symbols_separate_and_matches_missing_order_ids_by_identity():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0, symbol="BTCUSDT"),
        _fill("s1", "buy", 1.0, 100.0, 1, symbol="ETHUSDT"),
    ]
    report = _report(
        rows,
        exchange=_snapshot(rows=[]),
        closed_entry_orders=set(),
    )
    assert (
        report["strategies"]["s1"]["legs"]["BTCUSDT"]["LONG"]["orphaned_quantity"] == 1
    )
    assert (
        report["strategies"]["s1"]["legs"]["ETHUSDT"]["LONG"]["orphaned_quantity"] == 1
    )


def test_orphan_overlay_reports_partial_lot_excess_without_mutating_quantity():
    rows = [_fill("s1", "buy", 2.0, 100.0, 0, symbol="BTCUSDT", order_id="entry")]
    report = _report(
        rows,
        exchange=_snapshot(
            rows=[{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}]
        ),
        closed_entry_orders=set(),
    )
    leg = report["strategies"]["s1"]["legs"]["BTCUSDT"]["LONG"]
    assert leg["held_quantity"] == pytest.approx(1.0)
    assert leg["orphaned_quantity"] == pytest.approx(1.0)
    assert leg["open_lot_quantity"] == pytest.approx(2.0)


def test_a_strategy_with_only_entries_shows_why_it_has_no_rounds():
    # bollinger_squeeze_alert: 225 fills, 0 closed rounds. Every fill is an entry; no exit is attributed to it.
    rows = [
        _fill("bollinger_squeeze_alert", "buy", 0.008, 2700 + i, i) for i in range(225)
    ]

    report = _report(rows)

    stats = report["strategies"]["bollinger_squeeze_alert"]
    assert stats["fills"] == 225
    assert stats["entry_fills"] == 225
    assert stats["exit_fills"] == 0
    assert stats["closed_rounds"] == 0
    assert stats["open_rounds"] == 1
    assert stats["fills_in_open_rounds"] == 225
    assert report["accounted"] is True


def test_exits_filed_under_another_strategy_id_are_not_lost_but_explained():
    rows = [
        _fill("bollinger_squeeze_alert", "buy", 1.0, 100.0, 0),
        _fill(
            "unknown", "sell", 1.0, 101.0, 30
        ),  # the exit, published without its strategy
        _fill("", "sell", 1.0, 99.0, 40),
    ]

    report = _report(rows)

    assert report["strategies"]["bollinger_squeeze_alert"]["closed_rounds"] == 0
    assert report["unattributed"] == {"placeholder_strategy_id": 1, "no_strategy_id": 1}
    assert report["totals"] == {
        "fills": 3,
        "attributed_to_a_strategy": 1,
        "unattributed": 2,
        "position_side_unknown": 1,
        "legacy_exit_side_mapped": 0,
    }


def test_unusable_fills_are_counted_with_their_reason():
    rows = [
        _fill("s1", "hold", 1.0, 100.0, 0),
        _fill("s1", "buy", None, 100.0, 1),
        _fill("s1", "buy", 1.0, 0, 2),
        {"event_type": "placed", "strategy_id": "s1"},  # not a fill at all: ignored
    ]

    report = _report(rows)

    assert report["unattributed"] == {"unusable_fill": 3}
    assert report["totals"]["fills"] == 3


def test_an_add_on_and_a_close_make_one_round_with_all_its_fills():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0),
        _fill("s1", "buy", 1.0, 102.0, 10),  # add-on
        _fill("s1", "sell", 2.0, 106.0, 90),
    ]

    stats = _report(rows)["strategies"]["s1"]

    assert stats["closed_rounds"] == 1
    assert stats["fills_in_closed_rounds"] == 3
    assert stats["open_rounds"] == 0
    assert stats["realized_pnl_closed_rounds"] == pytest.approx(
        (106 - 100) + (106 - 102)
    )
    assert stats["median_holding_seconds"] == 90 * 60
    assert stats["entry_fills"] == 2 and stats["exit_fills"] == 1


def test_a_partial_exit_leaves_the_round_open_until_the_position_is_flat():
    rows = [_fill("s1", "buy", 2.0, 100.0, 0), _fill("s1", "sell", 1.0, 101.0, 5)]
    assert _report(rows)["strategies"]["s1"]["closed_rounds"] == 0
    assert _report(rows)["strategies"]["s1"]["open_rounds"] == 1

    rows.append(_fill("s1", "sell", 1.0, 103.0, 20))
    stats = _report(rows)["strategies"]["s1"]

    assert stats["closed_rounds"] == 1
    assert stats["open_rounds"] == 0
    assert stats["median_holding_seconds"] == 20 * 60


def test_a_flip_closes_the_round_and_opens_the_next_one():
    rows = [_fill("s1", "buy", 1.0, 100.0, 0), _fill("s1", "sell", 3.0, 101.0, 10)]

    report = _report(rows)
    stats = report["strategies"]["s1"]

    assert stats["closed_rounds"] == 1
    assert stats["open_rounds"] == 1  # the short opened by the remaining 2
    assert stats["fills"] == 2
    assert report["accounted"] is True


def test_symbols_and_strategies_have_their_own_rounds():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0, symbol="ETHUSDT"),
        _fill("s1", "buy", 1.0, 50.0, 1, symbol="BTCUSDT"),
        _fill("s1", "sell", 1.0, 101.0, 2, symbol="ETHUSDT"),
        _fill("s2", "sell", 1.0, 99.0, 3, symbol="ETHUSDT"),
    ]

    report = _report(rows)

    assert report["strategies"]["s1"]["closed_rounds"] == 1
    assert report["strategies"]["s1"]["open_rounds"] == 1  # BTCUSDT
    assert report["strategies"]["s2"]["closed_rounds"] == 0


def test_the_rate_and_holding_time_cover_the_window_and_report_n():
    old = [
        _fill("s1", "buy", 1.0, 100.0, 0),
        _fill("s1", "sell", 1.0, 101.0, 60),  # closed on Oct 1, outside a 3-day window
    ]
    recent_start = (NOW - T0).total_seconds() / 60 - 60 * 24  # a day before now
    recent = [
        _fill("s1", "buy", 1.0, 100.0, recent_start),
        _fill("s1", "sell", 1.0, 99.0, recent_start + 120),
        _fill("s1", "buy", 1.0, 100.0, recent_start + 200),
        _fill("s1", "sell", 1.0, 102.0, recent_start + 500),
    ]

    stats = _report(old + recent, window_days=3)["strategies"]["s1"]

    assert stats["closed_rounds"] == 3
    assert stats["closed_rounds_in_window"] == 2
    assert stats["n"] == 2
    assert stats["closed_round_rate_per_day"] == pytest.approx(2 / 3)
    assert stats["median_holding_seconds"] == pytest.approx((120 * 60 + 300 * 60) / 2)


def test_no_closed_round_in_the_window_has_no_holding_time():
    stats = _report([_fill("s1", "buy", 1.0, 100.0, 0)])["strategies"]["s1"]

    assert stats["median_holding_seconds"] is None
    assert stats["n"] == 0
    assert stats["closed_round_rate_per_day"] == 0


def test_fills_in_any_input_order_give_the_same_rounds():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0),
        _fill("s1", "sell", 1.0, 101.0, 10),
    ]

    assert _report(list(reversed(rows)))["strategies"]["s1"]["closed_rounds"] == 1


def test_every_fill_is_always_accounted_for():
    rng = random.Random(737)
    strategies = ["s1", "s2", "unknown", ""]
    rows = [
        _fill(
            rng.choice(strategies),
            rng.choice(["buy", "sell"]),
            rng.choice([0.5, 1.0, 2.0]),
            100 + rng.random(),
            i,
            symbol=rng.choice(["ETHUSDT", "BTCUSDT"]),
        )
        for i in range(500)
    ]

    report = _report(rows)

    assert report["accounted"] is True
    total = sum(s["fills"] for s in report["strategies"].values()) + sum(
        report["unattributed"].values()
    )
    assert total == report["totals"]["fills"] == 500


def test_the_round_book_can_be_fed_one_fill_at_a_time():
    book = RoundBook()
    book.apply(_fill("s1", "buy", 1.0, 100.0, 0))
    book.apply(_fill("s1", "sell", 1.0, 101.0, 5))

    assert len(book.closed) == 1
    assert book.closed[0].holding_seconds == 300


@pytest.mark.asyncio
async def test_the_endpoint_reports_the_rounds_and_says_when_it_was_truncated():
    import data_manager.api.app as api_module
    from data_manager.api.routes.analysis import get_closed_rounds

    rows = [_fill("s1", "buy", 1.0, 100.0, 0), _fill("s1", "sell", 1.0, 101.0, 5)]
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.to_list = AsyncMock(return_value=rows)
    collection = MagicMock()
    collection.find.return_value = cursor
    api_module.db_manager = SimpleNamespace(
        mongodb_adapter=SimpleNamespace(db={"execution_events": collection})
    )
    try:
        report = await get_closed_rounds(strategy_id="s1", window_days=30.0)
    finally:
        api_module.db_manager = None

    assert report["strategies"]["s1"]["closed_rounds"] == 1
    assert report["metadata"]["fills_read"] == 2
    assert report["metadata"]["truncated"] is False
    assert "strategy_id" not in collection.find.call_args.args[0]
    assert set(report["strategies"]) == {"s1"}


@pytest.mark.asyncio
async def test_rounds_endpoint_apply_excludes_ledger_closed_lots(monkeypatch):
    import data_manager.api.app as api_module
    import data_manager.db.repositories.ledger_repository as ledger_module
    from data_manager.api.routes.analysis import get_closed_rounds

    class FakeRepository:
        def __init__(self, *_args):
            pass

        def round_overlay_snapshot(self):
            return _snapshot(datetime.now(UTC), [])

        def closed_entry_order_ids(self):
            return {"closed"}

        async def live_closed_entry_order_ids(self):
            return set()

    rows = [_fill("s1", "buy", 1.0, 100.0, 0, order_id="closed")]
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.to_list = AsyncMock(return_value=rows)
    collection = MagicMock()
    collection.find.return_value = cursor
    api_module.db_manager = SimpleNamespace(
        mongodb_adapter=SimpleNamespace(db={"execution_events": collection}),
        mysql_adapter=object(),
    )
    monkeypatch.setattr(ledger_module, "LedgerRepository", FakeRepository)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "apply")
    try:
        report = await get_closed_rounds(strategy_id="s1", window_days=30.0)
    finally:
        api_module.db_manager = None

    stats = report["strategies"]["s1"]
    leg = stats["legs"]["ETHUSDT"]["LONG"]
    assert stats["open_rounds"] == 0
    assert stats["ledger_closed_rounds"] == 1
    assert leg["ledger_closed_quantity"] == pytest.approx(1.0)


def _routed_collection(by_strategy_filter):
    """An execution_events collection whose find() answers per query (all fills, or one strategy)."""
    calls = []

    def find(query, *args, **kwargs):
        calls.append(query)
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.to_list = AsyncMock(
            side_effect=lambda length=None: by_strategy_filter(query, length)
        )
        return cursor

    collection = MagicMock()
    collection.find.side_effect = find
    return collection, calls


@pytest.mark.asyncio
async def test_filtered_call_takes_its_figures_from_its_own_fills_when_all_fills_are_cut(
    monkeypatch,
):
    """The read of all fills is cut at the cap: the strategy's figures come from a read of ITS fills."""
    import data_manager.api.app as api_module
    import data_manager.api.routes.analysis as analysis_route
    from data_manager.api.routes.analysis import get_closed_rounds

    own = [_fill("s1", "buy", 1.0, 100.0, i * 10) for i in range(3)] + [
        _fill("s1", "sell", 3.0, 101.0, 100)
    ]
    # the cut read holds only the first fills of the account, none of them a close of s1
    cut = [_fill("s2", "buy", 1.0, 100.0, 0)]

    def answer(query, length):
        return own if query.get("strategy_id") == "s1" else cut

    collection, calls = _routed_collection(answer)
    api_module.db_manager = SimpleNamespace(
        mongodb_adapter=SimpleNamespace(db={"execution_events": collection})
    )
    monkeypatch.setattr(analysis_route, "_ROUND_MAX_FILLS", 1)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    try:
        report = await get_closed_rounds(strategy_id="s1", window_days=30.0)
    finally:
        api_module.db_manager = None

    assert report["orphan_overlay"] == "disabled_truncated"
    assert set(report["strategies"]) == {"s1"}
    assert report["strategies"]["s1"]["closed_rounds"] == 1  # from its own fills
    assert report["strategies"]["s1"]["fills"] == 4
    assert report["metadata"]["fills_read"] == 4
    assert [("strategy_id" in call) for call in calls] == [False, True]


@pytest.mark.asyncio
async def test_filtered_call_slices_the_complete_replay_and_keeps_the_totals_of_its_strategy(
    monkeypatch,
):
    import data_manager.api.app as api_module
    from data_manager.api.routes.analysis import get_closed_rounds

    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0),
        _fill("s1", "sell", 1.0, 101.0, 5),
        _fill("s2", "buy", 1.0, 100.0, 0),
        {"event_type": "filled", "strategy_id": "unknown", "symbol": "ETHUSDT"},
    ]
    collection, calls = _routed_collection(lambda query, length: rows)
    api_module.db_manager = SimpleNamespace(
        mongodb_adapter=SimpleNamespace(db={"execution_events": collection})
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    try:
        unfiltered = await get_closed_rounds(strategy_id=None, window_days=30.0)
        filtered = await get_closed_rounds(strategy_id="s1", window_days=30.0)
    finally:
        api_module.db_manager = None

    assert set(filtered["strategies"]) == {"s1"}
    assert filtered["strategies"]["s1"] == unfiltered["strategies"]["s1"]
    assert filtered["totals"]["fills"] == 2
    assert filtered["unattributed"] == {}
    assert filtered["accounted"] is True
    assert unfiltered["totals"]["unattributed"] == 1


@pytest.mark.asyncio
async def test_the_endpoint_needs_the_database():
    from fastapi import HTTPException

    import data_manager.api.app as api_module
    from data_manager.api.routes.analysis import get_closed_rounds

    api_module.db_manager = None
    with pytest.raises(HTTPException) as excinfo:
        await get_closed_rounds(strategy_id=None, window_days=30.0)

    assert excinfo.value.status_code == 503


def test_the_cli_prints_a_line_per_strategy_and_fails_only_when_a_fill_is_unaccounted(
    monkeypatch, capsys
):
    report = build_report(
        [_fill("s1", "buy", 1.0, 100.0, 0), _fill("unknown", "sell", 1.0, 100.0, 1)],
        now=NOW,
    )

    async def fake_run(_args):
        return report

    monkeypatch.setattr(round_report, "run", fake_run)

    assert round_report.main(["--days", "7"]) == 0
    out = capsys.readouterr().out
    assert "s1: fills=1 (entry=1 exit=0) closed_rounds=0 open_rounds=1" in out
    assert "unattributed fills: {'placeholder_strategy_id': 1}" in out

    report["accounted"] = False
    assert round_report.main([]) == 1


# --- hedge mode: rounds are kept per position side -------------------------------------------------


def test_hedge_legs_are_separate_rounds_not_netted():
    # BTCUSDT has a LONG and a SHORT open at once: a SELL on the LONG closes it, it does not open or
    # touch the SHORT.
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0, position_side="LONG"),
        _fill("s1", "sell", 1.0, 90.0, 1, position_side="SHORT"),  # opens the SHORT
        _fill(
            "s1", "sell", 1.0, 110.0, 2, position_side="LONG"
        ),  # closes the LONG: +10
    ]
    report = _report(rows)
    stats = report["strategies"]["s1"]
    assert stats["closed_rounds"] == 1
    assert stats["open_rounds"] == 1  # the SHORT is still open
    assert stats["entry_fills"] == 2
    assert stats["exit_fills"] == 1
    assert stats["realized_pnl_closed_rounds"] == pytest.approx(10.0)
    assert stats["position_side_unknown"] == 0
    assert report["totals"]["position_side_unknown"] == 0
    assert report["accounted"] is True


def test_buy_on_a_short_is_an_exit_and_the_short_pnl_is_inverted():
    rows = [
        _fill("s1", "sell", 2.0, 100.0, 0, position_side="SHORT"),
        _fill("s1", "buy", 1.0, 95.0, 10, position_side="SHORT"),  # +5
        _fill("s1", "buy", 1.0, 105.0, 20, position_side="SHORT"),  # -5, flat
    ]
    stats = _report(rows)["strategies"]["s1"]
    assert stats["closed_rounds"] == 1
    assert stats["entry_fills"] == 1
    assert stats["exit_fills"] == 2
    assert stats["realized_pnl_closed_rounds"] == pytest.approx(0.0)
    assert stats["median_holding_seconds"] == pytest.approx(20 * 60)


def test_position_side_is_read_from_ps_and_from_the_stored_payload():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0, ps="LONG"),
        _fill("s1", "sell", 1.0, 101.0, 1, payload={"position_side": "LONG"}),
    ]
    stats = _report(rows)["strategies"]["s1"]
    assert stats["closed_rounds"] == 1
    assert stats["position_side_unknown"] == 0


def test_a_leg_exit_without_an_open_lot_is_unattributed_not_a_flip():
    rows = [_fill("s1", "sell", 1.0, 100.0, 0, position_side="LONG")]
    report = _report(rows)
    assert report["unattributed"] == {"exit_without_entry": 1}
    assert "s1" not in report["strategies"]


def test_fills_without_a_position_side_are_netted_and_counted():
    # today's netting: BUY then SELL close a round, and both rows are counted as netted
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0),
        _fill("s1", "sell", 1.0, 101.0, 1),
        _fill(
            "s1", "buy", 1.0, 100.0, 2, position_side="BOTH"
        ),  # one-way: nets, not "unknown"
    ]
    report = _report(rows)
    stats = report["strategies"]["s1"]
    assert stats["closed_rounds"] == 1
    assert stats["position_side_unknown"] == 2
    assert report["totals"]["position_side_unknown"] == 2
    assert report["accounted"] is True


def test_netted_flip_tags_the_flipping_fill_on_the_new_round():
    book = RoundBook()
    book.apply(_fill("s1", "buy", 1.0, 100.0, 0, decision_id="E"))
    book.apply(_fill("s1", "sell", 2.0, 101.0, 1, decision_id="X"))
    assert book.closed[0].decision_ids == ("E", "X")
    cycle = book._books[("s1", "ETHUSDT", "NET")].cycle
    assert cycle is not None
    assert cycle.decision_ids == ["X"]
    book.apply(_fill("s1", "buy", 1.0, 100.0, 2, decision_id="Z"))
    assert cycle.decision_ids == ["X", "Z"]


def _flip_rows(fee=True):
    extra = {"fee": "{}", "fee_asset": "USDT"} if fee else {}

    def with_fee(amount, **kwargs):
        return {
            **kwargs,
            **{k: v.format(amount) if k == "fee" else v for k, v in extra.items()},
        }

    return [
        _fill(
            "s1",
            "buy",
            1.0,
            100.0,
            0,
            decision_id="E",
            position_id="P1",
            **with_fee("0.10"),
        ),
        _fill(
            "s1",
            "sell",
            2.0,
            101.0,
            1,
            decision_id="X",
            position_id="P1",
            **with_fee("0.20"),
        ),
        _fill(
            "s1",
            "buy",
            1.0,
            99.0,
            2,
            decision_id="Z",
            position_id="P2",
            **with_fee("0.10"),
        ),
    ]


def test_a_netted_flip_does_not_double_count_the_flipping_fills_fee_or_position_id():
    book = RoundBook()
    for row in _flip_rows():
        book.apply(row)
    first, second = book.closed
    assert (first.fees, first.fills, first.fee_unknown_fills) == (Decimal("0.30"), 2, 0)
    assert (second.fees, second.fills, second.fee_unknown_fills) == (
        Decimal("0.10"),
        1,
        0,
    )
    assert first.fees + second.fees == Decimal(
        "0.40"
    )  # the fill fees, each counted once
    assert first.position_ids == ("P1",)
    assert second.position_ids == (
        "P2",
    )  # the flipping fill's position id stays with the round it closed
    assert first.decision_ids == ("E", "X")
    assert second.decision_ids == (
        "X",
        "Z",
    )  # only its decision id travels to the new round


def test_a_netted_flip_does_not_double_count_unknown_fees():
    book = RoundBook()
    for row in _flip_rows(fee=False):
        book.apply(row)
    first, second = book.closed
    assert (first.fills, first.fee_unknown_fills) == (2, 2)
    assert (second.fills, second.fee_unknown_fills) == (1, 1)
    for closed in book.closed:
        assert closed.fee_unknown_fills <= closed.fills
    assert sum(c.fee_unknown_fills for c in book.closed) == 3  # one per fill


def test_the_open_round_after_a_flip_carries_no_fee_and_no_position_id_of_the_flipping_fill():
    book = RoundBook()
    for row in _flip_rows()[:2]:
        book.apply(row)
    cycle = book._books[("s1", "ETHUSDT", "NET")].cycle
    assert cycle is not None
    assert (cycle.fees, cycle.fee_unknown_fills, cycle.fills) == (Decimal("0"), 0, 0)
    assert cycle.position_ids == [] and cycle.decision_ids == ["X"]


def _netted_oracle(rows):
    """The rounds of one netted (strategy, symbol), worked out independently of RoundBook: a fill belongs to the
    round open before it; a fill that takes the position to zero or across it closes that round, and across it
    only its decision id starts the next one."""
    position = 0.0
    rounds = [
        {
            "fees": Decimal("0"),
            "unknown": 0,
            "fills": 0,
            "positions": [],
            "decisions": [],
        }
    ]
    closed = []
    for row in rows:
        current = rounds[-1]
        current["fills"] += 1
        if row.get("fee") is None:
            current["unknown"] += 1
        else:
            current["fees"] += abs(Decimal(row["fee"]))
        for key, bucket in (("position_id", "positions"), ("decision_id", "decisions")):
            if row.get(key) and row[key] not in current[bucket]:
                current[bucket].append(row[key])
        before = position
        position += row["fill_qty"] if row["side"] == "buy" else -row["fill_qty"]
        if before != 0 and (position == 0 or (before > 0) != (position > 0)):
            closed.append(current)
            fresh = {
                "fees": Decimal("0"),
                "unknown": 0,
                "fills": 0,
                "positions": [],
                "decisions": [],
            }
            if position != 0 and row.get("decision_id"):
                fresh["decisions"].append(row["decision_id"])
            rounds.append(fresh)
    return closed


@pytest.mark.parametrize("seed", range(25))
def test_round_fees_fee_unknowns_and_ids_match_an_independent_oracle_under_random_netted_flips(
    seed,
):
    rng = random.Random(seed)
    rows = {key: [] for key in (("a", "ETHUSDT"), ("a", "BTCUSDT"), ("b", "ETHUSDT"))}
    sequence = []
    for i in range(120):
        strategy, symbol = rng.choice(list(rows))
        row = _fill(
            strategy,
            rng.choice(["buy", "sell"]),
            rng.choice([0.5, 1.0, 1.5, 2.0]),
            100 + rng.random(),
            i,
            symbol=symbol,
            decision_id=f"D{i}",
            position_id=f"P{rng.randint(1, 6)}",
        )
        if rng.random() < 0.8:
            row["fee"] = f"{rng.randint(1, 99) / 100:.2f}"
            row["fee_asset"] = "USDT"
        rows[(strategy, symbol)].append(row)
        sequence.append(row)
    book = RoundBook()
    for row in sequence:
        book.apply(row)
    for (strategy, symbol), group in rows.items():
        expected = _netted_oracle(group)
        actual = [
            c for c in book.closed if (c.strategy_id, c.symbol) == (strategy, symbol)
        ]
        assert len(actual) == len(expected), (seed, strategy, symbol)
        for closed, want in zip(actual, expected, strict=True):
            assert closed.fees == want["fees"], (seed, closed.decision_ids)
            assert closed.fee_unknown_fills == want["unknown"]
            assert closed.fills == want["fills"]
            assert closed.fee_unknown_fills <= closed.fills
            assert list(closed.position_ids) == want["positions"]
            assert list(closed.decision_ids) == want["decisions"]


def test_hedge_and_netted_fills_stay_fully_accounted_under_random_input():
    rng = random.Random(7)
    rows = []
    for i in range(400):
        extra = rng.choice(
            [{}, {"position_side": "LONG"}, {"position_side": "SHORT"}, {"ps": "BOTH"}]
        )
        rows.append(
            _fill(
                rng.choice(["a", "b", "unknown"]),
                rng.choice(["buy", "sell"]),
                rng.choice([0.5, 1.0, 2.0]),
                100 + rng.random(),
                i,
                symbol=rng.choice(["ETHUSDT", "BTCUSDT"]),
                **extra,
            )
        )
    report = _report(rows)
    assert report["accounted"] is True
    assert report["totals"]["fills"] == 400


# --- the per-strategy fields the CIO's posterior and cold-start rules read (cio#297) -----------------


def test_report_carries_wins_losses_and_the_round_timestamps():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0),
        _fill("s1", "sell", 1.0, 110.0, 10),  # win
        _fill("s1", "buy", 1.0, 100.0, 20),
        _fill("s1", "sell", 1.0, 90.0, 30),  # loss
        _fill("s1", "buy", 1.0, 100.0, 40),
        _fill("s1", "sell", 1.0, 100.0, 50),  # flat: neither
        _fill("s1", "buy", 1.0, 100.0, 60),  # open round
    ]
    stats = _report(rows)["strategies"]["s1"]
    assert (stats["wins"], stats["losses"], stats["closed_rounds"]) == (1, 1, 3)
    assert stats["first_fill_at"] == (T0).isoformat()
    assert stats["last_closed_at"] == (T0 + timedelta(minutes=50)).isoformat()
    assert (
        stats["oldest_open_round_opened_at"] == (T0 + timedelta(minutes=60)).isoformat()
    )


def test_a_strategy_with_only_entries_has_no_closed_timestamp_and_an_old_open_round():
    rows = [_fill("s1", "buy", 1.0, 100.0, i) for i in range(5)]
    stats = _report(rows)["strategies"]["s1"]
    assert (stats["wins"], stats["losses"]) == (0, 0)
    assert stats["last_closed_at"] is None
    assert (
        stats["first_fill_at"] == stats["oldest_open_round_opened_at"] == T0.isoformat()
    )


def test_ledger_repository_reads_overlay_inputs_without_writes():
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def mappings(self):
            return self

        def first(self):
            return self.rows[0] if self.rows else None

        def all(self):
            return self.rows

        def scalars(self):
            return self

    repo = LedgerRepository(object(), None)

    def run(statement, _params=None):
        if "snapshot" in statement:
            return Result([{"as_of_ms": 1_000}])
        if "ledger_exchange_positions" in statement:
            return Result(
                [{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}]
            )
        return Result(["entry-order"])

    repo._run = run
    assert repo.round_overlay_snapshot() == {
        "as_of_ms": 1_000,
        "rows": [{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}],
    }
    assert repo.closed_entry_order_ids() == {"entry-order"}


@pytest.mark.asyncio
async def test_endpoint_loads_overlay_inputs_and_reports_fresh_mode(monkeypatch):
    import data_manager.api.app as api_module
    import data_manager.db.repositories.ledger_repository as ledger_module
    from data_manager.api.routes.analysis import get_closed_rounds

    rows = [_fill("s1", "buy", 1.0, 100.0, 0, symbol="BTCUSDT", order_id="entry")]
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.to_list = AsyncMock(return_value=rows)
    collection = MagicMock()
    collection.find.return_value = cursor

    class FakeRepository:
        def __init__(self, *_args):
            pass

        def round_overlay_snapshot(self):
            return {"as_of_ms": int(datetime.now(UTC).timestamp() * 1000), "rows": []}

        def closed_entry_order_ids(self):
            return set()

        async def live_closed_entry_order_ids(self):
            return set()

    monkeypatch.setattr(ledger_module, "LedgerRepository", FakeRepository)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    api_module.db_manager = SimpleNamespace(
        mongodb_adapter=SimpleNamespace(db={"execution_events": collection}),
        mysql_adapter=object(),
    )
    try:
        report = await get_closed_rounds(strategy_id=None, window_days=30.0)
    finally:
        api_module.db_manager = None
    assert report["orphan_overlay"] == "enabled"
    assert report["exchange_snapshot"] == "fresh"
    assert report["strategies"]["s1"]["orphaned_lots"] == 1


# ----------------------------------------------------------------------------------------------
# Provability and production shapes (petrosa-data-manager#576, spec 3.8)
# ----------------------------------------------------------------------------------------------
OPEN_ROUND_KEYS = {
    "open_rounds",
    "oldest_open_round_opened_at",
    "first_fill_at",
    "fills_in_open_rounds",
}


def _iceberg_fills():
    """26 BUY entries and 3 SELLs on BTCUSDT, none carrying a position side (a NET book)."""
    rows = [
        _fill(
            "iceberg_detector",
            "buy",
            0.001,
            100000.0 + i,
            i * 100,
            symbol="BTCUSDT",
            order_id=f"ice-buy-{i}",
        )
        for i in range(26)
    ]
    rows += [
        _fill(
            "iceberg_detector",
            "sell",
            0.001,
            100500.0 + i,
            3000 + i * 10,
            symbol="BTCUSDT",
            order_id=f"ice-sell-{i}",
        )
        for i in range(3)
    ]
    return rows


def _production_fills():
    rows = _iceberg_fills()
    # ichimoku: seven closed hedge-mode rounds, then an open one that the exchange still holds
    for n in range(7):
        base = 5000 + n * 60
        rows.append(
            _fill(
                "ichimoku",
                "buy",
                1.0,
                2000.0,
                base,
                symbol="ETHUSDT",
                position_side="LONG",
                order_id=f"ich-in-{n}",
                fee=0.1,
                fee_asset="USDT",
                payload={"position_id": f"ich-{n}", "decision_id": f"dec-{n}"},
            )
        )
        rows.append(
            _fill(
                "ichimoku",
                "sell",
                1.0,
                2010.0 - 30 * (n % 2),
                base + 30,
                symbol="ETHUSDT",
                position_side="LONG",
                order_id=f"ich-out-{n}",
                fee=0.1,
                fee_asset="USDT",
                payload={"position_id": f"ich-{n}", "decision_id": f"dec-{n}"},
            )
        )
    rows.append(
        _fill(
            "ichimoku",
            "buy",
            2.0,
            2000.0,
            6000,
            symbol="ETHUSDT",
            position_side="LONG",
            order_id="ich-open",
        )
    )
    # rsi: entries only, on a leg the exchange no longer holds
    rows += [
        _fill(
            "rsi",
            "sell",
            0.5,
            50.0,
            200 + i * 30,
            symbol="SOLUSDT",
            position_side="SHORT",
            order_id=f"rsi-{i}",
        )
        for i in range(4)
    ]
    # volume_surge: a closed round plus entries (netted) on a second symbol
    rows += [
        _fill("volume", "buy", 1.0, 10.0, 300, symbol="XRPUSDT", order_id="vol-1"),
        _fill("volume", "sell", 1.0, 11.0, 320, symbol="XRPUSDT", order_id="vol-2"),
        _fill("volume", "buy", 3.0, 10.0, 400, symbol="XRPUSDT", order_id="vol-3"),
    ]
    return rows


def _production_exchange():
    return _snapshot(
        rows=[
            {"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "0.0006"},
            {"symbol": "ETHUSDT", "position_side": "LONG", "quantity": "2"},
        ]
    )


def _net_r(book):
    from data_manager.services.strategy_net_r import score_rounds, strategy_net_r

    return strategy_net_r(score_rounds(book.closed))


def test_replay_with_and_without_the_overlay_gives_identical_figures_for_every_strategy():
    rows = _production_fills()
    plain = _report(rows)
    report_mode = _report(
        rows, exchange=_production_exchange(), closed_entry_orders={"ich-open"}
    )
    applied = _report(
        rows,
        exchange=_production_exchange(),
        closed_entry_orders={"ich-open"},
        apply_overlay=True,
    )

    assert set(plain["strategies"]) == {"iceberg_detector", "ichimoku", "rsi", "volume"}
    for strategy, base in plain["strategies"].items():
        # report mode: every field of the plain report is identical
        assert {k: report_mode["strategies"][strategy][k] for k in base} == base
        # apply mode: only the open-round fields may move
        for key in set(base) - OPEN_ROUND_KEYS:
            assert applied["strategies"][strategy][key] == base[key], (strategy, key)
    assert report_mode["totals"] == plain["totals"] == applied["totals"]
    assert report_mode["unattributed"] == plain["unattributed"]
    assert report_mode["accounted"] is True
    assert applied["accounted"] is True

    def book_of(**kwargs):
        book = RoundBook()
        for row in sorted(rows, key=lambda r: r["fill_time"]):
            book.apply(row)
        before = (repr(book._books), repr(book.closed), _net_r(book))
        book.report(now=NOW, **kwargs)
        return before, (repr(book._books), repr(book.closed), _net_r(book))

    before, after = book_of(
        exchange=_production_exchange(),
        closed_entry_orders={"ich-open"},
        apply_overlay=True,
    )
    assert before == after  # books, closed rounds and strategy_net_r untouched
    assert before[2]["strategies"]["ichimoku"]["closed_rounds"] == 7


def test_iceberg_oldest_lots_are_orphaned_when_the_exchange_holds_0_0006():
    rows = _iceberg_fills()
    exchange = _snapshot(
        rows=[{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "0.0006"}]
    )
    plain = _report(rows)["strategies"]["iceberg_detector"]
    report_mode = _report(rows, exchange=exchange, closed_entry_orders=set())
    applied = _report(
        rows, exchange=exchange, closed_entry_orders=set(), apply_overlay=True
    )

    leg = report_mode["strategies"]["iceberg_detector"]["legs"]["BTCUSDT"]["LONG"]
    # 26 BUY - 3 SELL (FIFO, oldest lots consumed) = 23 lots of 0.001 open
    assert leg["open_lot_quantity"] == pytest.approx(0.023)
    assert leg["exchange_quantity"] == pytest.approx(0.0006)
    assert leg["held_quantity"] == pytest.approx(0.0006)
    assert leg["orphaned_quantity"] == pytest.approx(0.0224)
    # the 22 oldest lots are fully orphaned; the newest one is only partly (0.0004 of 0.001)
    assert len(leg["orphaned"]) == 23
    assert leg["orphaned"][0]["quantity"] == pytest.approx(0.0004)  # newest first
    assert leg["orphaned"][-1]["order_id"] == "ice-buy-3"  # oldest open lot
    assert leg["held_quantity"] + leg["orphaned_quantity"] == pytest.approx(0.023)
    # report mode keeps the stale 256 h figures; apply moves to the held lot
    assert (
        report_mode["strategies"]["iceberg_detector"]["oldest_open_round_opened_at"]
        == plain["oldest_open_round_opened_at"]
    )
    stats = applied["strategies"]["iceberg_detector"]
    assert stats["open_rounds"] == 1
    assert (
        stats["oldest_open_round_opened_at"]
        == (T0 + timedelta(minutes=25 * 100)).isoformat()
    )
    assert stats["oldest_open_round_opened_at"] != plain["oldest_open_round_opened_at"]
    assert stats["closed_rounds"] == plain["closed_rounds"]


def test_a_net_leg_of_short_lots_is_allocated_on_the_short_side():
    rows = [
        _fill("s1", "sell", 1.0, 100.0, 0, symbol="BTCUSDT", order_id="a"),
        _fill("s1", "sell", 1.0, 100.0, 60, symbol="BTCUSDT", order_id="b"),
        _fill("s1", "buy", 0.5, 99.0, 90, symbol="BTCUSDT", order_id="c"),
    ]
    report = _report(
        rows,
        exchange=_snapshot(
            rows=[{"symbol": "BTCUSDT", "position_side": "SHORT", "quantity": "-0.6"}]
        ),
        closed_entry_orders=set(),
        apply_overlay=True,
    )

    stats = report["strategies"]["s1"]
    assert set(stats["legs"]["BTCUSDT"]) == {"SHORT"}  # the side of the current lots
    leg = stats["legs"]["BTCUSDT"]["SHORT"]
    assert leg["open_lot_quantity"] == pytest.approx(1.5)  # 2.0 sold - 0.5 bought back
    assert leg["exchange_quantity"] == pytest.approx(0.6)
    assert leg["held_quantity"] == pytest.approx(0.6)
    assert leg["orphaned_quantity"] == pytest.approx(0.9)
    assert stats["open_rounds"] == 1
    assert (
        stats["oldest_open_round_opened_at"] == (T0 + timedelta(minutes=60)).isoformat()
    )


def test_report_and_apply_differ_only_in_the_open_round_fields_on_multi_lot_books():
    rows = (
        [
            _fill(
                "a", "buy", 1.0, 100.0, i * 30, symbol="BTCUSDT", position_side="LONG"
            )
            for i in range(4)
        ]
        + [
            _fill(
                "b",
                "buy",
                2.0,
                100.0,
                15 + i * 30,
                symbol="BTCUSDT",
                position_side="LONG",
            )
            for i in range(3)
        ]
        + [_fill("a", "buy", 1.0, 5.0, 10, symbol="ETHUSDT", position_side="LONG")]
    )
    exchange = _snapshot(
        rows=[{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "3"}]
    )
    plain = _report(rows)
    report_mode = _report(rows, exchange=exchange, closed_entry_orders=set())
    applied = _report(
        rows, exchange=exchange, closed_entry_orders=set(), apply_overlay=True
    )

    for strategy in ("a", "b"):
        base = plain["strategies"][strategy]
        in_report = report_mode["strategies"][strategy]
        in_apply = applied["strategies"][strategy]
        assert {k: in_report[k] for k in base} == base
        assert (
            in_report["legs"] == in_apply["legs"]
        )  # the same allocation in both modes
        assert in_report["orphaned_quantity"] == in_apply["orphaned_quantity"]
    # BTCUSDT: lots of a at 0,30,60,90 and of b at 15,45,75 (2.0 each); the exchange holds 3.0 of the newest
    b_leg = applied["strategies"]["b"]["legs"]["BTCUSDT"]["LONG"]
    a_leg = applied["strategies"]["a"]["legs"]["BTCUSDT"]["LONG"]
    assert b_leg["held_quantity"] + a_leg["held_quantity"] == pytest.approx(3.0)
    assert b_leg["held_quantity"] == pytest.approx(2.0)  # b@75 (2.0) is the newest lot
    assert a_leg["held_quantity"] == pytest.approx(1.0)  # a@90 (1.0)
    # a: the BTCUSDT book keeps its held lot (the newest, minute 90); its ETHUSDT lot is orphaned (no row)
    assert applied["strategies"]["a"]["open_rounds"] == 1
    assert (
        applied["strategies"]["a"]["oldest_open_round_opened_at"]
        == (T0 + timedelta(minutes=90)).isoformat()
    )
    assert applied["strategies"]["a"]["fills_in_orphaned_rounds"] == 1
    assert applied["accounted"] is True


def test_a_real_late_exit_after_the_snapshot_closes_the_orphaned_lot():
    entry = _fill("s1", "buy", 1.0, 100.0, 0, symbol="BTCUSDT", order_id="entry")
    snapshot_at = T0 + timedelta(hours=4)
    now = snapshot_at + timedelta(minutes=10)
    exchange = _snapshot(
        at=snapshot_at,
        rows=[],  # flat at the snapshot: the lot is orphaned
    )
    late_exit = _fill(
        "s1", "sell", 1.0, 101.0, 4 * 60 + 5, symbol="BTCUSDT", order_id="late-exit"
    )

    before = build_report(
        [entry],
        now=now,
        exchange=exchange,
        closed_entry_orders=set(),
        apply_overlay=True,
    )["strategies"]["s1"]
    after = build_report(
        [entry, late_exit],
        now=now,
        exchange=exchange,
        closed_entry_orders=set(),
        apply_overlay=True,
    )

    assert before["orphaned_lots"] == 1
    assert before["open_rounds"] == 0
    stats = after["strategies"]["s1"]
    assert stats["closed_rounds"] == 1
    assert stats["orphaned_lots"] == 0
    assert stats["open_rounds"] == 0
    assert after["unattributed"] == {}  # no exit_without_entry noise
    assert after["accounted"] is True
    assert "SHORT" not in stats["legs"].get(
        "BTCUSDT", {}
    )  # no ghost short on a NET book


def test_apply_mode_counts_the_fills_of_a_fully_orphaned_book_so_the_check_balances():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0, symbol="BTCUSDT"),
        _fill("s1", "buy", 1.0, 100.0, 10, symbol="BTCUSDT"),
    ]
    applied = _report(
        rows, exchange=_snapshot(rows=[]), closed_entry_orders=set(), apply_overlay=True
    )

    stats = applied["strategies"]["s1"]
    assert stats["open_rounds"] == 0
    assert stats["fills_in_open_rounds"] == 0
    assert stats["fills_in_orphaned_rounds"] == 2
    assert applied["accounted"] is True
    # report mode and the plain report are unchanged: no new field, the fills stay in the open round
    plain = _report(rows)["strategies"]["s1"]
    report_mode = _report(rows, exchange=_snapshot(rows=[]), closed_entry_orders=set())[
        "strategies"
    ]["s1"]
    assert "fills_in_orphaned_rounds" not in report_mode
    assert report_mode["fills_in_open_rounds"] == plain["fills_in_open_rounds"] == 2


def test_a_lot_orphaned_to_within_the_tolerance_is_not_an_open_round():
    rows = [_fill("s1", "buy", 1.0, 100.0, 0, symbol="BTCUSDT")]
    applied = _report(
        rows,
        exchange=_snapshot(
            rows=[{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1e-12"}]
        ),
        closed_entry_orders=set(),
        apply_overlay=True,
    )

    stats = applied["strategies"]["s1"]
    assert stats["open_rounds"] == 0
    assert stats["oldest_open_round_opened_at"] is None
    assert stats["fills_in_orphaned_rounds"] == 1
    assert applied["accounted"] is True


def test_decimal_float_dust_closes_a_round():
    stats = _report(
        [
            _fill("s1", "buy", 0.1, 100.0, 0),
            _fill("s1", "buy", 0.2, 100.0, 1),
            _fill("s1", "sell", 0.3, 90.0, 2),
        ]
    )["strategies"]["s1"]

    assert stats["closed_rounds"] == 1
    assert stats["open_rounds"] == 0
    assert stats["losses"] == 1
    assert stats["realized_pnl_closed_rounds"] == pytest.approx(-3.0)


def test_decimal_float_dust_closes_a_split_exit_round():
    stats = _report(
        [
            _fill("s1", "buy", 0.3, 100.0, 0),
            _fill("s1", "sell", 0.1, 90.0, 1),
            _fill("s1", "sell", 0.2, 90.0, 2),
        ]
    )["strategies"]["s1"]

    assert stats["closed_rounds"] == 1
    assert stats["open_rounds"] == 0
    assert stats["losses"] == 1
    assert stats["realized_pnl_closed_rounds"] == pytest.approx(-3.0)


def test_large_quantity_dust_closes_a_round():
    stats = _report(
        [
            _fill("s1", "buy", 50_000_000.1, 100.0, 0),
            _fill("s1", "buy", 0.2, 100.0, 1),
            _fill("s1", "sell", 50_000_000.3, 90.0, 2),
        ]
    )["strategies"]["s1"]

    assert stats["closed_rounds"] == 1
    assert stats["open_rounds"] == 0


def test_real_hedge_remainder_stays_open():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0, position_side="LONG"),
        _fill(
            "s1",
            "sell",
            0.99999999,
            90.0,
            1,
            position_side="LONG",
        ),
    ]
    book = RoundBook()
    for row in rows:
        book.apply(row)
    stats = _report(rows)["strategies"]["s1"]

    assert stats["closed_rounds"] == 0
    assert stats["open_rounds"] == 1
    open_lots = book.open_lots("s1")
    assert len(open_lots) == 1
    assert open_lots[0][:2] == ("ETHUSDT", "LONG")
    assert open_lots[0][2].qty == pytest.approx(1e-8)


def test_integer_quantities_are_unchanged_when_overlay_is_off_or_report_only():
    rows = [
        _fill("s1", "buy", 2, 100, 0, symbol="BTCUSDT"),
        _fill("s1", "sell", 1, 110, 1, symbol="BTCUSDT"),
        _fill("s2", "buy", 2, 100, 0, symbol="ETHUSDT", position_side="LONG"),
        _fill("s2", "sell", 1, 110, 1, symbol="ETHUSDT", position_side="LONG"),
    ]
    plain = _report(rows)
    report_mode = _report(rows, exchange=_snapshot(rows=[]), closed_entry_orders=set())
    for result in (plain, report_mode):
        assert _accounting_projection(result) == INTEGER_FLOAT_BOOK_GOLDEN


def _leg_oracle(rows):
    lots = []
    realized = Decimal("0")
    fills = 0
    closed = []
    for row in rows:
        quantity = Decimal(str(row["fill_qty"]))
        if row["side"] == "buy":
            fills += 1
            lots.append([quantity, Decimal(str(row["fill_price"]))])
            continue
        if not lots:
            continue
        fills += 1
        remaining = quantity
        while remaining > 0 and lots:
            lot_quantity, lot_price = lots[0]
            take = min(lot_quantity, remaining)
            realized += (Decimal(str(row["fill_price"])) - lot_price) * take
            lot_quantity -= take
            remaining -= take
            if lot_quantity <= 0:
                lots.pop(0)
            else:
                lots[0][0] = lot_quantity
        if not lots and fills:
            closed.append((realized, fills))
            realized = Decimal("0")
            fills = 0
    return closed


@pytest.mark.parametrize("seed", range(20))
def test_hedge_fifo_fuzz_matches_the_independent_leg_model(seed):
    rng = random.Random(seed)
    rows = [
        _fill(
            "s1",
            rng.choice(["buy", "sell"]),
            rng.choice([0.1, 0.2, 0.3, 0.4]),
            rng.choice([90.0, 100.0, 110.0]),
            index,
            symbol="BTCUSDT",
            position_side="LONG",
        )
        for index in range(100)
    ]
    book = RoundBook()
    for row in rows:
        book.apply(row)
    expected = _leg_oracle(rows)

    assert len(book.closed) == len(expected)
    for actual, (realized, fills) in zip(book.closed, expected, strict=True):
        assert actual.realized == pytest.approx(float(realized))
        assert actual.fills == fills


# ----------------------------------------------------------------------------------------------
# dm#603 F1: the closed entry order ids come from the LIVE Mongo position stores too
# ----------------------------------------------------------------------------------------------
async def _live_repo(positions=(), strategy_positions=()) -> Any:
    """A repository over in-memory position stores that run the real aggregation."""
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    db: Any = AsyncMongoMockClient()["live"]
    stores = {"positions": positions, "strategy_positions": strategy_positions}

    for name, rows in stores.items():
        if rows:
            await db[name].insert_many([dict(row) for row in rows])
    mongodb: Any = SimpleNamespace(db=db)
    return LedgerRepository(None, mongodb)


@pytest.mark.asyncio
async def test_live_closed_entry_order_ids_read_both_mongo_position_stores():
    from data_manager.db.repositories.ledger_repository import (
        EXTERNAL_CLOSE_POSITION_STATUSES,
    )

    ghost = {"status": "closed_externally"}
    repo = await _live_repo(
        positions=[
            {**ghost, "entry_order_id": "p1"},
            {"status": "reconciled_to_exchange", "entry_order_id": 42},
            {"status": "closed", "entry_order_id": "real-exit"},
        ],
        strategy_positions=[
            {**ghost, "entry_order_id": "sp1"},
            {**ghost, "entry_order_id": None},
            ghost,
        ],
    )
    assert await repo.live_closed_entry_order_ids() == {"p1", "42", "sp1"}
    assert EXTERNAL_CLOSE_POSITION_STATUSES == (
        "closed_externally",
        "reconciled_to_exchange",
    )


@pytest.mark.asyncio
async def test_live_closed_entry_order_ids_keep_every_id_across_chunks_1159():
    from data_manager.db.repositories.ledger_repository import (
        LIVE_CLOSED_ENTRY_ORDER_IDS_CHUNK_SIZE,
    )

    expected = {
        f"id-{n}" for n in range(2 * LIVE_CLOSED_ENTRY_ORDER_IDS_CHUNK_SIZE + 1)
    }
    repo = await _live_repo(
        positions=[
            {"status": "closed_externally", "entry_order_id": i} for i in expected
        ]
    )
    assert await repo.live_closed_entry_order_ids() == expected


@pytest.mark.asyncio
async def test_live_closed_entry_order_ids_keep_an_id_with_a_newline_1159():
    ghost = {"status": "closed_externally"}
    repo = await _live_repo(
        positions=[
            {**ghost, "entry_order_id": "a\nb"},
            {**ghost, "entry_order_id": "c"},
            {**ghost, "entry_order_id": None},
            ghost,
        ]
    )
    assert await repo.live_closed_entry_order_ids() == {"a\nb", "c"}


@pytest.mark.asyncio
async def test_live_closed_entry_order_ids_survive_a_refused_packed_result_1159():
    """The server refuses a packed result above 16 MB; the plain read has no such limit."""
    repo = await _live_repo(
        positions=[{"status": "closed_externally", "entry_order_id": "p1"}],
        strategy_positions=[
            {"status": "reconciled_to_exchange", "entry_order_id": 42},
            {"status": "closed", "entry_order_id": "real-exit"},
        ],
    )
    stores = repo.mongodb.db

    class Cursor:
        async def to_list(self, length=None):
            raise OperationFailure("BSONObj size is invalid", 10334)

    repo.mongodb = SimpleNamespace(
        db={
            name: SimpleNamespace(
                aggregate=lambda pipeline: Cursor(), find=stores[name].find
            )
            for name in ("positions", "strategy_positions")
        }
    )
    assert await repo.live_closed_entry_order_ids() == {"p1", "42"}


@pytest.mark.asyncio
async def test_live_closed_entry_order_ids_leave_no_read_running_after_a_failure_1159():
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    finished = []

    class Cursor:
        def __init__(self, fails):
            self.fails = fails

        async def to_list(self, length=None):
            if self.fails:
                raise NetworkTimeout("live read timed out")
            await asyncio.sleep(0.02)
            finished.append(True)
            return []

    def store(fails):
        return SimpleNamespace(aggregate=lambda pipeline: Cursor(fails))

    mongodb: Any = SimpleNamespace(
        db={"positions": store(True), "strategy_positions": store(False)}
    )
    repo = LedgerRepository(None, mongodb)
    with pytest.raises(NetworkTimeout):
        await repo.live_closed_entry_order_ids()
    assert len(finished) == 2


@pytest.mark.asyncio
async def test_live_closed_entry_order_ids_start_all_status_reads_together_1159():
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    queries = []
    all_started = asyncio.Event()

    class Cursor:
        async def to_list(self, length=None):
            await all_started.wait()
            return []

    class Collection:
        def aggregate(self, pipeline):
            queries.append(pipeline[0]["$match"])
            return self._cursor()

        def _cursor(self):
            if len(queries) == 4:
                all_started.set()
            return Cursor()

    repo = LedgerRepository(
        None,
        SimpleNamespace(
            db={"positions": Collection(), "strategy_positions": Collection()}
        ),
    )
    # A sequential loop never starts the second read, so the first one never returns.
    assert await asyncio.wait_for(repo.live_closed_entry_order_ids(), 1) == set()
    # One flat equality per status, never a $in (#955).
    assert [query["status"] for query in queries] == [
        "closed_externally",
        "reconciled_to_exchange",
    ] * 2


@pytest.mark.asyncio
async def test_live_closed_entry_order_ids_reject_an_unbounded_result():
    from data_manager.db.repositories.ledger_repository import (
        LIVE_CLOSED_ENTRY_ORDER_IDS_LIMIT,
        LedgerRepository,
    )

    class Cursor:
        async def to_list(self, length=None):
            count = LIVE_CLOSED_ENTRY_ORDER_IDS_LIMIT + 1
            return [{"count": count, "chunks": ["a\n" * count]}]

    collection = SimpleNamespace(aggregate=lambda pipeline: Cursor())
    repo = LedgerRepository(
        None,
        SimpleNamespace(db={"positions": collection, "strategy_positions": collection}),
    )
    with pytest.raises(RuntimeError, match="exceeded"):
        await repo.live_closed_entry_order_ids()


@pytest.mark.asyncio
async def test_live_closed_ids_drop_real_exits_but_keep_ghost_and_reconciler_closes():
    repo = await _live_repo(
        positions=[
            {"entry_order_id": "real-exit", "status": "closed"},
            {"entry_order_id": "ghost", "status": "closed_externally"},
            {"entry_order_id": "reconciled", "status": "reconciled_to_exchange"},
        ]
    )
    assert await repo.live_closed_entry_order_ids() == {"ghost", "reconciled"}


@pytest.mark.asyncio
async def test_live_closed_entry_order_ids_fail_loudly_without_mongo():
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    with pytest.raises(RuntimeError, match="MongoDB is not available"):
        await LedgerRepository(None, None).live_closed_entry_order_ids()


def _overlay_route_case(monkeypatch, *, historic, live):
    """/analysis/rounds with one entry fill and an exchange snapshot that holds nothing of it."""
    import data_manager.api.app as api_module
    import data_manager.db.repositories.ledger_repository as ledger_module

    rows = [_fill("s1", "buy", 1.0, 100.0, 0, symbol="BTCUSDT", order_id="entry")]
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.to_list = AsyncMock(return_value=rows)
    collection = MagicMock()
    collection.find.return_value = cursor
    seen = {}

    class FakeRepository:
        def __init__(self, mysql, mongodb):
            seen["mongodb"] = mongodb

        def round_overlay_snapshot(self):
            return {"as_of_ms": int(datetime.now(UTC).timestamp() * 1000), "rows": []}

        def closed_entry_order_ids(self):
            return set(historic)

        async def live_closed_entry_order_ids(self):
            if isinstance(live, Exception):
                raise live
            return set(live)

    monkeypatch.setattr(ledger_module, "LedgerRepository", FakeRepository)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mongodb = SimpleNamespace(db={"execution_events": collection})
    api_module.db_manager = SimpleNamespace(
        mongodb_adapter=mongodb, mysql_adapter=object()
    )
    return api_module, seen, mongodb


@pytest.mark.asyncio
async def test_rounds_read_timeout_returns_partial_report(monkeypatch):
    import data_manager.api.app as api_module
    import data_manager.api.routes.analysis as analysis_route

    class TimeoutCollection:
        def find(self, query, projection=None):
            assert query["timestamp"]["$gte"] < query["timestamp"]["$lte"]
            assert projection["payload"] == 1
            raise NetworkTimeout("read timed out")

    mongodb = SimpleNamespace(db={"execution_events": TimeoutCollection()})
    api_module.db_manager = SimpleNamespace(mongodb_adapter=mongodb)
    monkeypatch.setattr(analysis_route, "_round_overlay_mode", lambda: "off")
    try:
        report = await analysis_route.get_closed_rounds(
            strategy_id="order_flow_imbalance", window_days=90.0
        )
    finally:
        api_module.db_manager = None

    assert report["status"] == "partial"
    assert report["metadata"]["covered_window"]["start"]
    assert report["metadata"]["covered_window"]["end"]


@pytest.mark.asyncio
async def test_an_entry_closed_only_in_the_live_store_is_ledger_closed_not_an_orphan(
    monkeypatch,
):
    from data_manager.api.routes.analysis import get_closed_rounds

    api_module, seen, mongodb = _overlay_route_case(
        monkeypatch, historic=[], live=["entry"]
    )
    try:
        report = await get_closed_rounds(strategy_id=None, window_days=30.0)
    finally:
        api_module.db_manager = None
    stats = report["strategies"]["s1"]
    assert stats["orphaned_lots"] == 0
    assert stats["ledger_closed_rounds"] == 1
    assert seen["mongodb"] is mongodb  # the repository is given the live store


@pytest.mark.asyncio
async def test_an_entry_closed_only_in_the_historic_tables_stays_ledger_closed(
    monkeypatch,
):
    from data_manager.api.routes.analysis import get_closed_rounds

    api_module, _, _ = _overlay_route_case(monkeypatch, historic=["entry"], live=[])
    try:
        report = await get_closed_rounds(strategy_id=None, window_days=30.0)
    finally:
        api_module.db_manager = None
    assert report["strategies"]["s1"]["ledger_closed_rounds"] == 1
    assert report["strategies"]["s1"]["orphaned_lots"] == 0


@pytest.mark.asyncio
async def test_an_entry_closed_nowhere_is_still_an_orphan(monkeypatch):
    from data_manager.api.routes.analysis import get_closed_rounds

    api_module, _, _ = _overlay_route_case(
        monkeypatch, historic=["other"], live=["another"]
    )
    try:
        report = await get_closed_rounds(strategy_id=None, window_days=30.0)
    finally:
        api_module.db_manager = None
    assert report["strategies"]["s1"]["orphaned_lots"] == 1
    assert report["strategies"]["s1"]["ledger_closed_rounds"] == 0


@pytest.mark.asyncio
async def test_an_unreadable_live_store_leaves_the_overlay_off_instead_of_false_orphans(
    monkeypatch,
):
    from data_manager.api.routes.analysis import get_closed_rounds

    # The entry is closed ONLY in the live store, the live read fails and the exchange is flat: the lot must not be
    # classified as orphaned (the overlay is skipped, the report is partial).
    api_module, _, _ = _overlay_route_case(
        monkeypatch, historic=[], live=RuntimeError("mongo down")
    )
    try:
        report = await get_closed_rounds(strategy_id=None, window_days=30.0)
    finally:
        api_module.db_manager = None
    assert report["orphan_overlay"] == "partial"
    assert report["status"] == "partial"
    assert report["strategies"]["s1"].get("orphaned_lots", 0) == 0


def _ms(at):
    return int(at.timestamp() * 1000)


def _position_row(symbol="ETHUSDT", leg="LONG", quantity=0.0, mark=110.0):
    return {
        "symbol": symbol,
        "position_side": leg,
        "quantity": quantity,
        "mark_price": mark,
    }


def _history(rows, cut_over=T0, at=T0 + timedelta(minutes=5)):
    return {
        "cut_over_ms": _ms(cut_over),
        "snapshots": [{"as_of_ms": _ms(at), "rows": rows}],
    }


def test_a_post_cut_over_round_closes_synthetically_at_the_mark():
    rows = [_fill("s", "buy", 1.0, 100.0, 1, position_side="LONG")]
    report = _report(rows, exchange_history=_history([_position_row()]))
    strategy = report["strategies"]["s"]
    assert strategy["closed_rounds"] == 1
    assert strategy["synthetic_rounds"] == 1
    assert strategy["realized_pnl_closed_rounds"] == pytest.approx(10.0)
    assert strategy["fills_in_excluded_pre_history_rounds"] == 0
    assert report["accounted"] is True


def test_a_pre_cut_over_round_is_excluded_not_counted():
    rows = [_fill("s", "buy", 1.0, 100.0, -10, position_side="LONG")]
    report = _report(rows, exchange_history=_history([_position_row()]))
    strategy = report["strategies"]["s"]
    assert strategy["closed_rounds"] == 0
    assert strategy["synthetic_rounds"] == 0
    assert strategy["excluded_pre_history_rounds"] == 1
    assert strategy["excluded_pre_history_lots"] == 1
    assert strategy["fills_in_excluded_pre_history_rounds"] == 2
    assert strategy["realized_pnl_closed_rounds"] == 0
    assert report["accounted"] is True


def test_the_excess_closes_the_oldest_lots_first_across_strategies():
    rows = [
        _fill("old", "buy", 1.0, 100.0, 1, position_side="LONG"),
        _fill("new", "buy", 1.0, 100.0, 2, position_side="LONG"),
    ]
    history = _history([_position_row(quantity=1.0)])
    report = _report(rows, exchange_history=history)
    assert report["strategies"]["old"]["closed_rounds"] == 1
    assert report["strategies"]["old"]["synthetic_rounds"] == 1
    assert report["strategies"]["new"]["closed_rounds"] == 0
    assert report["accounted"] is True


def test_no_exchange_history_leaves_the_book_untouched():
    rows = [_fill("s", "buy", 1.0, 100.0, 1, position_side="LONG")]
    report = _report(rows, exchange_history={"cut_over_ms": None, "snapshots": []})
    assert report["strategies"]["s"]["closed_rounds"] == 0
    assert report["strategies"]["s"]["synthetic_rounds"] == 0
    assert report["accounted"] is True


def test_a_symbol_the_exchange_stops_reporting_closes_at_the_last_seen_mark():
    rows = [_fill("s", "buy", 1.0, 100.0, 1, position_side="LONG")]
    history = {
        "cut_over_ms": _ms(T0),
        "snapshots": [
            {
                "as_of_ms": _ms(T0 + timedelta(minutes=5)),
                "rows": [_position_row(mark=120.0)],
            },
            {"as_of_ms": _ms(T0 + timedelta(minutes=10)), "rows": []},
        ],
    }
    report = _report(rows, exchange_history=history)
    strategy = report["strategies"]["s"]
    assert strategy["closed_rounds"] == 1
    assert strategy["synthetic_rounds"] == 1
    assert strategy["realized_pnl_closed_rounds"] == pytest.approx(20.0)
    assert report["accounted"] is True


def test_a_real_replayable_exit_wins_over_a_later_snapshot_decrease():
    rows = [
        _fill("s", "buy", 1.0, 100.0, 1, position_side="LONG"),
        _fill("s", "sell", 1.0, 105.0, 2, position_side="LONG"),
    ]
    history = {
        "cut_over_ms": _ms(T0),
        "snapshots": [
            {
                "as_of_ms": _ms(T0 + timedelta(minutes=5)),
                "rows": [_position_row(quantity=1.0)],
            },
            {"as_of_ms": _ms(T0 + timedelta(minutes=10)), "rows": []},
        ],
    }
    report = _report(rows, exchange_history=history)
    assert report["strategies"]["s"]["synthetic_rounds"] == 0
    assert report["strategies"]["s"]["realized_pnl_closed_rounds"] == pytest.approx(5.0)
    assert report["accounted"] is True


def test_synthetic_exit_closes_the_short_residual_after_a_netted_flip():
    rows = [
        _fill("s", "buy", 1.0, 100.0, 1),
        _fill("s", "sell", 2.0, 110.0, 2),
    ]
    history = {
        "cut_over_ms": _ms(T0),
        "snapshots": [
            {
                "as_of_ms": _ms(T0 + timedelta(minutes=5)),
                "rows": [
                    {
                        "symbol": "ETHUSDT",
                        "position_side": "SHORT",
                        "quantity": -1.0,
                        "mark_price": 105.0,
                    }
                ],
            },
            {"as_of_ms": _ms(T0 + timedelta(minutes=10)), "rows": []},
        ],
    }
    book = replay_book(rows, exchange_history=history)
    assert book.closed
    assert [round.synthetic for round in book.closed] == [False, True]
    assert book.closed[-1].realized == pytest.approx(5.0)
    assert book.report(now=T0 + timedelta(days=1))["accounted"] is True


def test_round_exchange_history_groups_the_series_and_finds_the_cut_over():
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def mappings(self):
            return self

        def first(self):
            return self.rows[0] if self.rows else None

        def all(self):
            return self.rows

    repo = LedgerRepository(object(), None)

    calls = []

    def run(statement, _params=None):
        calls.append(statement)
        return Result(
            [
                {"row_kind": "snapshot", "as_of_ms": 1_000},
                {"row_kind": "snapshot", "as_of_ms": 2_000},
                {"row_kind": "snapshot", "as_of_ms": 3_000},
                {
                    "row_kind": "position",
                    "as_of_ms": 1_000,
                    "symbol": "BTCUSDT",
                    "position_side": "LONG",
                    "quantity": "1",
                    "mark_price": "100",
                },
                {
                    "row_kind": "position",
                    "as_of_ms": 2_000,
                    "symbol": "BTCUSDT",
                    "position_side": "LONG",
                    "quantity": "0",
                    "mark_price": "110",
                },
            ]
        )

    repo._run = run
    history = repo.round_exchange_history()
    assert len(calls) == 1
    assert history["cut_over_ms"] == 1_000
    assert [s["as_of_ms"] for s in history["snapshots"]] == [1_000, 2_000, 3_000]
    assert history["snapshots"][1]["rows"][0]["mark_price"] == "110"

    from data_manager.db.repositories import ledger_repository

    ledger_repository._EXCHANGE_HISTORY_CHECKPOINTS.clear()  # a cold read loads the whole series
    version, combined_history = repo.round_exchange_history_with_version()
    assert len(calls) == 2
    assert version == (1_000, 3_000, 3)
    assert combined_history == history


def test_round_exchange_history_keeps_an_empty_snapshot_timestamp():
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def mappings(self):
            return self

        def first(self):
            return self.rows[0] if self.rows else None

        def all(self):
            return self.rows

    repo = LedgerRepository(object(), None)

    def run(statement, _params=None):
        return Result(
            [
                {"row_kind": "snapshot", "as_of_ms": 1_000},
                {"row_kind": "snapshot", "as_of_ms": 2_000},
                {
                    "row_kind": "position",
                    "as_of_ms": 1_000,
                    "symbol": "BTCUSDT",
                    "position_side": "LONG",
                    "quantity": "1",
                    "mark_price": "100",
                },
            ]
        )

    repo._run = run
    history = repo.round_exchange_history()
    assert history["snapshots"][1] == {"as_of_ms": 2_000, "rows": []}


def test_round_exchange_history_without_snapshots_is_empty():
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def mappings(self):
            return self

        def first(self):
            return self.rows[0] if self.rows else None

        def all(self):
            return self.rows

    repo = LedgerRepository(object(), None)
    calls = []

    def run(statement, _params=None):
        calls.append(statement)
        return Result([])

    repo._run = run
    assert repo.round_exchange_history() == {"cut_over_ms": None, "snapshots": []}
    assert len(calls) == 1


def test_fuzz_synthetic_exits_always_leave_the_book_accounted():
    """An independent model over random fills and snapshots (petrosa-data-manager#603).

    Whatever the sequence of entries, exits, partial lots and exchange quantity drops, the one canonical
    replay must still account for every fill: closed + open + orphaned + excluded == attributed.
    """
    rng = random.Random(603)
    for _ in range(80):
        rows = []
        minute = 0
        for _ in range(rng.randint(1, 8)):
            minute += rng.randint(1, 3)
            rows.append(
                _fill(
                    "s",
                    rng.choice(["buy", "sell"]),
                    rng.randint(1, 3),
                    100.0 + rng.random(),
                    minute,
                    position_side="LONG",
                )
            )
        snapshots = [
            {
                "as_of_ms": _ms(T0 + timedelta(minutes=100 + step)),
                "rows": [
                    {
                        "symbol": "ETHUSDT",
                        "position_side": "LONG",
                        "quantity": rng.choice([0, 1, 2, 3]),
                        "mark_price": 105.0,
                    }
                ],
            }
            for step in range(rng.randint(1, 3))
        ]
        history = {
            "cut_over_ms": _ms(T0 - timedelta(minutes=1)),
            "snapshots": snapshots,
        }
        report = _report(rows, exchange_history=history)
        assert report["accounted"] is True


def test_independent_fifo_model_matches_monotonic_snapshot_exits():
    rng = random.Random(603_2)
    for _ in range(40):
        rows = []
        total = 0
        for index in range(rng.randint(1, 6)):
            quantity = rng.randint(1, 3)
            total += quantity
            rows.append(
                _fill(
                    "s", "buy", quantity, 100.0 + index, index + 1, position_side="LONG"
                )
            )
        first = rng.randint(0, total)
        second = rng.randint(0, first)
        history = {
            "cut_over_ms": _ms(T0),
            "snapshots": [
                {
                    "as_of_ms": _ms(T0 + timedelta(minutes=10)),
                    "rows": [_position_row(quantity=first)],
                },
                {
                    "as_of_ms": _ms(T0 + timedelta(minutes=20)),
                    "rows": [_position_row(quantity=second)],
                },
            ],
        }
        book = replay_book(rows, exchange_history=history)
        expected = total - second
        actual = sum(
            _number(row.get("fill_qty")) or 0.0
            for row in build_synthetic_exits(rows, history)
        )
        assert actual == pytest.approx(expected)
        assert book.report(now=T0 + timedelta(days=1))["accounted"] is True


@pytest.mark.asyncio
async def test_live_closed_entry_order_ids_limit_counts_rows_across_statuses(
    monkeypatch,
):
    """#955: the status reads share one row cap, so splitting by status cannot lift it."""
    from data_manager.db.repositories import ledger_repository

    monkeypatch.setattr(ledger_repository, "LIVE_CLOSED_ENTRY_ORDER_IDS_LIMIT", 3)
    repo = await _live_repo(
        positions=[
            {"status": "closed_externally", "entry_order_id": "a"},
            {"status": "closed_externally", "entry_order_id": "b"},
            {"status": "reconciled_to_exchange", "entry_order_id": "c"},
            {"status": "reconciled_to_exchange", "entry_order_id": "d"},
        ]
    )
    with pytest.raises(RuntimeError, match="exceeded 3 rows"):
        await repo.live_closed_entry_order_ids()
    # The server stops at the limit too: it never collects more than it was asked for.
    pipeline = ledger_repository._live_closed_ids_pipeline("closed_externally", 1)
    [result] = await repo.mongodb.db["positions"].aggregate(pipeline).to_list(length=1)
    assert result["count"] == 1


def test_round_rows_carry_the_known_values_of_a_hedge_mode_round():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0, position_side="LONG"),
        _fill("s1", "buy", 3.0, 104.0, 10, position_side="LONG"),  # add-on
        _fill("s1", "sell", 4.0, 110.0, 90, position_side="LONG", close_reason="tp"),
        _fill("s2", "buy", 1.0, 1.0, 5),
    ]

    report = _report(rows, round_rows_for="s1")

    assert report["round_rows"] == [
        {
            "entry_time": (T0).isoformat(),
            "exit_time": (T0 + timedelta(minutes=90)).isoformat(),
            "symbol": "ETHUSDT",
            "side": "LONG",
            "quantity": 4.0,
            "entry_price": 103.0,  # (1x100 + 3x104) / 4
            "exit_price": 110.0,
            "close_reason": "tp",
            "pnl": 28.0,  # (110-100) + 3 x (110-104)
        }
    ]
    assert "round_rows_truncated" not in report


def test_round_rows_of_netted_fills_infer_the_side_and_a_flip_starts_a_short():
    rows = [
        _fill("s1", "sell", 2.0, 50.0, 0),
        _fill("s1", "buy", 3.0, 40.0, 10),  # closes the short, flips to a long of 1
        _fill("s1", "sell", 1.0, 45.0, 20),
    ]

    short, long = sorted(
        _report(rows, round_rows_for="s1")["round_rows"], key=lambda r: r["entry_time"]
    )

    assert (short["side"], short["quantity"], short["entry_price"]) == (
        "SHORT",
        2.0,
        50.0,
    )
    assert (short["exit_price"], short["pnl"], short["close_reason"]) == (
        40.0,
        20.0,
        None,
    )
    assert (long["side"], long["quantity"], long["entry_price"]) == ("LONG", 1.0, 40.0)
    assert (long["exit_price"], long["pnl"]) == (45.0, 5.0)


def test_round_rows_are_newest_exit_first_and_capped(monkeypatch):
    monkeypatch.setattr("data_manager.services.round_book.ROUND_ROWS_CAP", 2)
    rows = []
    for index in range(3):
        rows.append(_fill("s1", "buy", 1.0, 100.0, index * 10, position_side="LONG"))
        rows.append(
            _fill("s1", "sell", 1.0, 101.0, index * 10 + 5, position_side="LONG")
        )

    report = _report(rows, round_rows_for="s1")

    assert [r["exit_time"] for r in report["round_rows"]] == [
        (T0 + timedelta(minutes=25)).isoformat(),
        (T0 + timedelta(minutes=15)).isoformat(),
    ]
    assert report["round_rows_truncated"] is True
    assert report["strategies"]["s1"]["closed_rounds"] == 3


def test_a_report_without_a_strategy_keeps_its_keys():
    rows = [_fill("s1", "buy", 1.0, 100.0, 0), _fill("s1", "sell", 1.0, 101.0, 5)]

    plain = _report(rows)
    asked = _report(rows, round_rows_for="s1")

    assert "round_rows" not in plain and "round_rows_truncated" not in plain
    assert set(asked) - set(plain) == {"round_rows"}
    assert {k: v for k, v in asked.items() if k != "round_rows"} == plain
    assert _report(rows, round_rows_for="nobody")["round_rows"] == []


def test_round_rows_exactly_at_the_cap_are_not_truncated(monkeypatch):
    monkeypatch.setattr("data_manager.services.round_book.ROUND_ROWS_CAP", 1)
    rows = [_fill("s1", "buy", 1.0, 100.0, 0), _fill("s1", "sell", 1.0, 101.0, 5)]

    report = _report(rows, round_rows_for="s1")

    assert len(report["round_rows"]) == 1
    assert "round_rows_truncated" not in report


def test_a_long_flipped_to_a_short_and_a_synthetic_exit_are_named():
    rows = [
        _fill("s1", "buy", 1.0, 100.0, 0),
        _fill("s1", "sell", 2.0, 101.0, 10),  # closes the long, opens a short of 1
        _fill("s1", "buy", 1.0, 99.0, 20, synthetic=True),
    ]

    first, second = sorted(
        _report(rows, round_rows_for="s1")["round_rows"], key=lambda r: r["entry_time"]
    )

    assert (first["side"], first["close_reason"]) == ("LONG", None)
    assert (second["side"], second["close_reason"], second["pnl"]) == (
        "SHORT",
        "synthetic_exit",
        2.0,
    )
