"""Fill-triggered live realized P&L per strategy (petrosa-data-manager#994 step 3)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from data_manager.services.strategy_realized_live import (
    RealizedLiveRefresh,
    apply_live_overlay,
)
from data_manager.services.strategy_stats_exchange import strategy_pnl_report
from data_manager.services.strategy_stats_snapshot_store import COLLECTION

pytestmark = pytest.mark.asyncio

END = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


class Clock:
    """Simulated time: sleeping moves it, nothing waits for real."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _db(delta=5.0, events=2, with_pnl=1):
    snapshots, events_coll = MagicMock(), MagicMock()
    snapshots.find_one = AsyncMock(
        return_value={"_id": "snap", "window": {"end": END.isoformat()}}
    )
    snapshots.update_one = AsyncMock()
    cursor = MagicMock()
    cursor.to_list = AsyncMock(
        return_value=[{"delta": delta, "events": events, "with_pnl": with_pnl}]
    )
    events_coll.aggregate = MagicMock(return_value=cursor)
    adapter = SimpleNamespace(
        db={COLLECTION: snapshots, "execution_events": events_coll}
    )
    return SimpleNamespace(mongodb_adapter=adapter), snapshots, events_coll


def _fill(strategy="alpha", event_type="filled", closed_by=None):
    return SimpleNamespace(
        event_type=event_type,
        strategy_id=strategy,
        payload={"closed_by_strategy_id": closed_by} if closed_by else {},
    )


async def _drain(refresh: RealizedLiveRefresh) -> None:
    while refresh._tasks:
        await asyncio.gather(*refresh._tasks.values())


async def test_fill_updates_that_strategys_realized_within_60s_simulated():
    clock = Clock()
    db, snapshots, _ = _db(delta=5.0)
    refresh = RealizedLiveRefresh(db, clock=clock, sleep=clock.sleep)
    started = clock.now
    await refresh.on_persisted(_fill("alpha"))
    await _drain(refresh)
    assert clock.now - started <= 60
    assert refresh.flushes == 1
    update = snapshots.update_one.await_args.args[1]["$set"]["realized_live.alpha"]
    assert update["delta_usd"] == 5.0 and update["events_without_pnl"] == 1
    snapshot = {
        "window": {"end": END.isoformat()},
        "realized_live": {"alpha": update},
        "strategies": {"alpha": {"performance": {"realized_pnl": 10.0}}},
    }
    rows = {r["strategy_id"]: r for r in strategy_pnl_report(snapshot)["strategies"]}
    assert rows["alpha"]["realized_pnl_live_usd"] == 15.0
    assert rows["alpha"]["realized_pnl_usd"] == 10.0  # the #967 base is untouched
    assert (
        rows["alpha"]["net_pnl_usd"] is None
    )  # fixture has no net; overlay never writes it


async def test_debounce_one_refresh_per_strategy_per_window():
    clock = Clock()
    db, _, events_coll = _db()
    refresh = RealizedLiveRefresh(
        db, debounce_seconds=10, clock=clock, sleep=clock.sleep
    )
    await refresh.on_persisted(_fill("alpha"))
    await _drain(refresh)
    first_flush_at = clock.now
    for _ in range(5):  # a burst of fills right after the first refresh
        await refresh.on_persisted(_fill("alpha"))
    await _drain(refresh)
    assert refresh.flushes == 2  # the burst collapses into one more refresh
    assert events_coll.aggregate.call_count == 2
    assert clock.now - first_flush_at >= 10  # and it waited out the window


async def test_only_the_affected_strategy_is_refreshed_and_non_fills_are_ignored():
    clock = Clock()
    db, snapshots, _ = _db()
    refresh = RealizedLiveRefresh(db, clock=clock, sleep=clock.sleep)
    await refresh.on_persisted(_fill("alpha", event_type="placed"))
    await refresh.on_persisted(_fill("alpha", closed_by="beta"))
    await _drain(refresh)
    keys = [c.args[1]["$set"] for c in snapshots.update_one.await_args_list]
    assert [list(k) for k in keys] == [["realized_live.beta"]]


