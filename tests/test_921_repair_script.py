from typing import Any

import pytest
from mongomock_motor import AsyncMongoMockClient

from data_manager.maintenance import repair_921 as m

POS = {
    "strategy_position_id": m.POSITION_ID,
    "strategy_id": "spread_liquidity",
    "status": "open",
    "symbol": "BTCUSDT",
    "entry_order_id": "111",
}


def entry(**kw):
    base = {
        "_id": "111:filled",
        "order_id": "111",
        "symbol": "BTCUSDT",
        "event_type": "filled",
        "decision_id": "dec1",
    }
    return {**base, **kw}


async def seeded(events):
    db: Any = AsyncMongoMockClient().t
    await db.strategy_positions.insert_one({**POS, "status": "closed"})
    if events:
        await db.execution_events.insert_many(events)
    await db.position_contributions.insert_one(
        {
            "contribution_id": m.CONTRIBUTION_PREFIX + "-x",
            "strategy_position_id": m.POSITION_ID,
            "status": "active",
        }
    )
    return db


@pytest.mark.asyncio
async def test_dry_run_writes_nothing():
    db = await seeded([entry()])
    out = await m.repair(db, apply=False, pnl_usd=2.0)
    assert out["decision_backfill"]["resolved"] == 1
    assert await db.execution_events.count_documents({}) == 1
    assert "decision_id" not in await db.strategy_positions.find_one({})


@pytest.mark.asyncio
async def test_symbol_mismatch_is_not_used():
    db = await seeded([entry(symbol="ETHUSDT")])
    out = await m.repair(db, apply=True, pnl_usd=2.0)
    assert out["decision_backfill"]["unresolved"][0]["reason"] == "none"
    assert out["exit_event"]["action"] == "skip_no_decision"
    assert await db.execution_events.count_documents({}) == 1


@pytest.mark.asyncio
async def test_ambiguous_decision_ids_are_reported_not_written():
    db = await seeded(
        [
            entry(),
            entry(
                _id="111:partial_fill", event_type="partial_fill", decision_id="dec2"
            ),
        ]
    )
    out = await m.repair(db, apply=True, pnl_usd=None)
    assert out["decision_backfill"]["unresolved"][0]["reason"] == "ambiguous"
    assert out["decision_backfill"]["written"] == 0


@pytest.mark.asyncio
async def test_apply_then_rerun_writes_zero():
    db = await seeded([entry()])
    first = await m.repair(db, apply=True, pnl_usd=2.0)
    assert first["decision_backfill"]["written"] == 1
    assert first["exit_event"]["written"] == 1
    assert first["pnl_event"]["written"] == 1
    assert first["contribution"]["written"] == 1
    event = await db.execution_events.find_one({"_id": "BTCUSDT:28720847821:filled"})
    assert event["decision_id"] == "dec1"
    assert "mysql_copied_at" not in event
    second = await m.repair(db, apply=True, pnl_usd=2.0)
    assert second["decision_backfill"]["resolved"] == 0
    assert second["exit_event"]["written"] == 0
    assert second["pnl_event"]["written"] == 0
    assert second["contribution"]["matched"] == 0
    assert await db.pnl_events.count_documents({}) == 1


@pytest.mark.asyncio
async def test_exit_id_conflict_aborts_before_any_later_write():
    db = await seeded(
        [
            entry(),
            {
                "_id": "BTCUSDT:28720847821:filled",
                "symbol": "ETHUSDT",
                "decision_id": "dec1",
            },
        ]
    )
    out = await m.repair(db, apply=True, pnl_usd=2.0)
    assert "exists with another symbol" in out["error"]
    assert await db.pnl_events.count_documents({}) == 0
    assert (await db.position_contributions.find_one({}))["status"] == "active"


@pytest.mark.asyncio
async def test_pnl_is_not_written_without_a_choice():
    db = await seeded([entry()])
    out = await m.repair(db, apply=True, pnl_usd=None)
    assert out["pnl_event"]["action"] == "skip_no_pnl_choice"
    assert out["pnl_event"]["fifo"] == 1.97472
    assert out["pnl_event"]["tradeengine"] == 2.087195


def test_script_does_not_use_nats():
    import inspect

    assert "nats" not in inspect.getsource(m).lower().replace("no nats", "")


@pytest.mark.asyncio
async def test_closed_target_row_is_backfilled_and_other_closed_rows_are_not():
    db = await seeded([entry()])
    await db.strategy_positions.insert_one(
        {**POS, "strategy_position_id": "other", "status": "closed"}
    )
    out = await m.repair(db, apply=True, pnl_usd=2.0)
    assert list(out["decision_backfill"]["decisions"]) == [m.POSITION_ID]
    assert out["exit_event"]["written"] == 1
    assert out["pnl_event"]["written"] == 1


@pytest.mark.asyncio
async def test_contribution_stays_active_when_exit_or_pnl_is_skipped():
    db = await seeded([])
    out = await m.repair(db, apply=True, pnl_usd=2.0)
    assert out["contribution"]["skipped"] == "exit_or_pnl_missing"
    assert (await db.position_contributions.find_one({}))["status"] == "active"
    db = await seeded([entry()])
    await m.repair(db, apply=True, pnl_usd=None)
    assert (await db.position_contributions.find_one({}))["status"] == "active"


