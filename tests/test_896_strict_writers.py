"""Strict sql_mode writer safety (petrosa-data-manager#896).

No MySQL 5.7 service exists in the unit tests, so the existing approach is used:
an in-memory sqlite engine or a recording fake connection. A guard raises on any
bound value MySQL 5.7 strict mode would reject with error 1292 (a tz-aware
datetime or an ISO string ending in 'Z' bound to a DATETIME column).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.dialects import mysql

from data_manager.db.base_adapter import TemporalValueError
from data_manager.db.mysql_adapter import MySQLAdapter
from data_manager.db.repositories import ledger_repository as ledger
from data_manager.db.repositories.ledger_adjustments_repository import (
    LedgerAdjustmentsRepository,
)
from tests.test_ledger_adjustments_repository import (
    SqliteAdapter,
    _adjustment,
    _create_schema,
    _engine,
    _seed_position,
)

ISO_Z = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z$")
NAIVE = datetime(2026, 11, 13, 12, 30, 45, 123456)
AWARE_UTC = NAIVE.replace(tzinfo=UTC)
AWARE_OFFSET = NAIVE.replace(tzinfo=UTC).astimezone(timezone(timedelta(hours=-3)))
Z_STRING = "2026-11-13T12:30:45.123456Z"
INPUTS = [AWARE_UTC, AWARE_OFFSET, Z_STRING, NAIVE]


def _repo(engine: Any) -> LedgerAdjustmentsRepository:
    return LedgerAdjustmentsRepository(cast(Any, SqliteAdapter(engine)), None)


def reject_1292(value: Any) -> None:
    if isinstance(value, datetime) and value.tzinfo is not None:
        raise AssertionError(f"1292: tz-aware datetime bound: {value!r}")
    if isinstance(value, str) and ISO_Z.match(value):
        raise AssertionError(f"1292: Z string bound: {value!r}")


class StrictConnection:
    """Records every statement and rejects values strict mode would reject."""

    def __init__(self, rows=None):
        self.bound: list[dict[str, Any]] = []
        self.statements: list[str] = []
        self.rows = rows or []
        self.dialect = mysql.dialect()

    def execute(self, stmt, params=None):
        self.statements.append(str(stmt))
        if isinstance(stmt, sa.sql.dml.Insert) and params is None:
            params = stmt.compile(dialect=mysql.dialect()).params
        for item in [params] if isinstance(params, dict) else (params or []):
            for value in item.values():
                reject_1292(value)
            self.bound.append(item)
        result = MagicMock()
        result.rowcount = len(params) if isinstance(params, list) else 1
        result.fetchall.return_value = self.rows
        result.mappings.return_value.first.return_value = None
        result.scalar_one.return_value = 0
        return result

    def begin(self):
        trans = MagicMock()
        return trans

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _adapter(conn: StrictConnection, table: sa.Table) -> MySQLAdapter:
    adapter = MySQLAdapter("mysql+pymysql://unused/unused", role="serving")
    adapter.tables[table.name] = table
    adapter.tables["trading_state_mysql_versions"] = sa.Table(
        "trading_state_mysql_versions",
        adapter.metadata,
        sa.Column("copy_key", sa.String(64), primary_key=True),
        sa.Column("version", sa.Integer),
    )
    engine = MagicMock()
    engine.connect.return_value = conn
    engine.begin.return_value = conn
    adapter.engine = engine
    adapter._connected = True
    return adapter


# --- ledger_adjustments --------------------------------------------------------


def _store(applied_at):
    adjustment_id = "fixed-id"
    engine = _engine()
    _create_schema(engine)
    _seed_position(engine, position_id="p1")
    seen: list[Any] = []

    @sa.event.listens_for(engine, "before_cursor_execute")
    def _guard(conn, cursor, statement, parameters, context, executemany):
        if "ledger_adjustments" in statement and statement.startswith("INSERT"):
            for value in parameters:
                reject_1292(value)
                seen.append(value)

    repo = _repo(engine)
    payload = _adjustment(run_mode="dry_run")
    payload["applied_at"] = applied_at
    payload["adjustment_id"] = adjustment_id
    repo.insert_adjustment(payload)
    with engine.begin() as conn:
        row = conn.execute(
            sa.text("SELECT applied_at, row_hash, prev_hash FROM ledger_adjustments")
        ).one()
    return row, seen


@pytest.mark.parametrize("applied_at", INPUTS)
def test_adjustment_binds_naive_utc_and_keeps_hash_string(applied_at):
    row, seen = _store(applied_at)
    assert any(isinstance(v, datetime) and v.tzinfo is None for v in seen)
    assert not any(isinstance(v, str) and ISO_Z.match(v) for v in seen)


def test_adjustment_aware_and_z_store_equal_value_and_hash():
    (a, ha, _), _ = _store(AWARE_UTC)
    (z, hz, _), _ = _store(Z_STRING)
    assert str(a) == str(z)
    assert ha == hz  # row_hash still hashes the 'Z' string, so the chain is unchanged


def test_adjustment_z_and_offset_strings_store_equal_value_and_hash():
    (z, hz, _), _ = _store(Z_STRING)
    (o, ho, _), _ = _store("2026-11-13T09:30:45.123456-03:00")
    (a, ha, _), _ = _store(AWARE_OFFSET)
    assert str(z) == str(o) == str(a)
    assert hz == ho == ha


def test_adjustment_hash_matches_canonical_z_string():
    engine = _engine()
    _create_schema(engine)
    repo = _repo(engine)
    assert repo._as_utc_string(AWARE_OFFSET) == Z_STRING
    assert repo._as_naive_utc(Z_STRING) == NAIVE
    assert repo._as_naive_utc(AWARE_OFFSET) == NAIVE


def test_adjustment_bad_row_raises():
    engine = _engine()
    _create_schema(engine)
    repo = _repo(engine)
    payload = _adjustment(run_mode="dry_run")
    payload["applied_at"] = "not-a-date"
    with pytest.raises(ValueError) as error:
        repo.insert_adjustment(payload)
    assert "not-a-date" in str(error.value)
    with engine.begin() as conn:
        count = conn.execute(sa.text("SELECT COUNT(*) FROM ledger_adjustments"))
        assert count.scalar() == 0


# --- ledger revision tables ----------------------------------------------------


class RecordingLedger(ledger.LedgerRepository):
    def __init__(self):
        super().__init__(None, None)
        self.conn = StrictConnection()
        # put_positions opens one transaction itself instead of going through _run.
        self.mysql = cast(
            Any,
            SimpleNamespace(
                _ensure_connected=lambda: SimpleNamespace(begin=lambda: self.conn)
            ),
        )

    def _run(self, statement, params=None):
        result = self.conn.execute(statement, params)
        result.mappings.return_value.first.return_value = None
        result.scalar_one.return_value = 0
        return result


def _day():
    return {
        "day": "2026-11-12",
        "wallet_balance": "100.5",
        "balance_as_of_ms": 1,
        "income_after_day_end": {},
        "is_final": True,
        "row_count": 0,
        "rows": [],
        "source_run_id": "r1",
    }


@pytest.mark.parametrize(
    "received_at",
    [AWARE_UTC, AWARE_OFFSET, Z_STRING, "2026-11-13T09:30:45.123456-03:00", NAIVE],
)
def test_insert_day_binds_naive_received_at(received_at):
    repo = RecordingLedger()
    repo.insert_day(_day(), received_at)
    bound = [p["received_at"] for p in repo.conn.bound if "received_at" in p]
    assert bound == [NAIVE]
    assert repo.conn.bound  # 0 strict violations: reject_1292 would have raised


@pytest.mark.parametrize(
    "received_at",
    [AWARE_UTC, AWARE_OFFSET, Z_STRING, "2026-11-13T09:30:45.123456-03:00", NAIVE],
)
def test_put_positions_binds_naive_received_at(received_at):
    repo = RecordingLedger()
    payload = {"rows": [], "as_of_ms": 5, "source_run_id": "r1"}
    repo.put_positions(payload, received_at)
    bound = [p["received_at"] for p in repo.conn.bound if "received_at" in p]
    assert bound == [NAIVE]


def _ledger_binds(received_at):
    repo = RecordingLedger()
    repo.insert_day(_day(), received_at)
    repo.put_positions({"rows": [], "as_of_ms": 5, "source_run_id": "r1"}, received_at)
    return [
        (p.get("received_at"), p.get("payload_hash"))
        for p in repo.conn.bound
        if "received_at" in p
    ]


def test_ledger_z_string_and_aware_store_equal_values_and_hashes():
    z = _ledger_binds(Z_STRING)
    aware = _ledger_binds(AWARE_UTC)
    assert z == aware
    assert [value for value, _ in z] == [NAIVE, NAIVE]
    assert all(digest for _, digest in z)


def test_ledger_bad_received_at_raises():
    repo = RecordingLedger()
    with pytest.raises(ValueError):
        repo.insert_day(_day(), "not-a-date")
    assert not [p for p in repo.conn.bound if "received_at" in p]


def test_ledger_hash_is_independent_of_received_at():
    first = ledger.LedgerRepository.economic_hash(_day())
    assert first == ledger.LedgerRepository.economic_hash(_day())


# --- persist_trading_state -----------------------------------------------------


def _daily_pnl_table(adapter_metadata):
    return sa.Table(
        "daily_pnl",
        adapter_metadata,
        sa.Column("date", sa.String(10), primary_key=True),
        sa.Column("id", sa.String(36)),
        sa.Column("created_at", sa.DateTime),
        sa.Column("updated_at", sa.DateTime),
        sa.Column("opened_at", sa.DateTime),
    )


@pytest.mark.parametrize("opened_at", INPUTS)
def test_persist_trading_state_inserts_naive_datetimes(opened_at):
    conn = StrictConnection()
    probe = MySQLAdapter("mysql+pymysql://unused/unused", role="serving")
    adapter = _adapter(conn, _daily_pnl_table(probe.metadata))
    adapter.persist_trading_state(
        "daily_pnl", {"date": "2026-11-12", "opened_at": opened_at}, 1
    )
    inserts = [p for p in conn.bound if "created_at" in p and "opened_at" in p]
    assert inserts
    for column in ("created_at", "updated_at", "opened_at"):
        assert inserts[0][column].tzinfo is None
    assert inserts[0]["opened_at"] == NAIVE


def test_persist_trading_state_bad_datetime_raises():
    conn = StrictConnection()
    probe = MySQLAdapter("mysql+pymysql://unused/unused", role="serving")
    adapter = _adapter(conn, _daily_pnl_table(probe.metadata))
    with pytest.raises(TemporalValueError) as error:
        adapter.persist_trading_state(
            "daily_pnl", {"date": "2026-11-12", "opened_at": "garbage"}, 1
        )
    assert "opened_at" in str(error.value)
    assert conn.bound == []


# --- write_batch (INSERT IGNORE) -----------------------------------------------


class Row(BaseModel):
    name: str
    seen_at: Any


def _plain_table(metadata):
    return sa.Table(
        "strict_t",
        metadata,
        sa.Column("name", sa.String(16), primary_key=True),
        sa.Column("seen_at", sa.DateTime),
    )


@pytest.mark.parametrize("seen_at", INPUTS)
def test_write_batch_binds_equal_naive_values(seen_at):
    conn = StrictConnection()
    probe = MySQLAdapter("mysql+pymysql://unused/unused", role="serving")
    adapter = _adapter(conn, _plain_table(probe.metadata))
    adapter.write_batch([Row(name="a", seen_at=seen_at)], "strict_t")
    rows = [item for item in conn.bound if "seen_at" in item]
    assert [r["seen_at"] for r in rows] == [NAIVE]


def test_write_batch_bad_row_raises():
    conn = StrictConnection()
    probe = MySQLAdapter("mysql+pymysql://unused/unused", role="serving")
    adapter = _adapter(conn, _plain_table(probe.metadata))
    with pytest.raises(TemporalValueError) as error:
        adapter.write_batch([Row(name="a", seen_at="garbage")], "strict_t")
    assert "seen_at" in str(error.value)
    assert conn.bound == []


def _counter_value(collection: str) -> float:
    from data_manager.api.middleware import metrics

    return float(
        metrics.MYSQL_WRITE_IGNORED.labels(
            collection=collection, reason="warning"
        )._value.get()
    )


def test_insert_ignore_counts_show_warnings_but_not_duplicates():
    conn = StrictConnection(
        rows=[
            ("Warning", 1292, "Incorrect datetime value"),
            ("Warning", 1265, "Data truncated"),
            ("Note", 1062, "Duplicate entry"),
        ]
    )
    probe = MySQLAdapter("mysql+pymysql://unused/unused", role="serving")
    adapter = _adapter(conn, _plain_table(probe.metadata))
    before = _counter_value("strict_t")
    adapter.write_batch([Row(name="a", seen_at=NAIVE)], "strict_t")
    assert any("SHOW WARNINGS" in s for s in conn.statements)
    assert _counter_value("strict_t") - before == 2


def test_insert_ignore_with_no_warnings_counts_zero():
    conn = StrictConnection(rows=[])
    probe = MySQLAdapter("mysql+pymysql://unused/unused", role="serving")
    adapter = _adapter(conn, _plain_table(probe.metadata))
    before = _counter_value("strict_t")
    adapter.write_batch([Row(name="a", seen_at=NAIVE)], "strict_t")
    assert _counter_value("strict_t") == before


def test_verify_hash_chain_accepts_naive_datetime_and_legacy_z_rows():
    engine = _engine()
    _create_schema(engine)
    repo = _repo(engine)
    payload = _adjustment(run_mode="dry_run")
    payload["applied_at"] = AWARE_OFFSET
    repo.insert_adjustment(payload)
    with engine.begin() as conn:
        row = dict(
            conn.execute(sa.text("SELECT * FROM ledger_adjustments")).mappings().one()
        )
    row["before"], row["after"] = payload["before"], payload["after"]
    assert repo.verify_hash_chain([{**row, "applied_at": NAIVE}])
    assert repo.verify_hash_chain([{**row, "applied_at": Z_STRING}])
    assert not repo.verify_hash_chain(
        [{**row, "applied_at": NAIVE + timedelta(seconds=1)}]
    )


def _code_value(collection: str, code: str) -> float:
    from data_manager.api.middleware import metrics

    return float(
        metrics.MYSQL_WRITE_WARNINGS.labels(
            collection=collection, code=code
        )._value.get()
    )


def _run_warnings(collection: str, rows):
    conn = StrictConnection(rows=rows)
    probe = MySQLAdapter("mysql+pymysql://unused/unused", role="serving")
    adapter = _adapter(conn, _plain_table(probe.metadata))
    adapter._count_insert_warnings(conn, collection)


def test_warning_codes_counted_separately_and_1062_has_no_series():
    from data_manager.api.middleware import metrics

    before = _code_value("code_t", "1292")
    total_before = _counter_value("code_t")
    _run_warnings(
        "code_t",
        [
            ("Warning", 1292, "Incorrect datetime value"),
            ("Warning", 1292, "Incorrect datetime value"),
            ("Note", 1062, "Duplicate entry"),
        ],
    )
    assert _code_value("code_t", "1292") - before == 2
    assert _counter_value("code_t") - total_before == 2
    series = {
        tuple(s.labels.items())
        for m in metrics.MYSQL_WRITE_WARNINGS.collect()
        for s in m.samples
        if s.labels.get("collection") == "code_t"
    }
    assert not any(("code", "1062") in lab for lab in series)


@pytest.fixture(autouse=True)
def _reset_warning_log_state():
    from data_manager.db import mysql_adapter

    mysql_adapter._WARNING_LAST_LOGGED.clear()
    mysql_adapter._WARNING_SUPPRESSED.clear()
    yield
    mysql_adapter._WARNING_LAST_LOGGED.clear()
    mysql_adapter._WARNING_SUPPRESSED.clear()


def _warning_lines(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("MYSQL_WRITE_WARNING")
    ]


def test_warning_log_has_only_code_and_column(caplog):
    secret = "2026-12-11T09:00:00+00:00"
    with caplog.at_level("WARNING"):
        _run_warnings(
            "intents",
            [
                (
                    "Warning",
                    1292,
                    f"Incorrect datetime value: '{secret}' for column 'entry_time' at row 1",
                )
            ],
        )
    assert _warning_lines(caplog) == [
        "MYSQL_WRITE_WARNING collection=intents code=1292 column=entry_time suppressed=0"
    ]


def test_warning_log_never_leaks_value_with_apostrophe_or_cut_message(caplog):
    with caplog.at_level("WARNING"):
        _run_warnings(
            "cio_decisions",
            [
                ("Warning", 1265, "Data truncated for column 'it's-secret' at row 1"),
                ("Warning", 1292, "Incorrect value: 'top-secret-valu"),
            ],
        )
    text = "\n".join(_warning_lines(caplog))
    assert "secret" not in text
    assert "Incorrect" not in text
    assert text.count("column=-") == 2


def test_warning_log_column_comes_from_message_end_not_row_value(caplog):
    value = "x for column 'fake_col' at row 1 y"
    with caplog.at_level("WARNING"):
        _run_warnings(
            "intents",
            [
                (
                    "Warning",
                    1292,
                    f"Incorrect datetime value: '{value}' for column 'real_col' at row 1",
                )
            ],
        )
    assert _warning_lines(caplog) == [
        "MYSQL_WRITE_WARNING collection=intents code=1292 column=real_col suppressed=0"
    ]


def test_warning_log_rate_limited_per_collection_and_code(caplog, monkeypatch):
    from data_manager.db import mysql_adapter

    clock = [1000.0]
    monkeypatch.setattr(mysql_adapter.time, "monotonic", lambda: clock[0])
    row = [("Warning", 1292, "x for column 'a' at row 1")]
    with caplog.at_level("WARNING"):
        _run_warnings("intents", row)
        clock[0] += 10
        _run_warnings("intents", row)
        _run_warnings("intents", row)
        _run_warnings("cio_decisions", row)
        assert len(_warning_lines(caplog)) == 2
        clock[0] += 61
        _run_warnings("intents", row)
    lines = _warning_lines(caplog)
    assert len(lines) == 3
    assert lines[-1].endswith("code=1292 column=a suppressed=2")
    assert _code_value("intents", "1292") >= 4


def test_warning_log_skipped_for_other_collections(caplog):
    with caplog.at_level("WARNING"):
        _run_warnings("other_t", [("Warning", 1265, "Data truncated")])
    assert "MYSQL_WRITE_WARNING" not in caplog.text
