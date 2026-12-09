"""petrosa-data-manager#1006: the exchange history read splices new snapshots onto a checkpoint.

Every case compares the repository result with the previous single-read implementation on a real (SQLite)
snapshot series, so a change of the returned history shows up.
"""

from __future__ import annotations

import random
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from data_manager.db.repositories import ledger_repository
from data_manager.db.repositories.ledger_repository import LedgerRepository


@pytest.fixture(autouse=True)
def _clean_checkpoints():
    ledger_repository._EXCHANGE_HISTORY_CHECKPOINTS.clear()
    yield
    ledger_repository._EXCHANGE_HISTORY_CHECKPOINTS.clear()


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE ledger_exchange_positions_snapshot ("
                "as_of_ms BIGINT NOT NULL PRIMARY KEY, position_count INT NOT NULL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE ledger_exchange_positions ("
                "as_of_ms BIGINT NOT NULL, symbol TEXT NOT NULL, position_side TEXT NOT NULL, "
                "quantity TEXT NOT NULL, mark_price TEXT NOT NULL, "
                "PRIMARY KEY (as_of_ms, symbol, position_side))"
            )
        )
    mysql = SimpleNamespace(_ensure_connected=lambda: engine)
    return engine, mysql


def _add(engine, as_of_ms, symbols, *, stored=None):
    """Insert a snapshot whose ``position_count`` is len(symbols) and store ``stored`` of its positions."""
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO ledger_exchange_positions_snapshot VALUES (:t, :n)"),
            {"t": as_of_ms, "n": len(symbols)},
        )
    _add_positions(engine, as_of_ms, symbols[:stored])


def _add_positions(engine, as_of_ms, symbols):
    with engine.begin() as conn:
        for symbol in symbols:
            conn.execute(
                text(
                    "INSERT INTO ledger_exchange_positions "
                    "VALUES (:t, :s, 'LONG', :q, :m)"
                ),
                {
                    "t": as_of_ms,
                    "s": symbol,
                    "q": f"{as_of_ms % 7}",
                    "m": f"{as_of_ms}",
                },
            )


def _legacy(repo):
    """The implementation before #1006: one unbounded read, grouped in several passes."""
    rows = (
        repo._run(
            "SELECT 'snapshot' AS row_kind, as_of_ms, NULL AS symbol, "
            "NULL AS position_side, NULL AS quantity, NULL AS mark_price "
            "FROM ledger_exchange_positions_snapshot "
            "UNION ALL "
            "SELECT 'position' AS row_kind, as_of_ms, symbol, position_side, "
            "quantity, mark_price FROM ledger_exchange_positions "
            "WHERE as_of_ms >= ("
            "SELECT MIN(as_of_ms) FROM ledger_exchange_positions_snapshot"
            ") ORDER BY as_of_ms"
        )
        .mappings()
        .all()
    )
    snapshot_rows = [row for row in rows if row["row_kind"] == "snapshot"]
    if not snapshot_rows:
        return (None, None, 0), {"cut_over_ms": None, "snapshots": []}
    cut_over_ms = min(int(row["as_of_ms"]) for row in snapshot_rows)
    times = [int(row["as_of_ms"]) for row in snapshot_rows]
    snapshots: dict[int, dict[str, Any]] = {
        t: {"as_of_ms": t, "rows": []} for t in times
    }
    for row in rows:
        if row["row_kind"] != "position":
            continue
        snapshots.setdefault(
            int(row["as_of_ms"]), {"as_of_ms": int(row["as_of_ms"]), "rows": []}
        )["rows"].append(
            {
                "symbol": row["symbol"],
                "position_side": row["position_side"],
                "quantity": row["quantity"],
                "mark_price": row["mark_price"],
            }
        )
    return (cut_over_ms, max(times), len(set(times))), {
        "cut_over_ms": cut_over_ms,
        "snapshots": [snapshots[key] for key in sorted(snapshots)],
    }


def _same(repo):
    version, history = repo.round_exchange_history_with_version()
    old_version, old_history = _legacy(repo)
    assert version == old_version
    assert history == old_history
    assert repo.round_exchange_history() == old_history
    return history


def test_cold_read_equals_the_legacy_read(db):
    engine, mysql = db
    for i in range(1, 30):
        _add(engine, i * 1000, ["BTCUSDT", "ETHUSDT"][: i % 3])
    history = _same(LedgerRepository(mysql, None))
    assert len(history["snapshots"]) == 29


def test_empty_series_is_empty(db):
    _, mysql = db
    repo = LedgerRepository(mysql, None)
    assert repo.round_exchange_history_with_version() == (
        (None, None, 0),
        {"cut_over_ms": None, "snapshots": []},
    )


