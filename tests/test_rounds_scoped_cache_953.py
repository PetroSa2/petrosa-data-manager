"""petrosa-data-manager#953, #985: a strategy rounds window other than 30 days never waits for the slow compute."""

from __future__ import annotations

import asyncio
import logging
from time import monotonic
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import data_manager.api.app as api_module
from data_manager.api.routes import analysis

STRATEGY = "order_flow_imbalance"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    analysis._ROUND_SCOPED_CACHE.clear()
    analysis._ROUND_SCOPED_IN_FLIGHT.clear()
    analysis._ROUND_SCOPED_PARTIAL_STREAK.clear()
    monkeypatch.setattr(analysis, "_ROUND_SCOPED_COLD_WAIT_SECONDS", 0.05)
    yield
    analysis._ROUND_SCOPED_CACHE.clear()
    analysis._ROUND_SCOPED_IN_FLIGHT.clear()
    analysis._ROUND_SCOPED_PARTIAL_STREAK.clear()


def _slow_compute(monkeypatch, delay, calls):
    async def compute(db_manager, strategy_id, window_days, **kwargs):
        calls.append((strategy_id, window_days))
        await asyncio.sleep(delay)
        return {"status": "ok", "strategies": {strategy_id: {}}, "metadata": {}}

    monkeypatch.setattr(analysis, "compute_closed_rounds", compute)
    monkeypatch.setattr(api_module, "report_precomputer", None, raising=False)


@pytest.mark.asyncio
async def test_a_slow_cold_window_answers_warming_within_budget_then_serves_cache(
    monkeypatch,
):
    calls = []
    _slow_compute(monkeypatch, 0.3, calls)
    started = monotonic()
    with pytest.raises(HTTPException) as cold:
        await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert monotonic() - started < 0.25
    assert cold.value.status_code == 503
    assert cold.value.detail == "report_warming"

    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    started = monotonic()
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert monotonic() - started < 0.05
    assert body["strategies"] == {STRATEGY: {}}
    assert body["metadata"]["stale"] is False
    assert calls == [(STRATEGY, 90.0)]  # one compute for both requests


@pytest.mark.asyncio
async def test_a_stale_entry_is_served_at_once_and_refreshed_in_the_background(
    monkeypatch,
):
    calls = []
    _slow_compute(monkeypatch, 0.2, calls)
    analysis._ROUND_SCOPED_CACHE[(STRATEGY, 90.0)] = (
        monotonic() - 1_000,
        {"status": "ok", "strategies": {"old": {}}, "metadata": {}},
    )
    started = monotonic()
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert monotonic() - started < 0.1
    assert body["strategies"] == {"old": {}}
    assert body["metadata"]["stale"] is True
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    assert analysis._ROUND_SCOPED_CACHE[(STRATEGY, 90.0)][1]["strategies"] == {
        STRATEGY: {}
    }


@pytest.mark.asyncio
async def test_the_30_day_reads_are_not_cached(monkeypatch):
    calls = []
    _slow_compute(monkeypatch, 0, calls)
    await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=30.0)
    await analysis.get_closed_rounds(strategy_id=None, window_days=30.0)
    assert calls == [(STRATEGY, 30.0), (None, 30.0)]
    assert analysis._ROUND_SCOPED_CACHE == {}


class _Flat:
    """A collection that ignores the filter and returns its rows (the live read uses flat filters)."""

    def __init__(self, rows, delay=0.0):
        self.rows, self.delay = rows, delay

    def find(self, query, projection=None):
        return _Cursor(self.rows, self.delay)


class _Cursor:
    def __init__(self, rows, delay):
        self.rows, self.delay = rows, delay

    def sort(self, *a):
        return self

    def limit(self, *a):
        return self

    async def to_list(self, length=None):
        await asyncio.sleep(self.delay)
        return list(self.rows)


