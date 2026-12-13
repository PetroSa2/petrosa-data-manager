"""petrosa-data-manager#896: round floats to the DECIMAL scale before MySQL writes (no warning 1265)."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa
from pydantic import BaseModel

from data_manager.db.mysql_adapter import MySQLAdapter

norm = MySQLAdapter._normalize_value


def _col(kind):
    return sa.Column("c", kind)


def test_float_tail_is_rounded_to_scale():
    assert norm(0.0010999896395939139, _col(sa.Numeric(20, 8))) == Decimal("0.00109999")
    assert norm(47643.649999999994, _col(sa.Numeric(20, 8))) == Decimal(
        "47643.65000000"
    )
    assert norm(0.123456789, _col(sa.Numeric(6, 5))) == Decimal("0.12346")
    assert norm(0.1234565, _col(sa.Numeric(8, 6))) == Decimal("0.123457")  # half up


def test_negative_tie_rounds_away_from_zero():
    assert norm(-0.1234565, _col(sa.Numeric(8, 6))) == Decimal("-0.123457")
    assert norm(Decimal("-0.5"), _col(sa.Numeric(20, 0))) == Decimal("-1")


def test_exact_value_is_unchanged():
    assert norm(0.5, _col(sa.Numeric(20, 8))) == Decimal("0.5")
    assert norm(Decimal("12.34567890"), _col(sa.Numeric(20, 8))) == Decimal(
        "12.34567890"
    )
    assert norm(7, _col(sa.Numeric(20, 8))) == 7


def test_none_stays_none():
    assert norm(None, _col(sa.Numeric(20, 8))) is None


def test_value_that_rounds_to_zero_becomes_zero_not_error():
    result = norm(1e-12, _col(sa.Numeric(20, 8)))
    assert result == 0
    assert isinstance(result, Decimal)


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), Decimal("NaN"), Decimal("-Infinity")]
)
def test_non_finite_is_returned_unchanged(bad):
    assert norm(bad, _col(sa.Numeric(20, 8))) is bad


def test_numeric_strings_are_rounded_and_other_strings_pass_through():
    assert norm("0.0010999896395939139", _col(sa.Numeric(20, 8))) == Decimal(
        "0.00109999"
    )
    assert norm("abc", _col(sa.Numeric(20, 8))) == "abc"
    assert norm("NaN", _col(sa.Numeric(20, 8))) == "NaN"


def test_wide_decimal_is_rounded_beyond_default_context():
    wide = Decimal("1234567890123456789012345.123456789")
    assert norm(wide, _col(sa.Numeric(40, 8))) == Decimal(
        "1234567890123456789012345.12345679"
    )


def test_non_numeric_columns_are_untouched():
    assert norm(0.123456789, _col(sa.Float())) == 0.123456789
    assert norm("abc", _col(sa.String(10))) == "abc"


# --- the three write paths must call the normalizer (a revert must fail a test) ---

TAIL = 0.0010999896395939139
EXPECTED = Decimal("0.00109999")


class _Row(BaseModel):
    position_id: str
    quantity: float


def _adapter():
    adapter = MySQLAdapter("sqlite:///:memory:", role="serving")
    adapter._connected = True
    meta = sa.MetaData()
    table = sa.Table(
        "positions",
        meta,
        sa.Column("position_id", sa.String(32), primary_key=True),
        sa.Column("quantity", sa.Numeric(20, 8)),
    )
    versions = sa.Table(
        "trading_state_mysql_versions",
        meta,
        sa.Column("copy_key", sa.String(64), primary_key=True),
        sa.Column("version", sa.Integer),
    )
    conn = MagicMock()
    conn.execute.return_value.mappings.return_value.first.return_value = None
    conn.execute.return_value.scalar_one.return_value = 0
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    engine.begin.return_value.__enter__.return_value = conn
    return adapter, conn, engine, table, versions


def _bound_quantities(conn):
    found = []
    for call in conn.execute.call_args_list:
        stmt, *rest = call.args
        if rest and isinstance(rest[0], list):  # executemany records
            found += [r["quantity"] for r in rest[0] if "quantity" in r]
        elif hasattr(stmt, "compile"):
            params = stmt.compile().params
            if "quantity" in params:
                found.append(params["quantity"])
    return found


def _run(call):
    adapter, conn, engine, table, versions = _adapter()
    with (
        patch.object(adapter, "_ensure_connected", return_value=engine),
        patch.object(
            adapter,
            "_get_table",
            side_effect=lambda name: versions if "versions" in name else table,
        ),
    ):
        call(adapter)
    return _bound_quantities(conn)


def test_write_rounds_the_bound_value():
    bound = _run(
        lambda a: a.write([_Row(position_id="p1", quantity=TAIL)], "positions")
    )
    assert bound == [EXPECTED]


def test_persist_trading_state_rounds_the_bound_value():
    bound = _run(
        lambda a: a.persist_trading_state(
            "positions", {"position_id": "p1", "quantity": TAIL}, 1
        )
    )
    assert bound == [EXPECTED]


def test_update_rounds_the_bound_value():
    bound = _run(
        lambda a: a.update("positions", {"position_id": "p1"}, {"quantity": TAIL})
    )
    assert bound == [EXPECTED]
