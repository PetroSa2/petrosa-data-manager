import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import StaticPool

from data_manager.api.routes import ledger
from data_manager.db.repositories import ledger_repository


def daily_payload(**overrides):
    payload = {
        "day": "2026-09-30",
        "source_run_id": "run-1",
        "is_final": False,
        "row_count": 1,
        "rows": [
            {
                "asset": "USDT",
                "income_by_type": {
                    "TRANSFER": "-1.00000000",
                    "COMMISSION_REBATE": "0.50000000",
                },
            }
        ],
        "wallet_balance": "10.00000000",
        "balance_as_of_ms": 100,
        "income_after_day_end": {},
    }
    payload.update(overrides)
    return payload


def test_ledger_repository_uses_mongodb_for_live_tieout_overlay(monkeypatch):
    mysql = object()
    mongo = object()
    monkeypatch.setattr(
        ledger.api_module,
        "db_manager",
        SimpleNamespace(mysql_adapter=mysql, mongodb_adapter=mongo),
    )

    repository = ledger._repo()

    assert repository.mysql is mysql
    assert repository.mongodb is mongo


def test_amounts_are_strict_strings_and_symbol_defaults():
    model = ledger.DailyLedger.model_validate(daily_payload())
    assert model.rows[0].symbol == ""
    with pytest.raises(ValueError):
        ledger.DailyLedger.model_validate(daily_payload(wallet_balance=10))


def test_daily_payload_rejects_inconsistent_row_count():
    with pytest.raises(ValueError, match="row_count") as error:
        ledger.DailyLedger.model_validate(daily_payload(row_count=2))
    assert "row_count" in str(error.value)


@pytest.mark.asyncio
async def test_daily_route_rejects_path_mismatch():
    body = ledger.DailyLedger.model_validate(daily_payload())
    with pytest.raises(HTTPException) as error:
        await ledger.put_exchange_daily(date(2026, 10, 1), body)
    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_daily_route_returns_explicit_error_when_database_write_fails(
    monkeypatch,
):
    class Repo:
        def insert_day(self, _payload, _received_at):
            raise RuntimeError("daily ledger write failed")

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())
    body = ledger.DailyLedger.model_validate(daily_payload())

    with pytest.raises(HTTPException) as error:
        await ledger.put_exchange_daily(date(2026, 9, 30), body)

    assert error.value.status_code == 503
    assert error.value.detail["message"] == "daily ledger write failed"


@pytest.mark.asyncio
async def test_positions_route_returns_explicit_error_when_database_write_fails(
    monkeypatch,
):
    class Repo:
        def put_positions(self, _payload, _received_at):
            raise RuntimeError("positions write failed")

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())
    body = ledger.PositionsSnapshot(as_of_ms=10, source_run_id="run")

    with pytest.raises(HTTPException) as error:
        await ledger.put_exchange_positions(10, body)

    assert error.value.status_code == 503
    assert error.value.detail["message"] == "positions write failed"


def test_economic_hash_ignores_balance_and_source_run():
    first = daily_payload()
    second = daily_payload(balance_as_of_ms=999, source_run_id="run-2")
    assert ledger.LedgerRepository.economic_hash(
        first
    ) == ledger.LedgerRepository.economic_hash(second)


class Result:
    def __init__(self, row=None, scalar=1):
        self.row = row
        self.scalar = scalar

    def mappings(self):
        return self

    def first(self):
        return self.row

    def scalar_one(self):
        return self.scalar

    def all(self):
        return self.row or []


class FakeLedgerRepository(ledger.LedgerRepository):
    def __init__(self, responses):
        super().__init__(None, None)
        self.responses = iter(responses)
        self.statements = []

    def _run(self, statement, params=None):
        self.statements.append(statement)
        return next(self.responses, Result())


def test_insert_day_is_idempotent_and_records_revision():
    payload = daily_payload()
    repo = FakeLedgerRepository([Result(None), Result(scalar=1), Result()])
    result = repo.insert_day(payload, datetime.now())
    assert result["created"] is True
    assert result["revision"] == 1
    assert len(repo.statements) == 4
    same = FakeLedgerRepository(
        [Result({"payload_hash": repo.economic_hash(payload), "revision": 1})]
    )
    assert same.insert_day(payload, datetime.now())["created"] is False


