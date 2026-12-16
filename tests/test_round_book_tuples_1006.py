"""The RoundBook keeps its fill log as untracked plain tuples (petrosa-data-manager#1006)."""

import gc
import json
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from data_manager.services.round_book import (
    LOG_FEE,
    LOG_IS_ENTRY,
    LOG_REALIZED,
    LOG_WHEN,
    RoundBook,
)
from data_manager.services.scorecard import in_period, score_rounds
from data_manager.services.scorecard_ledger import period_ledger

GOLDEN = Path(__file__).parent / "fixtures" / "round_book_ledger_1006.json"


def seeded_rows(count=400, seed=1006):
    rng = random.Random(seed)
    start = datetime(2026, 10, 1, tzinfo=UTC)
    rows = []
    for i in range(count):
        strategy = rng.choice(["A", "B", "C"])
        row = {
            "event_type": "filled",
            "strategy_id": strategy,
            "symbol": rng.choice(["BTCUSDT", "ETHUSDT"]),
            "side": "buy" if i % 2 == 0 else "sell",
            "fill_qty": rng.choice([1, 2]),
            "fill_price": 100 + rng.randint(-5, 5),
            "fill_time": start + timedelta(minutes=7 * i),
        }
        if rng.random() < 0.9:
            row.update(
                fee=str(rng.choice(["0.1", "0.25", "0.5"])),
                fee_asset="USDT",
                fee_status="known",
            )
        if rng.random() < 0.7:
            row["pnl"] = rng.randint(-3, 5)
        rows.append(row)
    return rows


def build_book():
    book = RoundBook()
    for row in sorted(seeded_rows(), key=lambda r: r["fill_time"]):
        book.apply(row)
    return book


def ledger_json(book):
    scored = score_rounds(book.closed)
    start = datetime(2026, 10, 1, 12, tzinfo=UTC)
    end = datetime(2026, 10, 2, 12, tzinfo=UTC)
    ledger = period_ledger(
        closed=scored,
        selected=in_period(scored, start, end),
        open_rounds=book.open_cycles(),
        unattributed=book.unattributed_fills,
        start=start,
        end=end,
        funding_income={("BTCUSDT", date(2026, 10, 1)): Decimal("-0.3")},
        allocation=None,
    )
    return json.dumps(ledger, sort_keys=True, default=str, indent=1)


def test_ledger_output_is_identical_to_the_pre_tuple_output():
    book = build_book()
    assert len(book.closed) > 10
    assert ledger_json(book) + "\n" == GOLDEN.read_text()


def test_the_log_holds_untracked_plain_tuples():
    book = build_book()
    entries = [e for r in book.closed for e in r.log]
    entries += [e for o in book.open_cycles() for e in o.log]
    gc.collect()  # a tuple of atoms is untracked at its first collection
    assert len(entries) > 100
    assert all(type(e) is tuple for e in entries)
    assert not any(gc.is_tracked(e) for e in entries)


def test_entries_are_read_by_index():
    book = RoundBook()
    book.apply(_fill("buy", 100, 0, 0.5))
    book.apply(_fill("sell", 110, 1, 0.5, pnl=10))
    (closed,) = book.closed
    assert [e[LOG_IS_ENTRY] for e in closed.log] == [True, False]
    assert [e[LOG_REALIZED] for e in closed.log] == [Decimal("0"), Decimal("10")]
    assert [e[LOG_FEE] for e in closed.log] == [Decimal("0.5")] * 2
    assert closed.log[0][LOG_WHEN] < closed.log[1][LOG_WHEN]


def _fill(side, price, minute, fee, pnl=None):
    row = {
        "event_type": "filled",
        "strategy_id": "A",
        "symbol": "BTCUSDT",
        "side": side,
        "fill_qty": 1,
        "fill_price": price,
        "fill_time": datetime(2026, 10, 1, 10, minute, tzinfo=UTC),
        "fee": str(fee),
        "fee_asset": "USDT",
        "fee_status": "known",
    }
    if pnl is not None:
        row["pnl"] = pnl
    return row