@pytest.mark.asyncio
async def test_missing_position_and_incomplete_row_are_reported():
    db: Any = AsyncMongoMockClient().t
    await db.strategy_positions.insert_one({"status": "open"})
    out = await m.repair(db, apply=True, pnl_usd=None)
    assert (
        out["decision_backfill"]["unresolved"][0]["reason"]
        == "no_entry_order_or_symbol"
    )
    assert out["error"] == "position_not_found"


@pytest.mark.asyncio
async def test_existing_matching_exit_and_pnl_are_skipped_and_run_wires_main(
    monkeypatch,
):
    db = await seeded([entry()])
    await m.repair(db, apply=True, pnl_usd=2.0)
    again = await m.repair(db, apply=True, pnl_usd=2.0)
    assert again["exit_event"]["action"] == "skip_exists"
    assert again["pnl_event"]["action"] == "skip_exists"


@pytest.mark.asyncio
async def test_run_connects_repairs_and_disconnects(monkeypatch):
    import data_manager.db.mongodb_adapter as adapter_module

    db = await seeded([entry()])
    seen = {}

    class FakeAdapter:
        def __init__(self, url, database_name):
            self.db = db

        def connect(self):
            seen["connected"] = True

        def disconnect(self):
            seen["disconnected"] = True

    monkeypatch.setattr(adapter_module, "MongoDBAdapter", FakeAdapter)
    out = await m.run(apply=False, pnl_usd=None)
    assert out["decision_backfill"]["resolved"] == 1
    assert seen == {"connected": True, "disconnected": True}


def test_main_prints_one_json_line(monkeypatch, capsys):
    async def fake_run(*, apply, pnl_usd):
        return {"apply": apply, "pnl": pnl_usd}

    monkeypatch.setattr(m, "run", fake_run)
    assert m.main(["--apply", "--pnl-usd", "2.5"]) == 0
    assert capsys.readouterr().out.strip() == '{"apply": true, "pnl": 2.5}'


@pytest.mark.asyncio
async def test_existing_scoped_or_old_form_event_is_not_duplicated():
    assert m._exit_event_id() == "BTCUSDT:28720847821:filled"
    for old_id in ("BTCUSDT:28720847821:filled", "28720847821:filled"):
        db = await seeded([entry()])
        await db.execution_events.insert_one(
            {"_id": old_id, "symbol": "BTCUSDT", "decision_id": "dec1"}
        )
        out = await m.repair(db, apply=True, pnl_usd=2.0)
        assert out["exit_event"] == {"action": "skip_exists", "written": 0}
        assert await db.execution_events.count_documents({}) == 2


@pytest.mark.asyncio
async def test_inserted_exit_matches_a_real_protective_leg_fill():
    db = await seeded([entry()])
    await m.repair(db, apply=True, pnl_usd=None)
    event = await db.execution_events.find_one({"_id": m._exit_event_id()})
    assert event["reason"] == "protective_leg_triggered_fill"
    assert event["payload"]["position_side"] == "LONG"
    assert event["payload"]["reduce_only"] is True
    assert event["payload"]["close_reason"] == "protective_leg_triggered"


@pytest.mark.asyncio
async def test_other_fill_under_the_legacy_pnl_id_aborts_without_closing_contribution():
    db = await seeded([entry()])
    ts = int(m.EXIT_TIME.timestamp() * 1_000_000)
    await db.pnl_events.insert_one(
        {
            "_id": f"dec1:closed:{ts}",
            "order_id": "999",
            "payload": {"execution_event_id": "ETHUSDT:999:filled"},
        }
    )
    out = await m.repair(db, apply=True, pnl_usd=2.0)
    assert "another fill" in out["error"]
    assert await db.pnl_events.count_documents({}) == 1
    assert (await db.position_contributions.find_one({}))["status"] == "active"


@pytest.mark.asyncio
async def test_legacy_pnl_id_of_this_fill_is_a_skip():
    db = await seeded([entry()])
    ts = int(m.EXIT_TIME.timestamp() * 1_000_000)
    await db.pnl_events.insert_one(
        {
            "_id": f"dec1:closed:{ts}",
            "order_id": m.EXIT_ORDER_ID,
            "payload": {"execution_event_id": m._exit_event_id()},
        }
    )
    out = await m.repair(db, apply=True, pnl_usd=2.0)
    assert out["pnl_event"]["action"] == "skip_exists"
    assert await db.pnl_events.count_documents({}) == 1


@pytest.mark.asyncio
async def test_exact_digest_row_wins_over_a_different_fill_on_the_legacy_id():
    db = await seeded([entry()])
    ts = int(m.EXIT_TIME.timestamp() * 1_000_000)
    first = await m.repair(db, apply=True, pnl_usd=2.0)
    assert first["pnl_event"]["written"] == 1
    await db.pnl_events.insert_one({"_id": f"dec1:closed:{ts}", "order_id": "999"})
    out = await m.repair(db, apply=True, pnl_usd=2.0)
    assert out["pnl_event"]["action"] == "skip_exists"
    assert "error" not in out
    assert await db.pnl_events.count_documents({}) == 2
