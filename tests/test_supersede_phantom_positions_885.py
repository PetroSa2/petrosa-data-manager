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


def test_a_pair_listed_only_in_phantom_rows_reads_as_flat():
    """Review of #929: flat pairs whose open quantity is within the tie-out's tolerance."""
    tieout = {
        **TIEOUT,
        "phantom_rows": [{"symbol": "XLMUSDT", "position_side": "LONG"}],
    }
    (decision,) = script.plan_supersessions([_row(7, symbol="XLMUSDT")], tieout)
    assert (decision.action, decision.reason) == ("supersede", "phantom_superseded")


NOW_MS = 1796057244303 + 600_000


def test_the_tieout_must_be_a_settled_snapshot_read_twice():
    ok = script.stable_tieout(
        {**TIEOUT, "exchange_positions": 4},
        {**TIEOUT, "exchange_positions": 4},
        "2026-10-01",
        NOW_MS,
    )
    assert ok["as_of_ms"] == 1796057244303
    cases = [
        ({**TIEOUT, "as_of_ms": 1}, TIEOUT, "changed between two reads"),
        (TIEOUT, {**TIEOUT, "exchange_positions": 3}, "changed between two reads"),
        ({**TIEOUT, "incomplete": True}, TIEOUT, "incomplete"),
    ]
    for first, second, message in cases:
        with pytest.raises(ValueError, match=message) as err:
            script.stable_tieout(first, second, "2026-10-01", NOW_MS)
        assert err.type is ValueError
    with pytest.raises(ValueError, match="too recent") as err:
        script.stable_tieout(TIEOUT, TIEOUT, "2026-10-01", TIEOUT["as_of_ms"] + 5_000)
    assert err.type is ValueError
    with pytest.raises(ValueError, match="older than the cutoff") as err:
        script.stable_tieout(TIEOUT, TIEOUT, "2026-12-31", NOW_MS)
    assert err.type is ValueError


def test_apply_only_the_reviewed_rows():
    fresh = script.plan_supersessions([_row(1), _row(2)], TIEOUT)
    reviewed = [{"id": 1, "action": "supersede"}, {"id": 2, "action": "supersede"}]
    assert script.approved_ids(reviewed, fresh) == [1, 2]
    with pytest.raises(ValueError, match="differs from the reviewed plan") as err:
        script.approved_ids([{"id": 1, "action": "supersede"}], fresh)
    assert err.type is ValueError


def test_apply_stops_at_the_first_failure(monkeypatch, tmp_path):
    rows = [_row(1), _row(2), _row(3)]
    plan = tmp_path / "plan.json"
    plan.write_text(
        '[{"id": 1, "action": "supersede"}, {"id": 2, "action": "supersede"},'
        ' {"id": 3, "action": "supersede"}]'
    )
    calls = []

    def fake_get(url, timeout=120):
        return {**TIEOUT, "exchange_positions": 4}

    def fake_post(url, body, timeout=60):
        calls.append(
            (url.rsplit("/api/v1/", 1)[1], body.get("id") or body.get("target_key"))
        )
        if url.endswith("/data/query"):
            return {
                "data": rows if body["filter"]["status"] == "open" else [],
                "pagination": {},
            }
        if url.endswith("/supersede") and body["id"] == 2:
            raise RuntimeError("409 position changed since dry_run")
        return (
            {"adjustment_id": "dry-1"}
            if url.endswith("/adjustments")
            else {"status": "superseded"}
        )

    monkeypatch.setattr(script, "_get", fake_get)
    monkeypatch.setattr(script, "_post", fake_post)
    monkeypatch.setattr(script, "MIN_SNAPSHOT_AGE_MS", 0)
    code = script.main(
        [
            "--dm-url",
            "http://dm",
            "--apply",
            "--plan",
            str(plan),
            "--approved-by",
            "owner",
        ]
    )

    assert code == 1
    writes = [c for c in calls if not c[0].startswith("data/query")]
    assert writes == [
        ("ledger/adjustments", "1"),
        ("ledger/positions/supersede", 1),
        ("ledger/adjustments", "2"),
        ("ledger/positions/supersede", 2),
    ]  # row 3 never touched