@pytest.mark.asyncio
async def test_a_hung_live_read_logs_the_exception_type_and_the_request_returns(
    monkeypatch, caplog
):
    """The live closed-order read hangs: the log names TimeoutError (its message is empty) and the report is partial."""
    import data_manager.db.repositories.ledger_repository as ledger_module

    class Repo:
        def __init__(self, *a):
            pass

        def round_exchange_history(self):
            return {"cut_over_ms": None, "snapshots": []}

        def round_overlay_snapshot(self):
            return {"as_of_ms": 1, "rows": []}

        def closed_entry_order_ids(self):
            return set()

        async def live_closed_entry_order_ids(self):
            await asyncio.sleep(5)

    monkeypatch.setattr(ledger_module, "LedgerRepository", Repo)
    monkeypatch.setattr(analysis, "_LIVE_CLOSED_IDS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mongodb = SimpleNamespace(db={"execution_events": _Flat([])})
    api_module.db_manager = SimpleNamespace(mongodb_adapter=mongodb, mysql_adapter=None)
    api_module.db_manager.mysql_adapter = object()
    monkeypatch.setattr(
        analysis,
        "_read_round_fills_mysql",
        lambda *a, **k: [],
    )
    try:
        with caplog.at_level(logging.WARNING):
            started = monotonic()
            report = await analysis.compute_closed_rounds(
                api_module.db_manager, STRATEGY, 90.0
            )
    finally:
        api_module.db_manager = None
    assert monotonic() - started < 2
    assert report["status"] == "partial"
    assert any(
        "orphan overlay inputs unavailable: TimeoutError:" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_each_window_is_its_own_cache_key(monkeypatch):
    calls = []
    _slow_compute(monkeypatch, 0, calls)
    for window in (60.0, 90.0):
        await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=window)
        await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
        await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=window)
    assert sorted(calls) == [(STRATEGY, 60.0), (STRATEGY, 90.0)]
    assert set(analysis._ROUND_SCOPED_CACHE) == {(STRATEGY, 60.0), (STRATEGY, 90.0)}


@pytest.mark.asyncio
async def test_concurrent_cold_reads_share_one_compute(monkeypatch):
    calls = []
    _slow_compute(monkeypatch, 0.2, calls)
    results = await asyncio.gather(
        *[
            analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
            for _ in range(3)
        ],
        return_exceptions=True,
    )
    assert all(isinstance(r, HTTPException) and r.status_code == 503 for r in results)
    assert calls == [(STRATEGY, 90.0)]


@pytest.mark.asyncio
async def test_the_entry_cap_evicts_the_oldest_entry(monkeypatch):
    calls = []
    _slow_compute(monkeypatch, 0, calls)
    monkeypatch.setattr(analysis, "_ROUND_SCOPED_CACHE_MAX_ENTRIES", 2)
    now = monotonic()
    analysis._ROUND_SCOPED_CACHE[("old", 90.0)] = (now - 20, {"metadata": {}})
    analysis._ROUND_SCOPED_CACHE[("mid", 90.0)] = (now - 10, {"metadata": {}})
    await analysis._refresh_scoped_rounds(("new", 90.0))
    assert set(analysis._ROUND_SCOPED_CACHE) == {("mid", 90.0), ("new", 90.0)}


@pytest.mark.asyncio
async def test_a_refresh_inside_a_full_cache_for_a_cached_key_keeps_other_entries(
    monkeypatch,
):
    calls = []
    _slow_compute(monkeypatch, 0, calls)
    monkeypatch.setattr(analysis, "_ROUND_SCOPED_CACHE_MAX_ENTRIES", 2)
    now = monotonic()
    analysis._ROUND_SCOPED_CACHE[("a", 90.0)] = (now - 20, {"metadata": {}})
    analysis._ROUND_SCOPED_CACHE[("b", 90.0)] = (now - 10, {"metadata": {}})
    await analysis._refresh_scoped_rounds(("b", 90.0))
    assert len(analysis._ROUND_SCOPED_CACHE) == 2
    assert set(analysis._ROUND_SCOPED_CACHE) == {("a", 90.0), ("b", 90.0)}


