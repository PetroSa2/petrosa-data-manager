"""petrosa-data-manager#885: supersede only pre-store open rows on pairs the exchange holds nothing on."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from data_manager.db.repositories.ledger_adjustments_repository import (
    LedgerAdjustmentsRepository,
)

_SPEC = importlib.util.spec_from_file_location(
    "supersede_phantom_positions",
    Path(__file__).resolve().parents[1] / "scripts" / "supersede_phantom_positions.py",
)
script = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = script  # dataclasses resolve their module through sys.modules
_SPEC.loader.exec_module(script)

TIEOUT = {
    "incomplete": False,
    "as_of_ms": 1796057244303,
    "phantom_rows": [
        {"symbol": "BCHUSDT", "position_side": "LONG", "ledger_open_rows": 3}
    ],
    "quantity_mismatches": [
        {"symbol": "BCHUSDT", "position_side": "LONG", "exchange_quantity": "0"},
        {
            "symbol": "BTCUSDT",
            "position_side": "SHORT",
            "exchange_quantity": "0.06840000",
        },
    ],
}


def _row(
    row_id, symbol="BCHUSDT", side="LONG", created="2026-07-16T23:34:54", status="open"
):
    return {
        "id": row_id,
        "position_id": f"p{row_id}",
        "symbol": symbol,
        "position_side": side,
        "status": status,
        "created_at": created,
        "quantity": "0.23856968",
        "entry_price": "457.52000000",
        "commission_total": "0E-8",  # how the data query serializes Decimal("0E-8")
        "pnl": None,
        "close_reason": None,
        "pnl_unknown": 0,
        "entry_order_id": "2028849820",
    }


def test_old_rows_on_a_pair_the_exchange_holds_nothing_on_are_superseded():
    decisions = script.plan_supersessions(
        [
            _row(1),
            _row(2, status="partially_closed"),
            _row(
                3, symbol="BTCUSDT", side="SHORT"
            ),  # the exchange still holds BTC short
            _row(
                4, created="2026-11-20T10:00:00"
            ),  # after the cutoff: live state owns it
            _row(5, symbol="ETHUSDT"),  # pair not in the tie-out at all
            _row(6, status="closed"),  # not open: ignored
        ],
        TIEOUT,
    )
    by_id = {d.id: (d.action, d.reason) for d in decisions}
    assert by_id == {
        1: ("supersede", "phantom_superseded"),
        2: ("supersede", "phantom_superseded"),
        3: ("keep", "exchange_holds_position"),
        4: ("keep", "created_after_cutoff"),
        5: ("keep", "pair_not_in_tieout"),
    }
    supersede = next(d for d in decisions if d.id == 1)
    assert "exchange_quantity=0" in supersede.evidence
    assert "as_of_ms=1796057244303" in supersede.evidence


def test_an_incomplete_tieout_decides_nothing():
    with pytest.raises(ValueError, match="incomplete") as err:
        script.plan_supersessions([_row(1)], {**TIEOUT, "incomplete": True})
    assert err.type is ValueError


def test_before_after_uses_the_repository_decimal_form():
    before, after = script.before_after(_row(1))
    assert before == {
        "status": "open",
        "close_reason": None,
        "pnl_unknown": False,
        "quantity": "0.23856968",
        "entry_price": "457.52000000",
        "commission_total": "0.00000000",
    }
    assert after == {
        **before,
        "status": "superseded",
        "close_reason": "phantom_superseded",
        "pnl_unknown": True,
    }


class _SqliteAdapter:
    def __init__(self, engine):
        self.engine = engine

    def _ensure_connected(self):
        return self.engine


def test_the_dry_run_pair_is_accepted_by_the_real_repository():
    """The script's dry-run before/after must equal what supersede_position builds, or apply fails."""
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE positions (id INTEGER PRIMARY KEY, position_id TEXT, status TEXT,"
                " close_reason TEXT, pnl_unknown INTEGER DEFAULT 0, pnl TEXT, pnl_pct TEXT,"
                " pnl_after_fees TEXT, commission_total TEXT, final_commission TEXT,"
                " entry_price TEXT, exit_price TEXT, quantity TEXT)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE ledger_adjustments (chain_position INTEGER PRIMARY KEY"
                " AUTOINCREMENT, adjustment_id TEXT NOT NULL UNIQUE, applied_at TEXT NOT NULL,"
                " applied_by TEXT NOT NULL, approved_by TEXT NOT NULL, target_table TEXT NOT NULL,"
                " target_key TEXT NOT NULL, `before` TEXT NOT NULL, `after` TEXT NOT NULL,"
                " reason_code TEXT NOT NULL, evidence_ref TEXT NOT NULL, run_mode TEXT NOT NULL,"
                " dry_run_adjustment_id TEXT, prev_hash TEXT, row_hash TEXT NOT NULL)"
            )
        )
        # MySQL keeps DECIMAL(…, 8); the repository reads it back as format(Decimal, "f").
        connection.execute(
            text(
                "INSERT INTO positions (id, position_id, status, close_reason, pnl_unknown,"
                " commission_total, entry_price, quantity) VALUES (1, 'p1', 'open', NULL, 0,"
                " '0.00000000', '457.52000000', '0.23856968')"
            )
        )
    repo = LedgerAdjustmentsRepository(_SqliteAdapter(engine), None)
    row = _row(1)
    before, after = script.before_after(row)
    dry_run_id = str(uuid4())
    repo.insert_adjustment(
        {
            "adjustment_id": dry_run_id,
            "applied_at": datetime.now(UTC),
            "applied_by": "operator:supervisor",
            "approved_by": "owner",
            "target_table": "positions",
            "target_key": "1",
            "before": before,
            "after": after,
            "reason_code": "phantom_superseded",
            "evidence_ref": "test",
            "run_mode": "dry_run",
            "dry_run_adjustment_id": None,
        }
    )

    result = repo.supersede_position(
        {
            "id": 1,
            "expected_before": {"status": "open", "position_id": "p1"},
            "reason_code": "phantom_superseded",
            "evidence_ref": "test",
            "applied_by": "operator:supervisor",
            "approved_by": "owner",
            "dry_run_adjustment_id": dry_run_id,
            "adjustment_id": str(uuid4()),
            "applied_at": datetime.now(UTC),
        }
    )

    assert result["status"] == "superseded"
    with engine.begin() as connection:
        stored = connection.execute(
            text("SELECT status, pnl_unknown FROM positions")
        ).first()
    assert tuple(stored) == ("superseded", 1)