def test_positions_tieout_marks_one_empty_source_incomplete():
    repo = FakeLedgerRepository(
        [
            Result({"as_of_ms": 100}),
            Result([]),
            Result([{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}]),
        ]
    )

    result = repo.positions_tieout()

    assert result["incomplete"] is True
    assert result["source_status"] == {"exchange": "empty", "ledger": "available"}


def test_insert_day_final_restatement_increments_metric():
    payload = daily_payload(is_final=True)
    previous = {"payload_hash": "different", "revision": 1, "is_final": True}
    repo = FakeLedgerRepository(
        [Result(previous), Result(scalar=2), Result(), Result(), Result()]
    )
    result = repo.insert_day(payload, datetime.now())
    assert result["restated"] is True
    assert any("ledger_exchange_metrics" in statement for statement in repo.statements)


class _SqliteAdapter:
    def __init__(self, engine):
        self.engine = engine

    def _ensure_connected(self):
        return self.engine


def _positions_repo():
    sqlite3.register_adapter(Decimal, str)  # sqlite has no DECIMAL binding; MySQL does
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        # MySQL needs FROM DUAL for a SELECT with WHERE and no table; sqlite has no DUAL.
        connection.execute(text("CREATE VIEW dual AS SELECT 1 AS x"))
        connection.execute(
            text(
                "CREATE TABLE ledger_exchange_positions_snapshot (as_of_ms BIGINT PRIMARY KEY, "
                "position_count INT, source_run_id TEXT, payload_hash TEXT, received_at TEXT)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE ledger_exchange_positions (as_of_ms BIGINT, symbol TEXT, position_side TEXT, "
                "quantity NUMERIC, entry_price NUMERIC, mark_price NUMERIC, unrealized_pnl NUMERIC, "
                "PRIMARY KEY (as_of_ms, symbol, position_side))"
            )
        )
    return ledger.LedgerRepository(_SqliteAdapter(engine), None), engine  # type: ignore[arg-type]


def _positions_payload(as_of_ms=1_000_000, count=40):
    return {
        "as_of_ms": as_of_ms,
        "source_run_id": "run",
        "rows": [
            {
                "symbol": f"SYM{i}USDT",
                "position_side": "LONG" if i % 2 else "SHORT",
                "quantity": "1.5",
                "entry_price": "2.25",
                "mark_price": "3.5",
                "unrealized_pnl": "1.875",
            }
            for i in range(count)
        ],
    }


def test_position_snapshot_deduplicates_and_writes_rows():
    repo, engine = _positions_repo()
    payload = _positions_payload()
    assert repo.put_positions(payload, datetime.now()) == {
        "as_of_ms": 1_000_000,
        "created": True,
    }
    again = repo.put_positions({**payload, "as_of_ms": 1_000_500}, datetime.now())
    assert again == {"as_of_ms": 1_000_500, "created": False}
    with engine.connect() as connection:
        stored = connection.execute(
            text("SELECT COUNT(*) FROM ledger_exchange_positions")
        ).scalar_one()
        snapshots = connection.execute(
            text("SELECT COUNT(*) FROM ledger_exchange_positions_snapshot")
        ).scalar_one()
    assert (stored, snapshots) == (40, 1)


def test_position_snapshot_put_uses_one_transaction_and_batched_rows():
    repo, engine = _positions_repo()
    commits = []
    statements = []
    event.listen(engine, "commit", lambda conn: commits.append(1))
    event.listen(
        engine,
        "before_cursor_execute",
        lambda conn, cur, stmt, params, ctx, many: statements.append(stmt),
    )
    repo.put_positions(_positions_payload(), datetime.now())
    # Fails if the per-row insert loop comes back: that costs one commit and one statement per row.
    assert len(commits) == 1
    # Fails on main: it ran a SELECT of the latest snapshot and a separate INSERT (3 statements).
    assert len(statements) == 2