def test_appended_snapshots_are_read_incrementally_and_equal_the_legacy_read(
    db, monkeypatch
):
    engine, mysql = db
    repo = LedgerRepository(mysql, None)
    rng = random.Random(1006)
    t = 0
    statements = []
    original = repo._run

    def spy(statement, params=None):
        statements.append((statement, params))
        return original(statement, params)

    monkeypatch.setattr(repo, "_run", spy)
    for _ in range(25):
        for _ in range(rng.randint(0, 4)):
            t += rng.randint(1, 60) * 1000
            _add(engine, t, rng.sample(["A", "B", "C", "D"], rng.randint(0, 4)))
        statements.clear()
        _same(repo)
    # After the first read, a read asks only for the tail, never for the whole series.
    assert any(params and "start" in params for _, params in statements)
    assert len(ledger_repository._EXCHANGE_HISTORY_CHECKPOINTS) == 1


def test_a_snapshot_still_being_written_is_completed_by_the_next_read(db):
    engine, mysql = db
    repo = LedgerRepository(mysql, None)
    _add(engine, 1000, ["A", "B"])
    _add(engine, 2000, ["A", "B", "C"], stored=1)  # writer has stored 1 of 3 so far
    _same(repo)
    _add(engine, 3000, ["A"])  # a newer snapshot lands while 2000 is still incomplete
    _same(repo)
    _add_positions(engine, 2000, ["B", "C"])
    _add(engine, 4000, ["A"])
    _same(repo)
    assert len(repo.round_exchange_history()["snapshots"][1]["rows"]) == 3


def test_a_backfilled_older_snapshot_forces_a_full_read(db):
    engine, mysql = db
    repo = LedgerRepository(mysql, None)
    _add(engine, 2000, ["A"])
    _add(engine, 3000, ["A"])
    _same(repo)
    _add(engine, 1000, ["B"])  # below the cut-over: the minimum moves
    assert _same(repo)["cut_over_ms"] == 1000
    _add(engine, 2500, ["B"])  # between old snapshots: the count no longer matches
    assert len(_same(repo)["snapshots"]) == 4


def test_a_deleted_snapshot_forces_a_full_read(db):
    engine, mysql = db
    repo = LedgerRepository(mysql, None)
    for t in (1000, 2000, 3000):
        _add(engine, t, ["A"])
    _same(repo)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM ledger_exchange_positions WHERE as_of_ms=2000"))
        conn.execute(
            text("DELETE FROM ledger_exchange_positions_snapshot WHERE as_of_ms=2000")
        )
    assert [s["as_of_ms"] for s in _same(repo)["snapshots"]] == [1000, 3000]


def test_the_checkpoint_is_dropped_after_the_refresh_interval(db, monkeypatch):
    engine, mysql = db
    repo = LedgerRepository(mysql, None)
    _add(engine, 1000, ["A"])
    _same(repo)
    # An in-place edit is invisible to an increment, but the periodic full read picks it up.
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE ledger_exchange_positions SET mark_price='9' WHERE as_of_ms=1000"
            )
        )
    monkeypatch.setattr(ledger_repository, "_EXCHANGE_HISTORY_FULL_REFRESH_SECONDS", -1)
    _same(repo)
    assert repo.round_exchange_history()["snapshots"][0]["rows"][0]["mark_price"] == "9"


def test_returned_history_is_not_changed_by_a_later_read(db):
    engine, mysql = db
    repo = LedgerRepository(mysql, None)
    _add(engine, 1000, ["A"])
    first = repo.round_exchange_history()
    _add(engine, 2000, ["A"])
    repo.round_exchange_history()
    assert [s["as_of_ms"] for s in first["snapshots"]] == [1000]


def test_position_times_without_a_snapshot_row_keep_the_legacy_version(db, caplog):
    engine, mysql = db
    repo = LedgerRepository(mysql, None)
    _add(engine, 1000, ["A"])
    _add(engine, 3000, ["A"])
    _add_positions(engine, 2000, ["B"])  # no snapshot row at 2000
    _same(repo)
    assert repo.round_exchange_history_with_version()[0] == (1000, 3000, 2)
    assert ledger_repository._EXCHANGE_HISTORY_CHECKPOINTS == {}
    assert "have no snapshot row" in caplog.text


def test_a_dead_incomplete_snapshot_stops_pinning_the_incremental_read(
    db, monkeypatch, caplog
):
    engine, mysql = db
    repo = LedgerRepository(mysql, None)
    grace = ledger_repository._EXCHANGE_HISTORY_INCOMPLETE_GRACE_MS
    _add(engine, 1000, ["A", "B", "C"], stored=1)  # the write died after 1 of 3
    _add(engine, 1000 + grace + 1, ["A"])
    _same(repo)
    starts = []
    original = repo._run

    def spy(statement, params=None):
        if params and "start" in params:
            starts.append(params["start"])
        return original(statement, params)

    monkeypatch.setattr(repo, "_run", spy)
    _add(engine, 2000 + grace, ["A"])
    _same(repo)
    assert starts and min(starts) > 1000
    assert "short of their position_count" in caplog.text