@pytest.mark.asyncio
async def test_a_partial_report_is_stale_after_the_partial_ttl_not_the_full_ttl(
    monkeypatch,
):
    calls = []
    _slow_compute(monkeypatch, 0.05, calls)
    for status, expected in (("partial", True), ("ok", False)):
        analysis._ROUND_SCOPED_CACHE.clear()
        analysis._ROUND_SCOPED_CACHE[(STRATEGY, 90.0)] = (
            monotonic() - 100,  # past 30 s, inside 300 s
            {"status": status, "metadata": {}},
        )
        body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
        assert body["metadata"]["stale"] is expected
        await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    assert len(calls) == 1  # only the partial one was refreshed


@pytest.mark.asyncio
async def test_an_entry_past_the_max_age_is_not_served(monkeypatch, caplog):
    calls = []
    _slow_compute(monkeypatch, 0.3, calls)
    analysis._ROUND_SCOPED_CACHE[(STRATEGY, 90.0)] = (
        monotonic() - analysis._ROUND_SCOPED_MAX_AGE_SECONDS - 1,
        {"status": "ok", "strategies": {"old": {}}, "metadata": {}},
    )
    with caplog.at_level(logging.WARNING):
        with pytest.raises(HTTPException) as exc:
            await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert exc.value.status_code == 503
    assert calls == [(STRATEGY, 90.0)]
    assert any("too old to serve" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_an_entry_just_inside_the_max_age_is_served_stale(monkeypatch):
    calls = []
    _slow_compute(monkeypatch, 0.05, calls)
    analysis._ROUND_SCOPED_CACHE[(STRATEGY, 90.0)] = (
        monotonic() - analysis._ROUND_SCOPED_MAX_AGE_SECONDS + 60,
        {"status": "ok", "strategies": {"old": {}}, "metadata": {}},
    )
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert body["strategies"] == {"old": {}}
    assert body["metadata"]["stale"] is True
    assert body["metadata"]["age_seconds"] > 3000
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())


@pytest.mark.asyncio
async def test_cold_keys_beyond_the_in_flight_cap_answer_429_and_are_not_computed(
    monkeypatch,
):
    calls = []
    _slow_compute(monkeypatch, 0.3, calls)
    cap = analysis._ROUND_SCOPED_MAX_IN_FLIGHT
    results = await asyncio.gather(
        *[
            analysis.get_closed_rounds(strategy_id=f"s{i}", window_days=90.0)
            for i in range(cap + 3)
        ],
        return_exceptions=True,
    )
    codes = sorted(r.status_code for r in results)
    assert codes == [429] * 3 + [503] * cap
    assert len(calls) == cap
    limited = next(r for r in results if r.status_code == 429)
    assert limited.headers["Retry-After"] == "30"
    # an already-running key is still joined, not rejected, while the cap is full
    with pytest.raises(HTTPException) as again:
        await analysis.get_closed_rounds(strategy_id="s0", window_days=90.0)
    assert again.value.status_code == 503


@pytest.mark.asyncio
async def test_the_cap_does_not_stop_a_stale_entry_being_served(monkeypatch):
    calls = []
    _slow_compute(monkeypatch, 0.2, calls)
    for i in range(analysis._ROUND_SCOPED_MAX_IN_FLIGHT):
        analysis._start_scoped_refresh((f"busy{i}", 90.0))
    analysis._ROUND_SCOPED_CACHE[(STRATEGY, 90.0)] = (
        monotonic() - 1000,
        {"status": "ok", "strategies": {"old": {}}, "metadata": {}},
    )
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert body["metadata"]["stale"] is True
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())


@pytest.mark.asyncio
async def test_warm_up_fills_the_cache_for_known_strategies_then_reads_hit(
    monkeypatch, caplog
):
    calls = []
    _slow_compute(monkeypatch, 0.01, calls)
    with caplog.at_level(logging.INFO):
        warmed = await analysis.warm_scoped_rounds(["a", "b"])
    assert warmed == 2
    assert calls == [("a", 90.0), ("b", 90.0)]
    assert any("warm-up done warmed=2 of 2" in r.getMessage() for r in caplog.records)
    body = await analysis.get_closed_rounds(strategy_id="a", window_days=90.0)
    assert body["metadata"]["stale"] is False
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_warm_up_warms_every_strategy_including_the_last_of_many(
    monkeypatch, caplog
):
    ids = [f"s{n:02d}" for n in range(19)] + [
        STRATEGY
    ]  # more than the old cut-off of 8
    calls = []
    _slow_compute(monkeypatch, 0.001, calls)
    with caplog.at_level(logging.INFO):
        assert await analysis.warm_scoped_rounds(ids) == len(ids)
    assert [c[0] for c in calls] == ids
    assert (STRATEGY, 90.0) in analysis._ROUND_SCOPED_CACHE
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert body["metadata"]["stale"] is False