@pytest.mark.parametrize(
    "received_at",
    [
        datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC),
        "2026-12-14T12:00:00+00:00",
        "2026-12-14T12:00:00Z",
    ],
)
def test_position_snapshot_binds_received_at_as_naive_utc(received_at):
    repo, engine = _positions_repo()
    binds = []
    event.listen(
        engine,
        "before_cursor_execute",
        lambda conn, cur, stmt, params, ctx, many: binds.append(params),
    )
    repo.put_positions(_positions_payload(count=1), received_at)
    stamps = [v for b in binds for v in b if isinstance(v, datetime)]
    assert stamps == [datetime(2026, 12, 14, 12, 0, 0)]


def test_position_snapshot_rolls_back_the_snapshot_when_a_row_fails():
    repo, engine = _positions_repo()
    payload = _positions_payload(count=3)
    payload["rows"][2]["symbol"] = payload["rows"][0]["symbol"]
    payload["rows"][2]["position_side"] = payload["rows"][0]["position_side"]
    with pytest.raises(Exception):
        repo.put_positions(payload, datetime.now())
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT COUNT(*) FROM ledger_exchange_positions_snapshot")
            ).scalar_one()
            == 0
        )


@pytest.mark.asyncio
async def test_routes_delegate_to_repository(monkeypatch):
    class Repo:
        def insert_day(self, payload, received_at):
            return {"created": True}

        def put_positions(self, payload, received_at):
            return {"created": True}

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())
    daily = ledger.DailyLedger.model_validate(daily_payload())
    assert (await ledger.put_exchange_daily(date(2026, 9, 30), daily))["created"]
    positions = ledger.PositionsSnapshot(as_of_ms=10, source_run_id="run")
    assert (await ledger.put_exchange_positions(10, positions))["created"]


@pytest.mark.asyncio
async def test_tieout_routes_leave_readiness_metrics_untouched_and_validate_range(
    monkeypatch,
):
    class Repo:
        def tieout(self, first, last):
            return {"days": [{"unexplained": "1.25"}], "cumulative_variance": "1.25"}

        def positions_tieout(self):
            return {
                "phantom_rows": [],
                "ledger_open_rows": [],
                "exchange_positions": [],
            }

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())
    variance = MagicMock()
    cumulative = MagicMock()
    last_complete_day = MagicMock()
    monkeypatch.setattr(ledger, "TIEOUT_VARIANCE", variance)
    monkeypatch.setattr(ledger, "TIEOUT_CUMULATIVE", cumulative)
    monkeypatch.setattr(ledger, "TIEOUT_LAST_COMPLETE_DAY", last_complete_day)
    result = await ledger.get_tieout(date(2026, 9, 30), date(2026, 9, 30))
    assert result["cumulative_variance"] == "1.25"
    variance.set.assert_not_called()
    cumulative.set.assert_not_called()
    last_complete_day.set.assert_not_called()
    assert (await ledger.get_positions_tieout())["phantom_rows"] == []
    with pytest.raises(HTTPException) as error:
        await ledger.get_tieout(date(2026, 10, 2), date(2026, 10, 1))
    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_positions_tieout_returns_explicit_error_when_ledger_read_fails(
    monkeypatch,
):
    class Repo:
        def positions_tieout(self):
            raise RuntimeError("ledger positions query failed")

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())

    with pytest.raises(HTTPException) as error:
        await ledger.get_positions_tieout()

    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": "Ledger database unavailable",
        "exception": "RuntimeError",
        "message": "ledger positions query failed",
    }


@pytest.mark.asyncio
async def test_tieout_returns_explicit_error_when_database_read_fails(monkeypatch):
    class Repo:
        def tieout(self, _first, _last):
            raise RuntimeError("closed range read failed")

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())

    with pytest.raises(HTTPException) as error:
        await ledger.get_tieout(date(2026, 9, 30), date(2026, 9, 30))

    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": "Ledger database unavailable",
        "exception": "RuntimeError",
        "message": "closed range read failed",
    }


@pytest.mark.asyncio
async def test_tieout_returns_503_when_database_read_times_out(monkeypatch):
    class Repo:
        def tieout(self, _first, _last):
            time.sleep(0.05)
            return {"days": [], "cumulative_variance": "0"}

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())
    monkeypatch.setattr("constants.API_QUERY_TIMEOUT", 0.001)

    with pytest.raises(HTTPException) as error:
        await ledger.get_tieout(date(2026, 9, 30), date(2026, 9, 30))

    assert error.value.status_code == 503
    assert error.value.detail["error"] == "Ledger database unavailable"
    assert error.value.detail["exception"] == "TimeoutError"
    assert error.value.detail["message"]