def test_the_gateway_identity_is_sent_only_as_a_pair(monkeypatch):
    monkeypatch.setattr(script, "SERVICE", "")
    monkeypatch.setattr(script, "TOKEN", "t")
    assert "Authorization" not in script._headers()
    monkeypatch.setattr(script, "SERVICE", "operator")
    headers = script._headers()
    assert headers["X-Petrosa-Service"] == "operator"
    assert headers["Authorization"] == "Bearer t"


def test_old_rows_go_when_recent_rows_account_for_the_exchange_position_exactly():
    """#885 follow-up: BTC SHORT holds 0.0684 on the exchange and the open rows since the
    cutoff add up to exactly 0.0684, so no pre-cutoff row can still be open."""
    recent = [
        {
            **_row(10, symbol="BTCUSDT", side="SHORT", created="2026-11-27T17:12:31"),
            "quantity": "0.0342",
        },
        {
            **_row(11, symbol="BTCUSDT", side="SHORT", created="2026-11-28T01:01:39"),
            "quantity": "0.0342",
        },
    ]
    old = _row(12, symbol="BTCUSDT", side="SHORT", created="2026-08-01T00:00:00")
    decisions = {
        d.id: d
        for d in script.plan_supersessions(
            [*recent, old], TIEOUT, live_ids={"p10", "p11"}
        )
    }
    assert (decisions[12].action, decisions[12].reason) == (
        "supersede",
        "phantom_superseded",
    )
    assert (
        "equals the open rows created since 2026-10-01 (0.0684, every one open"
        in decisions[12].evidence
    )
    assert decisions[10].action == decisions[11].action == "keep"  # recent rows stay


def test_a_held_pair_not_exactly_accounted_for_keeps_its_old_rows():
    recent = {
        **_row(10, symbol="BTCUSDT", side="SHORT", created="2026-11-27T17:12:31"),
        "quantity": "0.0600",
    }  # short of the exchange's 0.0684
    old = _row(12, symbol="BTCUSDT", side="SHORT", created="2026-08-01T00:00:00")
    decisions = {
        d.id: d
        for d in script.plan_supersessions([recent, old], TIEOUT, live_ids={"p10"})
    }
    assert (decisions[12].action, decisions[12].reason) == (
        "keep",
        "exchange_holds_position",
    )
    assert "open rows since 2026-10-01: 0.0600" in decisions[12].evidence


def _held_pair(**recent_overrides):
    recent = [
        {
            **_row(10, symbol="BTCUSDT", side="SHORT", created="2026-11-27T17:12:31"),
            "quantity": "0.0342",
        },
        {
            **_row(11, symbol="BTCUSDT", side="SHORT", created="2026-11-28T01:01:39"),
            "quantity": "0.0342",
            **recent_overrides,
        },
    ]
    old = _row(12, symbol="BTCUSDT", side="SHORT", created="2026-08-01T00:00:00")
    return [*recent, old]


def _old_decision(rows, live_ids=frozenset({"p10", "p11"}), tieout=TIEOUT):
    decisions = {
        d.id: d for d in script.plan_supersessions(rows, tieout, live_ids=set(live_ids))
    }
    return decisions[12]


def test_the_held_pair_rule_needs_every_recent_row_open_in_the_live_store():
    """Review of #930: a stale-open recent row could stand in for a truly open old row."""
    decision = _old_decision(_held_pair(), live_ids={"p10"})
    assert (decision.action, decision.reason) == ("keep", "exchange_holds_position")
    assert "not verifiable" in decision.evidence
    assert _old_decision(_held_pair(), live_ids=set()).action == "keep"
    without_store = script.plan_supersessions(_held_pair(), TIEOUT)  # live ids unknown
    assert {d.id: d.action for d in without_store}[12] == "keep"


def test_a_recent_row_created_after_the_snapshot_voids_the_held_pair_rule():
    """Review of #930: the snapshot could not include a row opened after it."""
    late = _held_pair(created_at="2026-12-01T00:00:00")
    assert _old_decision(late).action == "keep"


def test_a_partially_closed_recent_row_voids_the_held_pair_rule():
    """Its quantity may be the original size, so the sum is not the open quantity."""
    assert _old_decision(_held_pair(status="partially_closed")).action == "keep"


def test_a_recent_sum_above_the_exchange_keeps_the_old_rows():
    assert _old_decision(_held_pair(quantity="0.0400")).action == "keep"


def test_a_recent_row_without_a_position_id_never_matches_the_live_store():
    rows = _held_pair(position_id="")
    assert _old_decision(rows, live_ids={"p10", "", "None"}).action == "keep"