@pytest.mark.asyncio
async def test_warm_up_bound_is_sized_by_strategy_count(monkeypatch, caplog):
    _slow_compute(monkeypatch, 0.0, [])
    monkeypatch.setattr(analysis, "_ROUND_SCOPED_WARM_PER_STRATEGY_SECONDS", 30.0)
    monkeypatch.setattr(analysis, "_ROUND_SCOPED_WARM_MARGIN_SECONDS", 60.0)
    with caplog.at_level(logging.INFO):
        await analysis.warm_scoped_rounds([f"s{n}" for n in range(19)])
    assert any("bound=630" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_warm_up_continues_past_a_slow_or_failing_strategy_and_logs_it(
    monkeypatch, caplog
):
    async def compute(db_manager, strategy_id, window_days, **kwargs):
        if strategy_id == "bad":
            raise RuntimeError("mongo went away")
        if strategy_id == "slow":
            await asyncio.sleep(5)
        return {"status": "ok", "strategies": {}, "metadata": {}}

    monkeypatch.setattr(analysis, "compute_closed_rounds", compute)
    monkeypatch.setattr(analysis, "_ROUND_SCOPED_WARM_PER_STRATEGY_SECONDS", 0.05)
    with caplog.at_level(logging.INFO):
        warmed = await analysis.warm_scoped_rounds(["bad", "slow", "last"])
    assert warmed == 1
    assert ("last", 90.0) in analysis._ROUND_SCOPED_CACHE
    msg = next(
        r.getMessage() for r in caplog.records if "warm-up done" in r.getMessage()
    )
    assert "warmed=1 of 3" in msg
    assert "bad (RuntimeError: mongo went away)" in msg
    assert "slow (TimeoutError" in msg
    for task in analysis._ROUND_SCOPED_IN_FLIGHT.values():
        task.cancel()


@pytest.mark.asyncio
async def test_lifespan_warms_in_the_background_and_does_not_delay_startup(
    monkeypatch,
):
    seen = []

    async def seeds():
        return ["a"]

    async def slow_warm(ids):
        seen.append(ids)
        await asyncio.sleep(5)

    monkeypatch.setattr(api_module, "_configured_strategy_ids", seeds)
    monkeypatch.setattr(analysis, "warm_scoped_rounds", slow_warm)
    monkeypatch.setattr(api_module, "db_manager", object())
    started = monotonic()
    async with api_module.lifespan(
        api_module.app if hasattr(api_module, "app") else None
    ):
        assert monotonic() - started < 1
        await asyncio.sleep(0.05)
    assert seen == [["a", analysis.ROUND_ALL_STRATEGIES]]


class _Adapter:
    async def list_all_strategy_ids(self):
        return ["a", "b"]


@pytest.fixture
def unpublished(monkeypatch):
    """The real start order: the API is up (lifespan runs) before the database is published."""
    monkeypatch.setattr(api_module, "db_manager", None)
    monkeypatch.setattr(api_module, "_database_ready", None)
    monkeypatch.setattr(api_module, "_EXTRA_SEED_SOURCES", ())
    yield
    api_module.unpublish_database()


@pytest.mark.asyncio
async def test_warm_up_started_before_the_database_is_published_warms_once_it_appears(
    monkeypatch, unpublished, caplog
):
    calls = []
    _slow_compute(monkeypatch, 0, calls)
    warm_done = asyncio.Event()
    warmed = []
    published = []
    started_after_publish = []
    real_warm = analysis.warm_scoped_rounds

    async def signalling_warm(ids):
        started_after_publish.append(bool(published))
        warmed.append(await real_warm(ids))
        warm_done.set()  # the warm-up returned: its done line is logged

    monkeypatch.setattr(analysis, "warm_scoped_rounds", signalling_warm)
    with caplog.at_level(logging.INFO):
        async with api_module.lifespan(None):
            assert calls == []  # no database yet: nothing is computed, nothing crashes
            published.append(True)
            api_module.publish_database(SimpleNamespace(mongodb_adapter=_Adapter()))
            await asyncio.wait_for(warm_done.wait(), timeout=10)
    assert started_after_publish == [True]  # the warm-up waited for the database
    assert calls == [
        ("a", 90.0),
        ("b", 90.0),
        (None, 90.0),
    ]  # sequential, seed order, then all
    assert warmed == [3]
    assert any("warm-up done warmed=3 of 3" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_warm_up_gives_up_when_the_database_never_appears(
    monkeypatch, unpublished, caplog
):
    monkeypatch.setattr(api_module, "_ROUNDS_WARMUP_DB_WAIT_SECONDS", 0.05)
    with caplog.at_level(logging.WARNING):
        async with api_module.lifespan(None):
            await asyncio.sleep(0.2)
    assert any(
        "scoped warm-up failed: TimeoutError" in r.getMessage() for r in caplog.records
    )


@pytest.mark.asyncio
async def test_warm_up_failure_logs_the_exception_type_and_message(
    monkeypatch, unpublished, caplog
):
    async def boom(ids):
        raise RuntimeError("mongo went away")

    monkeypatch.setattr(analysis, "warm_scoped_rounds", boom)
    api_module.publish_database(SimpleNamespace(mongodb_adapter=_Adapter()))
    with caplog.at_level(logging.WARNING):
        async with api_module.lifespan(None):
            await asyncio.sleep(0.1)
    assert any(
        "scoped warm-up failed: RuntimeError: mongo went away" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_leaving_the_lifespan_cancels_a_running_warm_up(monkeypatch, unpublished):
    state = {}

    async def hang(ids):
        state["started"] = True
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    monkeypatch.setattr(analysis, "warm_scoped_rounds", hang)
    api_module.publish_database(SimpleNamespace(mongodb_adapter=_Adapter()))
    async with api_module.lifespan(None):
        await asyncio.sleep(0.1)
        assert state == {"started": True}
    assert state.get("cancelled") is True


@pytest.mark.asyncio
async def test_an_idle_warmed_entry_is_served_stale_with_no_compute_on_the_request_path(
    monkeypatch, caplog
):
    """dm#964: an entry nobody read for 2 h (past the old 1 h age) is served at once, then refreshed."""
    calls = []
    _slow_compute(monkeypatch, 0.3, calls)
    analysis._ROUND_SCOPED_CACHE[(STRATEGY, 90.0)] = (
        monotonic() - 7_200,
        {"status": "ok", "strategies": {"old": {}}, "metadata": {}},
    )
    started = monotonic()
    with caplog.at_level(logging.WARNING):
        body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert monotonic() - started < 0.1
    assert body["strategies"] == {"old": {}}
    assert body.get("status") == "ok"
    assert body["metadata"]["stale"] is True
    assert body["metadata"]["age_seconds"] >= 7_200
    assert not any("too old to serve" in r.getMessage() for r in caplog.records)
    assert len(analysis._ROUND_SCOPED_IN_FLIGHT) == 1  # one background refresh
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    assert calls == [(STRATEGY, 90.0)]
    fresh = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert fresh["strategies"] == {STRATEGY: {}}
    assert fresh["metadata"]["stale"] is False


def test_the_scoped_max_age_is_24_hours_by_default():
    assert analysis._ROUND_SCOPED_MAX_AGE_SECONDS == 86_400.0


def _status_compute(monkeypatch, statuses, calls):
    async def compute(db_manager, strategy_id, window_days, **kwargs):
        calls.append(1)
        return {"status": statuses.pop(0), "orphan_overlay": "partial", "metadata": {}}

    monkeypatch.setattr(analysis, "compute_closed_rounds", compute)
    monkeypatch.setattr(api_module, "report_precomputer", None, raising=False)


@pytest.mark.asyncio
async def test_a_partial_refresh_never_replaces_a_complete_entry(monkeypatch, caplog):
    """#964: the complete entry is kept and served (stale-marked); the partial one is dropped and logged."""
    calls = []
    _status_compute(monkeypatch, ["partial"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 400,
        {"status": "ok", "marker": "complete", "metadata": {}},
    )
    with caplog.at_level(logging.WARNING):
        body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
        await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    assert analysis._ROUND_SCOPED_CACHE[key][1]["marker"] == "complete"
    assert body["metadata"]["stale"] is True
    assert "came back partial, keeping the complete entry" in caplog.text
    # the retry waits one partial TTL: an immediate second read starts no compute
    again = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert (
        again["status"] == "ok"
        and again["metadata"]["last_refresh"] == "partial_dropped"
    )
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_complete_refresh_replaces_after_a_dropped_partial(monkeypatch):
    calls = []
    _status_compute(monkeypatch, ["ok"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 400,
        {"status": "ok", "metadata": {}},
    )
    analysis._ROUND_SCOPED_PARTIAL_STREAK[key] = (monotonic() - 60, 1)
    await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    assert analysis._ROUND_SCOPED_CACHE[key][0] > monotonic() - 5
    assert key not in analysis._ROUND_SCOPED_PARTIAL_STREAK


@pytest.mark.asyncio
async def test_a_lone_partial_entry_is_retried_after_the_partial_ttl(monkeypatch):
    calls = []
    _status_compute(monkeypatch, ["ok"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 40,
        {"status": "partial", "metadata": {}},
    )
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    assert body["metadata"]["stale"] is True
    assert analysis._ROUND_SCOPED_CACHE[key][1]["status"] == "ok"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_partial_refresh_replaces_a_lone_partial_entry(monkeypatch):
    calls = []
    _status_compute(monkeypatch, ["partial"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 40,
        {"status": "partial", "metadata": {}},
    )
    await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    assert analysis._ROUND_SCOPED_CACHE[key][0] > monotonic() - 5
    assert analysis._ROUND_SCOPED_PARTIAL_STREAK[key][1] == 1


@pytest.mark.parametrize(
    "streak,delay",
    [(1, 30.0), (2, 60.0), (3, 120.0), (4, 240.0), (5, 300.0), (9, 300.0)],
)
def test_the_partial_retry_delay_doubles_up_to_the_cap(streak, delay):
    assert analysis._partial_retry_delay(streak) == delay


async def _read_with_streak(monkeypatch, streak, since):
    calls = []
    _status_compute(monkeypatch, ["ok"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 400,
        {"status": "ok", "metadata": {}},
    )
    analysis._ROUND_SCOPED_PARTIAL_STREAK[key] = (monotonic() - since, streak)
    await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    return len(calls)


@pytest.mark.asyncio
async def test_the_first_retry_gate_is_30_seconds(monkeypatch):
    assert await _read_with_streak(monkeypatch, 1, 20) == 0


@pytest.mark.asyncio
async def test_the_first_retry_runs_after_30_seconds(monkeypatch):
    assert await _read_with_streak(monkeypatch, 1, 35) == 1


@pytest.mark.asyncio
async def test_the_third_retry_waits_120_seconds(monkeypatch):
    assert await _read_with_streak(monkeypatch, 3, 100) == 0


@pytest.mark.asyncio
async def test_the_third_retry_runs_after_120_seconds(monkeypatch):
    assert await _read_with_streak(monkeypatch, 3, 125) == 1


@pytest.mark.asyncio
async def test_repeated_partial_refreshes_count_the_streak(monkeypatch):
    calls = []
    _status_compute(monkeypatch, ["partial", "partial"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 400,
        {"status": "ok", "metadata": {}},
    )
    for _ in range(2):
        await analysis._refresh_scoped_rounds(key)
    assert analysis._ROUND_SCOPED_PARTIAL_STREAK[key][1] == 2
    assert analysis._ROUND_SCOPED_CACHE[key][1]["status"] == "ok"


@pytest.mark.asyncio
async def test_a_cold_partial_refresh_is_stored_and_served(monkeypatch):
    calls = []
    _status_compute(monkeypatch, ["partial"], calls)
    key = (STRATEGY, 90.0)
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    assert body["status"] == "partial"
    assert analysis._ROUND_SCOPED_CACHE[key][1]["status"] == "partial"
    assert analysis._ROUND_SCOPED_PARTIAL_STREAK[key][1] == 1


@pytest.mark.asyncio
async def test_the_streak_stores_the_time_of_each_partial_refresh(monkeypatch):
    calls = []
    _status_compute(monkeypatch, ["partial", "partial"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 400,
        {"status": "ok", "metadata": {}},
    )
    before = monotonic()
    await analysis._refresh_scoped_rounds(key)
    first = analysis._ROUND_SCOPED_PARTIAL_STREAK[key]
    assert before <= first[0] <= monotonic() and first[1] == 1
    # an older stored time must move forward on the next partial refresh
    analysis._ROUND_SCOPED_PARTIAL_STREAK[key] = (first[0] - 1000, 1)
    await analysis._refresh_scoped_rounds(key)
    second = analysis._ROUND_SCOPED_PARTIAL_STREAK[key]
    assert second[0] >= before and second[1] == 2


@pytest.mark.asyncio
async def test_a_fresh_streak_time_blocks_an_immediate_retry(
    monkeypatch,
):
    calls = []
    _status_compute(monkeypatch, ["partial", "ok"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 400,
        {"status": "ok", "metadata": {}},
    )
    await analysis._refresh_scoped_rounds(key)
    await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert analysis._ROUND_SCOPED_IN_FLIGHT == {} and len(calls) == 1


@pytest.mark.asyncio
async def test_the_served_body_after_a_dropped_partial_is_the_complete_stale_entry(
    monkeypatch,
):
    calls = []
    _status_compute(monkeypatch, ["partial"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 400,
        {"status": "ok", "marker": "complete", "metadata": {}},
    )
    await analysis._refresh_scoped_rounds(key)
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    meta = body["metadata"]
    assert body["status"] == "ok" and body["marker"] == "complete"
    assert meta["stale"] is True
    assert meta["age_seconds"] >= 400
    assert meta["last_refresh"] == "partial_dropped"


@pytest.mark.asyncio
async def test_a_complete_entry_with_no_partial_streak_has_no_dropped_marker(
    monkeypatch,
):
    calls = []
    _status_compute(monkeypatch, [], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 5,
        {"status": "ok", "metadata": {}},
    )
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert body["metadata"]["stale"] is False
    assert "last_refresh" not in body["metadata"]


@pytest.mark.asyncio
async def test_a_partial_served_entry_never_carries_the_dropped_marker(monkeypatch):
    calls = []
    _status_compute(monkeypatch, [], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 5,
        {"status": "partial", "metadata": {}},
    )
    analysis._ROUND_SCOPED_PARTIAL_STREAK[key] = (monotonic(), 1)
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert "last_refresh" not in body["metadata"]


@pytest.mark.asyncio
async def test_a_complete_refresh_clears_the_streak_and_the_marker(monkeypatch):
    calls = []
    _status_compute(monkeypatch, ["ok"], calls)
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - 400,
        {"status": "ok", "metadata": {}},
    )
    analysis._ROUND_SCOPED_PARTIAL_STREAK[key] = (monotonic() - 1000, 3)
    await analysis._refresh_scoped_rounds(key)
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert key not in analysis._ROUND_SCOPED_PARTIAL_STREAK
    assert "last_refresh" not in body["metadata"]
    assert body["metadata"]["stale"] is False


@pytest.mark.asyncio
async def test_the_cap_gate_holds_a_ninth_streak_at_300_seconds(monkeypatch):
    assert await _read_with_streak(monkeypatch, 9, 290) == 0
    analysis._ROUND_SCOPED_CACHE.clear()
    analysis._ROUND_SCOPED_PARTIAL_STREAK.clear()
    assert await _read_with_streak(monkeypatch, 9, 310) == 1


@pytest.mark.asyncio
async def test_an_entry_past_the_max_age_drops_its_partial_streak(monkeypatch):
    _slow_compute(monkeypatch, 0.3, [])
    key = (STRATEGY, 90.0)
    analysis._ROUND_SCOPED_CACHE[key] = (
        monotonic() - analysis._ROUND_SCOPED_MAX_AGE_SECONDS - 1,
        {"status": "ok", "metadata": {}},
    )
    analysis._ROUND_SCOPED_PARTIAL_STREAK[key] = (monotonic(), 4)
    with pytest.raises(HTTPException):
        await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=90.0)
    assert key not in analysis._ROUND_SCOPED_PARTIAL_STREAK


@pytest.mark.asyncio
async def test_a_long_window_without_strategy_is_cached_and_computed_for_all(
    monkeypatch,
):
    """#955: strategy_id omitted with window_days above 30 never computes on the request path."""
    calls = []
    gate = asyncio.Event()

    async def compute(db_manager, strategy_id, window_days, **kwargs):
        calls.append((strategy_id, window_days))
        await gate.wait()
        return {"status": "ok", "strategies": {}, "metadata": {}}

    monkeypatch.setattr(analysis, "compute_closed_rounds", compute)
    monkeypatch.setattr(api_module, "report_precomputer", None, raising=False)
    with pytest.raises(HTTPException) as cold:
        await analysis.get_closed_rounds(strategy_id=None, window_days=90.0)
    assert cold.value.detail == "report_warming"
    gate.set()
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    body = await analysis.get_closed_rounds(strategy_id=None, window_days=90.0)
    assert body["metadata"]["stale"] is False
    assert calls == [(None, 90.0)]  # one all-strategies compute for both reads


@pytest.mark.asyncio
async def test_the_warm_up_also_warms_the_all_strategies_window(monkeypatch):
    calls = []
    _slow_compute(monkeypatch, 0, calls)
    warmed = await analysis.warm_scoped_rounds(["a", analysis.ROUND_ALL_STRATEGIES])
    assert warmed == 2
    assert calls == [("a", 90.0), (None, 90.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy_id", [STRATEGY, None])
async def test_a_7_day_read_is_cached_and_matches_the_uncached_compute(
    monkeypatch, strategy_id
):
    """#985: a window of 30 days or less never computes on the request path after the first compute."""
    calls = []
    gate = asyncio.Event()
    report = {"status": "ok", "strategies": {"s": {"closed_rounds": 2}}, "metadata": {}}

    async def compute(db_manager, sid, window_days, **kwargs):
        calls.append((sid, window_days))
        await gate.wait()
        return report

    monkeypatch.setattr(analysis, "compute_closed_rounds", compute)
    monkeypatch.setattr(api_module, "report_precomputer", None, raising=False)
    with pytest.raises(HTTPException) as cold:
        await asyncio.wait_for(
            analysis.get_closed_rounds(strategy_id=strategy_id, window_days=7.0), 2
        )
    assert cold.value.detail == "report_warming"
    gate.set()
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    first = await analysis.get_closed_rounds(strategy_id=strategy_id, window_days=7.0)
    second = await analysis.get_closed_rounds(strategy_id=strategy_id, window_days=7.0)
    assert first["strategies"] == report["strategies"] == second["strategies"]
    assert calls == [(strategy_id, 7.0)]
    assert (
        strategy_id or analysis.ROUND_ALL_STRATEGIES,
        7.0,
    ) in analysis._ROUND_SCOPED_CACHE


@pytest.mark.asyncio
async def test_windows_do_not_share_a_cache_entry(monkeypatch):
    calls = []
    _slow_compute(monkeypatch, 0, calls)
    analysis._ROUND_SCOPED_CACHE[(STRATEGY, 7.0)] = (
        monotonic(),
        {"status": "ok", "strategies": {"seven": {}}, "metadata": {}},
    )
    await asyncio.wait_for(
        analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=14.0), 1
    )
    await asyncio.gather(*analysis._ROUND_SCOPED_IN_FLIGHT.values())
    body = await analysis.get_closed_rounds(strategy_id=STRATEGY, window_days=7.0)
    assert body["strategies"] == {"seven": {}}
    assert calls == [(STRATEGY, 14.0)]