@pytest.mark.asyncio
async def test_positions_tieout_returns_503_when_database_read_times_out(
    monkeypatch,
):
    class Repo:
        def positions_tieout(self):
            time.sleep(0.05)
            return {
                "phantom_rows": [],
                "ledger_open_rows": [],
                "exchange_positions": [],
            }

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())
    monkeypatch.setattr("constants.API_QUERY_TIMEOUT", 0.001)

    with pytest.raises(HTTPException) as error:
        await ledger.get_positions_tieout()

    assert error.value.status_code == 503
    assert error.value.detail["error"] == "Ledger database unavailable"
    assert error.value.detail["exception"] == "TimeoutError"
    assert error.value.detail["message"]


@pytest.mark.asyncio
async def test_positions_tieout_timeout_reuses_inflight_read(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = 0

    class Repo:
        def positions_tieout(self):
            nonlocal calls
            calls += 1
            started.set()
            release.wait(1)
            return {
                "phantom_rows": [],
                "ledger_open_rows": [],
                "exchange_positions": [],
            }

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())
    monkeypatch.setattr("constants.API_QUERY_TIMEOUT", 0.001)

    with pytest.raises(HTTPException):
        await ledger.get_positions_tieout()
    assert await asyncio.to_thread(started.wait, 1)

    with pytest.raises(HTTPException):
        await ledger.get_positions_tieout()
    assert calls == 1
    release.set()


@pytest.mark.asyncio
async def test_positions_tieout_retries_after_failed_shared_read(monkeypatch):
    calls = 0

    class Repo:
        def positions_tieout(self):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary ledger failure")
            return {
                "phantom_rows": [],
                "ledger_open_rows": [],
                "exchange_positions": [],
            }

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())

    with pytest.raises(HTTPException) as error:
        await ledger.get_positions_tieout()
    assert error.value.status_code == 503

    result = await ledger.get_positions_tieout()

    assert result["phantom_rows"] == []
    assert calls == 2


@pytest.mark.asyncio
async def test_positions_tieout_route_returns_matching_exchange_ledger_pairs(
    monkeypatch,
):
    expected = {
        "incomplete": False,
        "source_status": {"exchange": "available", "ledger": "available"},
        "quantity_tieout": [
            {
                "symbol": "BTCUSDT",
                "position_side": "LONG",
                "ledger_open_quantity": "1",
                "exchange_quantity": "1",
                "difference": "0",
                "status": "tied",
                "explanation": "Ledger and exchange quantities match within the 0.01 tolerance.",
            }
        ],
        "phantom_rows": [],
    }

    class Repo:
        def positions_tieout(self):
            return expected

    monkeypatch.setattr(ledger, "_repo", lambda: Repo())

    result = await ledger.get_positions_tieout()

    assert set(result["quantity_tieout"][0]) >= {
        "symbol",
        "position_side",
        "ledger_open_quantity",
        "exchange_quantity",
        "difference",
        "status",
        "explanation",
    }
    assert result["quantity_tieout"][0]["status"] == "tied"
    assert result["quantity_tieout"][0]["ledger_open_quantity"] == "1"


@pytest.mark.parametrize(
    "day_value,pnl_date",
    [
        (datetime(2026, 9, 30, 12, 0), datetime(2026, 9, 30, 12, 0)),
        ("2026-09-30T00:00:00Z", "2026-09-30"),
    ],
)
def test_tieout_normalizes_database_date_values(day_value, pnl_date):
    repo = FakeLedgerRepository(
        [
            Result(
                [
                    {
                        "day": day_value,
                        "realized_pnl": "-40",
                        "commission": "-2.92",
                        "funding_fee": "-4",
                        "other_income_total": "0",
                        "is_final": True,
                    }
                ]
            ),
            Result([{"date": pnl_date, "daily_pnl": "0"}]),
        ]
    )
    day = repo.tieout(date(2026, 9, 30), date(2026, 9, 30))["days"][0]
    assert day["realized_and_fees"]["exchange"] == "-42.92"
    assert day["realized_and_fees"]["variance"] == "42.92"
    assert day["funding"]["status"] == "unbooked_by_design"


