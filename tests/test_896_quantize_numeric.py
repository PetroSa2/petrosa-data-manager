"""petrosa-data-manager#896: round floats to the DECIMAL scale before MySQL writes (no warning 1265)."""

from __future__ import annotations

from decimal import Decimal

import pytest
import sqlalchemy as sa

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


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_passes_through(bad):
    out = norm(bad, _col(sa.Numeric(20, 8)))
    assert out != out or out == bad


def test_non_numeric_columns_are_untouched():
    assert norm(0.123456789, _col(sa.Float())) == 0.123456789
    assert norm("abc", _col(sa.String(10))) == "abc"
