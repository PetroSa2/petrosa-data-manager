"""trade_count on the exchange-ground-truth path counts the rounds CIO counts (petrosa-data-manager#820)."""

from datetime import UTC, datetime, timedelta

import pytest

from data_manager.services.strategy_stats_exchange import (
    build_strategy_stats,
    compact_episodes,
    strategy_pnl_report,
)

END = datetime(2026, 12, 18, 7, 0, tzinfo=UTC)


def _ms(hours_ago: float) -> int:
    return int((END - timedelta(hours=hours_ago)).timestamp() * 1000)


def _ep(i, opened_hours_ago, closed_hours_ago, net, strategy):
    return {
        "episode": i,
        "status": "attributed",
        "strategy_id": strategy,
        "strategy_shares": {strategy: 1.0},
        "open_time_ms": _ms(opened_hours_ago),
        "close_time_ms": _ms(closed_hours_ago),
        "net_pnl": net,
        "realized_pnl": net + 0.1,
        "commission": 0.1,
        "fill_ids": [i],
        "ledger_rows": [],
    }


def _report():
    ground_truth = {
        "episodes": [
            _ep(1, 30, 20, 5.0, "a"),  # opened before the 24 h window, closed inside it
            _ep(2, 10, 5, -2.0, "a"),  # opened and closed inside
        ]
    }
    snapshot = {
        "computed_at": END.isoformat(),
        "window": {
            "start": (END - timedelta(days=30)).isoformat(),
            "end": END.isoformat(),
        },
        "strategies": build_strategy_stats(ground_truth, window_days=30),
        "episodes_compact": compact_episodes(ground_truth),
        "reconciliation": {"gap": 0.0},
    }
    return snapshot, strategy_pnl_report(
        snapshot, requested_from=END - timedelta(hours=24), requested_to=END
    )


def test_round_opened_before_the_window_is_not_counted_but_its_pnl_is_kept():
    _, report = _report()
    row = report["strategies"][0]
    assert row["trade_count"] == 1
    assert row["net_pnl_usd"] == pytest.approx(3.0)
    assert report["ledger"]["episodes"] == 2


def test_snapshot_without_open_time_counts_by_close_time():
    snapshot, _ = _report()
    for ep in snapshot["episodes_compact"]:
        ep.pop("open_time_ms", None)
    report = strategy_pnl_report(
        snapshot, requested_from=END - timedelta(hours=24), requested_to=END
    )
    assert report["strategies"][0]["trade_count"] == 2


async def _route_report(monkeypatch, counts):
    import data_manager.api.routes.strategy_performance as route
    from data_manager.services import strategy_stats_source

    snapshot, _ = _report()

    async def ground_truth(_db):
        return strategy_stats_source.GROUND_TRUTH

    class Store:
        def __init__(self, _adapter):
            pass

        async def latest(self):
            return snapshot

    async def round_counts(_mongo, _start, _end):
        if isinstance(counts, Exception):
            raise counts
        return counts

    monkeypatch.setattr(strategy_stats_source, "get_source", ground_truth)
    monkeypatch.setattr(route, "StrategyStatsSnapshotStore", Store)
    monkeypatch.setattr(route, "is_stale", lambda _s: False)
    monkeypatch.setattr(route, "_round_counts", round_counts)
    monkeypatch.setattr(
        route.api_module, "db_manager", type("D", (), {"mongodb_adapter": object()})()
    )
    monkeypatch.setattr(route, "_last_snapshot", None)
    return await route.get_strategy_performance(from_=END - timedelta(hours=24), to=END)


@pytest.mark.asyncio
async def test_scale_in_inside_window_counts_as_cio_counts_it(monkeypatch):
    # Episode 1 opened 30 h ago (before the window) and took a scale-in inside it: CIO's window-only replay sees a
    # round, the episode-open rule drops it. The route takes the count from the replay; P&L stays the episodes'.
    report = await _route_report(monkeypatch, {"a": (2, 1)})
    row = report["strategies"][0]
    assert row["trade_count"] == 2
    assert row["net_pnl_usd"] == pytest.approx(3.0)
    assert report["trade_count_source"] == "round_replay_window"


@pytest.mark.asyncio
async def test_failed_round_replay_keeps_the_episode_count(monkeypatch):
    report = await _route_report(monkeypatch, RuntimeError("boom"))
    assert report["strategies"][0]["trade_count"] == 1
    assert report["trade_count_source"] == "episodes_fallback"