def test_tieout_rounding_only_difference_is_inside_tolerance():
    from data_manager.services.ledger_tolerance import calculate_tolerance

    tolerance = calculate_tolerance(
        [{"quantity": "1", "commission_asset_precision": "0.01", "tick_size": "0.10"}],
        [],
    )
    assert Decimal(tolerance["amount"]) == Decimal("0.055")
    assert Decimal("0.05") < Decimal(tolerance["amount"])


def test_tieout_real_break_exceeds_tolerance():
    from data_manager.services.ledger_tolerance import calculate_tolerance

    tolerance = calculate_tolerance([], [])
    assert Decimal("1.01") > Decimal(tolerance["amount"])


def test_positions_tieout_maps_sides_and_reports_phantoms():
    repo = FakeLedgerRepository(
        [
            Result({"as_of_ms": 100}),
            Result([{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}]),
            Result(
                [
                    {"symbol": "BTCUSDT", "position_side": "BUY", "quantity": "1"},
                    {"symbol": "ETHUSDT", "position_side": "SELL", "quantity": "1"},
                ]
            ),
        ]
    )
    result = repo.positions_tieout()
    assert result["incomplete"] is False
    assert result["source_status"] == {
        "exchange": "available",
        "ledger": "available",
    }
    assert result["ledger_open_rows"][0]["position_side"] == "LONG"
    assert len(result["phantom_rows"]) == 1


def test_positions_tieout_lists_every_exchange_position():
    repo = FakeLedgerRepository(
        [
            Result({"as_of_ms": 100}),
            Result(
                [
                    {"symbol": "BTCUSDT", "position_side": "BUY", "quantity": "1"},
                    {"symbol": "ETHUSDT", "position_side": "SELL", "quantity": "2"},
                ]
            ),
            Result([]),
        ]
    )

    result = repo.positions_tieout()

    assert result["exchange_positions"] == [
        {
            "symbol": "BTCUSDT",
            "position_side": "LONG",
            "exchange_positions": 1,
            "quantity": "1",
        },
        {
            "symbol": "ETHUSDT",
            "position_side": "SHORT",
            "exchange_positions": 1,
            "quantity": "2",
        },
    ]


def test_positions_tieout_excludes_live_reconciler_closes():
    repo = FakeLedgerRepository(
        [
            Result({"as_of_ms": 100}),
            Result([{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}]),
            Result(
                [
                    {
                        "entry_order_id": "reconciled-entry",
                        "symbol": "BTCUSDT",
                        "position_side": "BUY",
                        "quantity": "1",
                    },
                    {
                        "entry_order_id": "still-open",
                        "symbol": "BTCUSDT",
                        "position_side": "BUY",
                        "quantity": "0.25",
                    },
                ]
            ),
        ]
    )
    result = repo.positions_tieout(external_close_ids={"reconciled-entry"})

    btc = next(row for row in result["quantity_tieout"] if row["symbol"] == "BTCUSDT")
    assert btc["ledger_open_rows"] == 1
    assert btc["ledger_open_quantity"] == "0.25"
    assert btc["status"] == "exchange_exceeds_ledger"


@pytest.mark.asyncio
async def test_tieout_live_close_overlay_requires_mongo_when_mysql_is_available():
    repo = FakeLedgerRepository([])
    repo.mysql = object()

    with pytest.raises(RuntimeError, match="MongoDB is not available") as error:
        await repo.live_closed_entry_order_ids_for_tieout()
    assert "MongoDB" in str(error.value)


@pytest.mark.asyncio
async def test_tieout_live_close_overlay_reads_external_close_ids(monkeypatch):
    repo = FakeLedgerRepository([])
    repo.mongodb = object()

    async def read_ids():
        return {"external-entry"}

    monkeypatch.setattr(repo, "live_closed_entry_order_ids", read_ids)

    assert await repo.live_closed_entry_order_ids_for_tieout() == {"external-entry"}


