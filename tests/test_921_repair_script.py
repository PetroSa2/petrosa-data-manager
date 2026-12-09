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
    db = AsyncMongoMockClient().t
    await db.strategy_positions.insert_one(dict(POS))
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
    assert (await db.strategy_positions.find_one({}))["status"] == "open"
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
    event = await db.execution_events.find_one({"_id": "28720847821:filled"})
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
            {"_id": "28720847821:filled", "symbol": "ETHUSDT", "decision_id": "dec1"},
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