async def test_a_failed_refresh_does_not_raise_and_next_fill_retries():
    clock = Clock()
    db, snapshots, _ = _db()
    snapshots.update_one.side_effect = [RuntimeError("down"), None]
    refresh = RealizedLiveRefresh(db, clock=clock, sleep=clock.sleep)
    await refresh.on_persisted(_fill("alpha"))
    await _drain(refresh)
    assert refresh.flushes == 0
    await refresh.on_persisted(_fill("alpha"))
    await _drain(refresh)
    assert refresh.flushes == 1


async def test_overlay_skips_a_window_that_ends_before_the_snapshot():
    report = {
        "window_served": {"to": "2026-12-01T00:00:00+00:00"},
        "strategies": [{"strategy_id": "alpha", "realized_pnl_usd": 1.0}],
    }
    snapshot = {
        "window": {"end": END.isoformat()},
        "realized_live": {"alpha": {"strategy_id": "alpha", "delta_usd": 4.0}},
    }
    apply_live_overlay(report, snapshot)
    assert "realized_pnl_live_usd" not in report["strategies"][0]


async def test_flush_runs_the_real_pipeline_over_fake_rows():
    """The $match time bound, event filter and strategy filter, and the $group sums, run over real documents."""
    from mongomock_motor import AsyncMongoMockClient

    db = AsyncMongoMockClient()["t"]
    await db[COLLECTION].insert_one(
        {"_id": "snap", "computed_at": END, "window": {"end": END}}
    )
    before, after = END - timedelta(minutes=1), END + timedelta(minutes=1)

    def ev(ts, strategy="alpha", etype="filled", closed_by=None, **extra):
        return {
            "event_type": etype,
            "timestamp": ts,
            "strategy_id": strategy,
            "payload": {"closed_by_strategy_id": closed_by},
            **extra,
        }

    await db["execution_events"].insert_many(
        [
            ev(after, pnl=3.0),  # counted
            ev(after, etype="partial_fill", pnl=2.0),  # counted
            ev(after),  # counted, no pnl
            ev(before, pnl=100.0),  # before the window end: excluded
            ev(after, etype="placed", pnl=100.0),  # not a fill: excluded
            ev(after, strategy="beta", pnl=100.0),  # other strategy: excluded
            ev(after, strategy="beta", closed_by="alpha", pnl=10.0),  # counted
            ev(after, closed_by="beta", pnl=100.0),  # closed by another: excluded
        ]
    )
    real_events = db["execution_events"]

    class Events:
        """mongomock runs the real $match; it lacks $type, so the $group is checked by document and summed here."""

        def aggregate(self, pipeline):
            assert pipeline[1]["$group"]["with_pnl"] == {
                "$sum": {"$cond": [{"$ne": [{"$type": "$pnl"}, "missing"]}, 1, 0]}
            }
            assert pipeline[1]["$group"]["delta"] == {"$sum": {"$ifNull": ["$pnl", 0]}}

            async def to_list(_n):
                docs = await real_events.find(pipeline[0]["$match"]).to_list(None)
                if not docs:
                    return []
                return [
                    {
                        "delta": sum(d.get("pnl", 0) for d in docs),
                        "events": len(docs),
                        "with_pnl": sum(1 for d in docs if "pnl" in d),
                    }
                ]

            return SimpleNamespace(to_list=to_list)

    class Db:
        def __getitem__(self, name):
            return Events() if name == "execution_events" else db[name]

    refresh = RealizedLiveRefresh(
        SimpleNamespace(mongodb_adapter=SimpleNamespace(db=Db()))
    )
    assert await refresh.flush("alpha") is True
    stored = (await db[COLLECTION].find_one({"_id": "snap"}))["realized_live"]["alpha"]
    assert stored["delta_usd"] == 15.0
    assert stored["events"] == 4
    assert stored["events_without_pnl"] == 1