def test_positions_tieout_compares_open_quantity_with_the_exchange_quantity():
    # ETH LONG: 17 open ledger rows of 0.01 against one exchange position of 0.05
    eth_rows = [{"symbol": "ETHUSDT", "position_side": "BUY", "quantity": "0.01"}] * 17
    repo = FakeLedgerRepository(
        [
            Result({"as_of_ms": 100}),
            Result(
                [
                    {"symbol": "ETHUSDT", "position_side": "LONG", "quantity": "0.05"},
                    {"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "0.002"},
                    {"symbol": "XRPUSDT", "position_side": "SHORT", "quantity": "-100"},
                ]
            ),
            Result(
                eth_rows
                + [
                    {"symbol": "BTCUSDT", "position_side": "BUY", "quantity": "0.001"},
                    {"symbol": "BTCUSDT", "position_side": "BUY", "quantity": "0.001"},
                    {"symbol": "XRPUSDT", "position_side": "SELL", "quantity": "100"},
                ]
            ),
        ]
    )
    result = repo.positions_tieout()
    by_key = {(r["symbol"], r["position_side"]): r for r in result["quantity_tieout"]}
    eth = by_key[("ETHUSDT", "LONG")]
    assert eth["ledger_open_rows"] == 17
    assert eth["ledger_open_quantity"] == "0.17"
    assert eth["exchange_quantity"] == "0.05"
    assert eth["difference"] == "0.12"
    assert eth["status"] == "ledger_exceeds_exchange"
    assert eth["explanation"] == "Ledger open quantity exceeds the exchange quantity."
    # two rows that add up to the exchange quantity are tied, however many rows there are
    assert by_key[("BTCUSDT", "LONG")]["status"] == "tied"
    assert (
        by_key[("BTCUSDT", "LONG")]["explanation"]
        == "Ledger and exchange quantities match within the 0.01 tolerance."
    )
    # a short exchange quantity is signed negative on the exchange; the comparison uses its size
    assert by_key[("XRPUSDT", "SHORT")]["status"] == "tied"
    assert (
        by_key[("XRPUSDT", "SHORT")]["explanation"]
        == "Ledger and exchange quantities match within the 0.01 tolerance."
    )
    assert [(r["symbol"], r["status"]) for r in result["quantity_mismatches"]] == [
        ("ETHUSDT", "ledger_exceeds_exchange")
    ]


def test_positions_tieout_reports_missing_ledger_quantity_and_a_flat_exchange_side():
    repo = FakeLedgerRepository(
        [
            Result({"as_of_ms": 100}),
            Result([{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}]),
            Result([{"symbol": "ETHUSDT", "position_side": "BUY", "quantity": "2"}]),
        ]
    )
    by_key = {
        (r["symbol"], r["position_side"]): r
        for r in repo.positions_tieout()["quantity_tieout"]
    }
    assert by_key[("BTCUSDT", "LONG")]["status"] == "exchange_exceeds_ledger"
    assert by_key[("ETHUSDT", "LONG")]["status"] == "ledger_exceeds_exchange"
    assert by_key[("ETHUSDT", "LONG")]["exchange_quantity"] == "0"


def test_positions_tieout_marks_missing_exchange_snapshot_incomplete():
    result = FakeLedgerRepository([Result(None)]).positions_tieout()

    assert result["incomplete"] is True
    assert result["source_status"] == {
        "exchange": "unavailable",
        "ledger": "not_read",
    }
    assert result["quantity_tieout"] == []


def test_positions_tieout_does_not_match_empty_sources():
    result = FakeLedgerRepository(
        [Result({"as_of_ms": 100}), Result([]), Result([])]
    ).positions_tieout()

    assert result["incomplete"] is True
    assert result["source_status"] == {"exchange": "empty", "ledger": "empty"}
    assert result["quantity_tieout"] == []


def test_tieout_marks_empty_closed_range_incomplete():
    result = FakeLedgerRepository([Result([]), Result([]), Result([])]).tieout(
        date(2026, 9, 30), date(2026, 9, 30)
    )

    assert result["incomplete"] is True
    assert result["source_status"] == {"exchange": "empty", "ledger": "empty"}
    assert result["days"][0]["status"] == "incomplete"


def test_tieout_marks_missing_day_incomplete_when_sources_are_nonempty():
    result = FakeLedgerRepository(
        [
            Result(
                [
                    {
                        "day": date(2026, 9, 30),
                        "realized_pnl": 0,
                        "commission": 0,
                        "funding_fee": 0,
                        "other_income_total": 0,
                        "is_final": True,
                    }
                ]
            ),
            Result([{"date": date(2026, 9, 30), "daily_pnl": 0}]),
            Result([]),
        ]
    ).tieout(date(2026, 9, 30), date(2026, 10, 1))

    assert result["incomplete"] is True
    assert result["days"][-1]["status"] == "incomplete"


def test_tieout_includes_symbol_attribution_for_exchange_fills(monkeypatch):
    monkeypatch.setattr(
        ledger_repository,
        "_exchange_info",
        SimpleNamespace(get=lambda _symbol: None),
    )
    result = FakeLedgerRepository(
        [
            Result(
                [
                    {
                        "day": date(2026, 9, 30),
                        "realized_pnl": 3,
                        "commission": 1,
                        "funding_fee": 0,
                        "other_income_total": 0,
                        "is_final": True,
                    }
                ]
            ),
            Result([{"date": date(2026, 9, 30), "daily_pnl": 0}]),
            Result(
                [
                    {
                        "symbol": "BTCUSDT",
                        "quantity": 1,
                        "commission": 0.25,
                        "commission_asset": "USDT",
                        "trade_time": datetime(2026, 9, 30, 12),
                        "realized_pnl": 3,
                    }
                ]
            ),
        ]
    ).tieout(date(2026, 9, 30), date(2026, 9, 30))

    attribution = result["days"][0]["attribution"]["by_symbol"]["BTCUSDT"]
    assert attribution["exchange_realized_and_fees"] == "3.25"


def _counts(engine):
    with engine.connect() as connection:
        return (
            connection.execute(
                text("SELECT COUNT(*) FROM ledger_exchange_positions_snapshot")
            ).scalar_one(),
            connection.execute(
                text("SELECT COUNT(*) FROM ledger_exchange_positions")
            ).scalar_one(),
        )


def test_position_put_never_selects_the_latest_snapshot_separately():
    repo, engine = _positions_repo()
    statements = []
    event.listen(
        engine,
        "before_cursor_execute",
        lambda conn, cur, stmt, params, ctx, many: statements.append(stmt),
    )
    repo.put_positions(_positions_payload(count=2), datetime.now())
    assert not any(s.lstrip().upper().startswith("SELECT") for s in statements)
    assert "FROM DUAL WHERE NOT EXISTS" in statements[0]


def test_position_put_same_hash_past_heartbeat_inserts_again():
    repo, engine = _positions_repo()
    repo.put_positions(_positions_payload(count=2), datetime.now())
    later = repo.put_positions(
        _positions_payload(as_of_ms=1_000_000 + 60_000, count=2), datetime.now()
    )
    assert later["created"] is True
    assert _counts(engine) == (2, 4)


def test_position_put_new_hash_inside_heartbeat_inserts_snapshot_and_rows():
    repo, engine = _positions_repo()
    repo.put_positions(_positions_payload(count=2), datetime.now())
    changed = _positions_payload(as_of_ms=1_000_100, count=3)
    assert repo.put_positions(changed, datetime.now())["created"] is True
    assert _counts(engine) == (2, 5)


def test_position_put_empty_rows_writes_only_the_snapshot():
    repo, engine = _positions_repo()
    assert repo.put_positions(_positions_payload(count=0), datetime.now()) == {
        "as_of_ms": 1_000_000,
        "created": True,
    }
    assert _counts(engine) == (1, 0)


def test_position_put_records_each_stage(monkeypatch):
    repo, _ = _positions_repo()
    stages = []
    monkeypatch.setattr(
        ledger_repository,
        "record_report_stage",
        lambda report, stage, duration, **_: stages.append((report, stage)),
    )
    repo.put_positions(_positions_payload(count=1), datetime.now())
    assert stages == [
        ("ledger_positions_put", "ping"),
        ("ledger_positions_put", "dedupe_insert"),
        ("ledger_positions_put", "rows"),
        ("ledger_positions_put", "commit"),
    ]
