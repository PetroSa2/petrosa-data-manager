"""petrosa-data-manager#1050: audited P&L correction of closed rows and past-day daily_pnl adjustment."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from data_manager.api import gateway_auth
from data_manager.api.app import create_app
from data_manager.api.routes import position_corrections as module
from data_manager.db.repositories.trading_state_repository import TradingStateRepository

TE = {"X-Petrosa-Service": "tradeengine", "Authorization": "Bearer te-secret"}
OTHER = {"X-Petrosa-Service": "cio", "Authorization": "Bearer cio-secret"}
BODY = {
    "exit_price": 101.5,
    "pnl": -1.5,
    "pnl_after_fees": -1.6,
    "final_commission": 0.1,
    "fee_status": "exchange",
    "fee_asset": "USDT",
    "correction_source": "backfill_927",
    "evidence": {"order_ids": [1, 2]},
}
PAST = "2020-01-02"


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("PETROSA_TRADING_MYSQL_COPY_ENABLED", "true")
    monkeypatch.setenv("DM_AUTH_MODE", "audit")
    monkeypatch.setenv(
        "DM_SERVICE_TOKENS",
        json.dumps({"tradeengine": "te-secret", "cio": "cio-secret"}),
    )
    gateway_auth._settings.cache_clear()
    database: Any = AsyncMongoMockClient().d1050
    mongo: Any = SimpleNamespace(db=database, _prepare_for_bson=lambda value: value)
    real = TradingStateRepository(None, mongo)
    monkeypatch.setattr(module, "_repo", lambda: real)
    monkeypatch.setattr(module, "_schedule_mysql_copy", lambda *args: None)
    yield database
    gateway_auth._settings.cache_clear()


@pytest.fixture
def client(db):
    return TestClient(create_app())


def _post(client, position_id="p1", headers=TE, query="", **change):
    return client.post(
        f"/api/v1/trading/positions/{position_id}/pnl-correction{query}",
        json={**BODY, **change},
        headers=headers,
    )


async def _seed(db, **row):
    await db.positions.insert_one(
        {"position_id": "p1", "status": "closed", "pnl_unknown": True, **row}
    )


async def _row(db):
    return await db.positions.find_one({"position_id": "p1"})


@pytest.mark.asyncio
async def test_eligible_row_is_corrected_and_audited(db, client, caplog):
    await _seed(db, pnl=None, exit_price=None)
    with caplog.at_level("INFO"):
        response = _post(client)
    assert response.status_code == 200
    assert response.json()["verdict"] == "applied"
    row = await _row(db)
    assert (row["exit_price"], row["pnl"], row["pnl_after_fees"]) == (101.5, -1.5, -1.6)
    assert row["pnl_unknown"] is False
    # e) the corrected closed row is queued for a new MySQL copy version (the copy updates existing rows).
    assert row["_mysql_copy_pending"] is True and row["_mysql_copy_version"] == 1
    audit = await db.position_corrections.find_one({"_id": "p1:backfill_927"})
    assert audit["before"]["pnl"] is None and audit["after"]["pnl"] == -1.5
    assert audit["caller"] == "tradeengine" and audit["evidence"] == BODY["evidence"]
    assert any("position_pnl_correction" in m for m in caplog.messages)


@pytest.mark.asyncio
async def test_dry_run_writes_nothing(db, client):
    await _seed(db, pnl=None)
    response = _post(client, query="?dry_run=true")
    assert response.status_code == 200
    assert response.json()["verdict"] == "would_apply"
    assert response.json()["after"]["pnl"] == -1.5
    assert (await _row(db)).get("exit_price") is None
    assert await db.position_corrections.count_documents({}) == 0
    assert await db.trading_state_mysql_sequences.count_documents({}) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_price", [None, 0, 0.0])
async def test_known_pnl_is_refused_even_with_missing_exit_price(
    db, client, exit_price
):
    """a) Eligibility is P&L unknown only."""
    await _seed(db, pnl=-3.0, pnl_unknown=False, exit_price=exit_price)
    response = _post(client)
    assert response.status_code == 409
    row = await _row(db)
    assert row["pnl"] == -3.0 and row["exit_price"] == exit_price
    assert await db.position_corrections.count_documents({}) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["open", "partially_closed", "superseded"])
async def test_not_closed_row_is_refused(db, client, status):
    await _seed(db, status=status, pnl=None)
    assert _post(client).status_code == 409
    assert "exit_price" not in await _row(db)


@pytest.mark.asyncio
async def test_missing_row_is_404(db, client):
    assert _post(client, position_id="nope").status_code == 404


@pytest.mark.asyncio
async def test_same_values_rerun_is_noop_and_different_values_is_409(db, client):
    """b) Same source and values: 200 no-op. Same source, other values: 409, never overwritten."""
    await _seed(db, pnl=None)
    assert _post(client).json()["verdict"] == "applied"
    version = (await _row(db))["_mysql_copy_version"]
    again = _post(client)
    assert again.status_code == 200 and again.json()["verdict"] == "noop"
    assert (await _row(db))["_mysql_copy_version"] == version
    assert await db.position_corrections.count_documents({}) == 1
    different = _post(client, pnl=-9.0, pnl_after_fees=-9.1)
    assert different.status_code == 409
    assert (await _row(db))["pnl"] == -1.5
    other_source = _post(client, correction_source="other")
    assert other_source.status_code == 409
    assert (await _row(db))["pnl"] == -1.5


@pytest.mark.asyncio
async def test_lost_row_write_after_audit_is_finished_by_retry(db, client):
    await _seed(db, pnl=None)
    await db.position_corrections.insert_one(
        {
            "_id": "p1:backfill_927",
            "evidence": BODY["evidence"],
            "before": {"exit_price": None, "pnl": None, "pnl_unknown": True},
            "after": {
                "exit_price": 101.5,
                "pnl": -1.5,
                "pnl_after_fees": -1.6,
                "final_commission": 0.1,
                "fee_status": "exchange",
                "fee_asset": "USDT",
                "pnl_unknown": False,
            },
        }
    )
    response = _post(client)
    assert response.status_code == 200 and response.json()["verdict"] == "applied"
    assert (await _row(db))["pnl"] == -1.5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"pnl_after_fees": -1.0},  # c) must equal pnl - final_commission
        {"final_commission": None},  # after-fees without a commission
        {"exit_price": 0},
        {"exit_price": -1},
        {"pnl": None},
        {"disallowed_field": 1},
        {"status": "open"},
        {"correction_source": ""},
        {"evidence": {"$bad": 1}},
    ],
)
async def test_invalid_bodies_are_422_and_write_nothing(db, client, change):
    await _seed(db, pnl=None)
    assert _post(client, **change).status_code == 422
    assert (await _row(db)).get("exit_price") is None
    assert await db.position_corrections.count_documents({}) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Petrosa-Service": "tradeengine"},
        {"X-Petrosa-Service": "tradeengine", "Authorization": "Bearer wrong"},
        OTHER,
    ],
)
async def test_unverified_or_other_callers_get_403(db, client, headers):
    await _seed(db, pnl=None)
    assert _post(client, headers=headers).status_code == 403
    assert (await _row(db)).get("exit_price") is None
    assert await db.position_corrections.count_documents({}) == 0


@pytest.mark.asyncio
async def test_patch_open_only_rule_is_unchanged(db):
    from fastapi import HTTPException

    from data_manager.api.routes import trading_state

    await _seed(db, pnl=None)
    real = module._repo()
    trading_state_repo = trading_state._repo
    trading_state._repo = lambda: real
    try:
        with pytest.raises(HTTPException) as error:
            await trading_state.patch_position(
                "p1", trading_state.TradingDocument.model_validate({"pnl": 1.0})
            )
    finally:
        trading_state._repo = trading_state_repo
    assert error.value.status_code == 404


# ---- daily_pnl adjustment -------------------------------------------------------------------------------------


def _adjust(client, day=PAST, headers=TE, query="", **change):
    body = {
        "adjustment_id": "adj-927-1",
        "delta": -59.09,
        "expected_current": 10.0,
        "reason": "te#927 backfill",
        "evidence": {"rows": 43},
        **change,
    }
    return client.post(
        f"/api/v1/trading/daily-pnl/{day}/adjustment{query}",
        json=body,
        headers=headers,
    )


async def _day(db, day=PAST, value=10.0):
    await db.daily_pnl.insert_one({"date": day, "daily_pnl": value})


@pytest.mark.asyncio
async def test_adjustment_applies_with_audit(db, client):
    await _day(db)
    response = _adjust(client)
    assert response.status_code == 200 and response.json()["verdict"] == "applied"
    row = await db.daily_pnl.find_one({"date": PAST})
    assert row["daily_pnl"] == pytest.approx(10.0 - 59.09)
    assert row["_mysql_copy_pending"] is True
    audit = await db.daily_pnl_adjustments.find_one({"_id": "adj-927-1"})
    assert audit["expected_current"] == 10.0 and audit["delta"] == -59.09


@pytest.mark.asyncio
async def test_adjustment_compare_and_set_conflict_is_409(db, client):
    await _day(db, value=11.0)
    assert _adjust(client).status_code == 409
    assert (await db.daily_pnl.find_one({"date": PAST}))["daily_pnl"] == 11.0
    assert await db.daily_pnl_adjustments.count_documents({}) == 0


@pytest.mark.asyncio
async def test_adjustment_retry_after_lost_reply_is_not_applied_twice(db, client):
    """d) Same adjustment_id: second call is a visible no-op."""
    await _day(db)
    assert _adjust(client).json()["verdict"] == "applied"
    again = _adjust(client)
    assert again.status_code == 200 and again.json()["verdict"] == "noop"
    assert (await db.daily_pnl.find_one({"date": PAST}))["daily_pnl"] == pytest.approx(
        10.0 - 59.09
    )
    assert await db.daily_pnl_adjustments.count_documents({}) == 1
    reused = _adjust(client, delta=-1.0)
    assert reused.status_code == 409


@pytest.mark.asyncio
async def test_adjustment_refuses_current_and_future_utc_day(db, client):
    today = datetime.now(UTC).date().isoformat()
    await _day(db, day=today)
    assert _adjust(client, day=today).status_code == 422
    assert _adjust(client, day="2999-01-01").status_code == 422
    assert (await db.daily_pnl.find_one({"date": today}))["daily_pnl"] == 10.0
    assert await db.daily_pnl_adjustments.count_documents({}) == 0


@pytest.mark.asyncio
async def test_adjustment_dry_run_writes_nothing(db, client):
    await _day(db)
    response = _adjust(client, query="?dry_run=true")
    assert response.json()["verdict"] == "would_apply"
    assert response.json()["after"] == pytest.approx(10.0 - 59.09)
    assert (await db.daily_pnl.find_one({"date": PAST}))["daily_pnl"] == 10.0
    assert await db.daily_pnl_adjustments.count_documents({}) == 0


@pytest.mark.asyncio
async def test_adjustment_missing_day_is_404_and_wrong_caller_403(db, client):
    assert _adjust(client).status_code == 404
    await _day(db)
    assert _adjust(client, headers=OTHER).status_code == 403
    assert _adjust(client, headers={}).status_code == 403
    assert (await db.daily_pnl.find_one({"date": PAST}))["daily_pnl"] == 10.0


@pytest.mark.asyncio
async def test_noop_retry_needs_row_to_still_match_audit(db, client):
    await _seed(db, pnl=None)
    assert _post(client).json()["verdict"] == "applied"
    await db.positions.update_one({"position_id": "p1"}, {"$set": {"pnl": -7.0}})
    assert _post(client).status_code == 409
    assert (await _row(db))["pnl"] == -7.0


@pytest.mark.asyncio
async def test_position_replay_with_other_evidence_is_409(db, client):
    await _seed(db, pnl=None)
    assert _post(client).json()["verdict"] == "applied"
    assert _post(client, evidence={"order_ids": [9]}).status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"reason": "other"}, {"evidence": {"rows": 1}}])
async def test_adjustment_replay_with_other_reason_or_evidence_is_409(
    db, client, change
):
    await _day(db)
    assert _adjust(client).json()["verdict"] == "applied"
    assert _adjust(client, **change).status_code == 409
    assert await db.daily_pnl_adjustments.count_documents({}) == 1


@pytest.mark.asyncio
async def test_replay_with_row_changed_after_audit_is_409(db, client):
    """A PUT changed the exit price after the audit was written: the replay must not overwrite it."""
    await _seed(db, pnl=None, exit_price=None)
    await db.position_corrections.insert_one(
        {
            "_id": "p1:backfill_927",
            "evidence": BODY["evidence"],
            "before": {"exit_price": None, "pnl": None, "pnl_unknown": True},
            "after": {
                "exit_price": 101.5,
                "pnl": -1.5,
                "pnl_after_fees": -1.6,
                "final_commission": 0.1,
                "fee_status": "exchange",
                "fee_asset": "USDT",
                "pnl_unknown": False,
            },
        }
    )
    await db.positions.update_one(
        {"position_id": "p1"}, {"$set": {"exit_price": 99.0, "final_commission": 0.5}}
    )
    assert _post(client).status_code == 409
    row = await _row(db)
    assert row["exit_price"] == 99.0 and row["pnl_unknown"] is True
    assert await db.trading_state_mysql_sequences.count_documents({}) == 0
