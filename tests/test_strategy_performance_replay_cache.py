import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

import data_manager.api.app as api_module
import data_manager.api.routes.analysis as analysis
from data_manager.db.repositories.ledger_repository import LedgerRepository
from data_manager.services.pnl_calculator import PnlBreakdown


class _Cursor:
    def __init__(self, rows, owner=None):
        self.rows = rows
        self.owner = owner

    def sort(self, field, direction):
        if self.owner is not None:
            self.owner.sort_calls.append((field, direction))
        self.rows = sorted(
            self.rows, key=lambda row: row.get(field), reverse=direction < 0
        )
        return self

    async def to_list(self, length=None):
        if self.owner is not None:
            self.owner.to_list_lengths.append(length)
        return self.rows[:length] if length is not None else self.rows


class _Mongo:
    def __init__(self, fills):
        self.db = {"execution_events": self}
        self.fills = fills
        self.find_calls = 0
        self.find_filters = []
        self.sort_calls = []
        self.to_list_lengths = []

    def __getitem__(self, _name):
        return self

    def find(self, *_args, **_kwargs):
        self.find_calls += 1
        self.find_filters.append((_args, _kwargs))
        filters = _args[0] if _args else {}
        strategy_id = filters.get("strategy_id")
        rows = (
            [row for row in self.fills if row.get("strategy_id") == strategy_id]
            if strategy_id is not None
            else self.fills
        )
        return _Cursor(rows, self)


#: The overlay deadline these tests never reach. They test sharing, caching and replay, not the deadline, and
#: the production budget (10 ms) made them race a thread-pool build on loaded CI runners (#830). Tests of the
#: deadline itself set their own budget (``test_synthetic_replay_uses_the_short_overlay_budget``).
_UNREACHED_OVERLAY_BUDGET_S = 30.0


@pytest.fixture
def replay_environment(monkeypatch):
    fills = [{"_id": "fill-1", "timestamp": 1, "event_type": "filled"}]
    history = {"cut_over_ms": 1, "snapshots": [{"as_of_ms": 1, "rows": []}]}
    manager = SimpleNamespace(
        mysql_adapter=object(), mongodb_adapter=SimpleNamespace(db=_Mongo(fills))
    )
    calls = []
    history_reads = []

    class Repository:
        def __init__(self, *_args):
            pass

        def round_exchange_history(self):
            history_reads.append("history")
            return history

        def round_exchange_history_with_version(self):
            history_reads.append("combined")
            return (
                (history["cut_over_ms"], 1, len(history["snapshots"])),
                history,
            )

        def round_exchange_history_version(self):
            history_reads.append("version")
            snapshots = history["snapshots"]
            return (
                history["cut_over_ms"],
                max((row["as_of_ms"] for row in snapshots), default=None),
                len(snapshots),
            )

    def build(rows, exchange_history):
        calls.append(threading.get_ident())
        return [
            {"strategy_id": "alpha", "event_type": "filled"},
            {"strategy_id": "beta", "event_type": "filled"},
        ]

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        Repository,
    )
    monkeypatch.setattr("data_manager.services.round_book.build_synthetic_exits", build)
    monkeypatch.setattr(api_module, "db_manager", manager)
    monkeypatch.setattr(
        analysis, "_PERFORMANCE_OVERLAY_TIMEOUT_SECONDS", _UNREACHED_OVERLAY_BUDGET_S
    )
    analysis._SYNTHETIC_EXITS_CACHE = None
    analysis._SYNTHETIC_EXITS_CACHE_AT = 0.0
    analysis._SYNTHETIC_EXITS_CACHE_SEQ = 0
    analysis._SYNTHETIC_EXITS_IN_FLIGHT.clear()
    analysis._SYNTHETIC_EXITS_STARTED.clear()
    analysis._SYNTHETIC_EXITS_EXPIRED.clear()
    analysis._EXECUTION_EVENTS_CACHE = None
    analysis._EXECUTION_EVENTS_CACHE_AT = 0.0
    analysis._EXECUTION_EVENTS_IN_FLIGHT.clear()
    analysis._EXCHANGE_HISTORY_CACHE = None
    analysis._EXCHANGE_HISTORY_CACHE_AT = 0.0
    analysis._EXCHANGE_HISTORY_IN_FLIGHT.clear()
    analysis._LEG_REPLAY_CACHE.clear()
    analysis._BASE_PERFORMANCE_CACHE = None
    analysis._BASE_PERFORMANCE_IN_FLIGHT.clear()
    yield history, fills, calls, history_reads
    analysis._SYNTHETIC_EXITS_CACHE = None
    analysis._SYNTHETIC_EXITS_CACHE_AT = 0.0
    analysis._SYNTHETIC_EXITS_CACHE_SEQ = 0
    analysis._SYNTHETIC_EXITS_IN_FLIGHT.clear()
    analysis._SYNTHETIC_EXITS_STARTED.clear()
    analysis._SYNTHETIC_EXITS_EXPIRED.clear()
    analysis._EXECUTION_EVENTS_CACHE = None
    analysis._EXECUTION_EVENTS_CACHE_AT = 0.0
    analysis._EXECUTION_EVENTS_IN_FLIGHT.clear()
    analysis._EXCHANGE_HISTORY_CACHE = None
    analysis._EXCHANGE_HISTORY_CACHE_AT = 0.0
    analysis._EXCHANGE_HISTORY_IN_FLIGHT.clear()
    analysis._LEG_REPLAY_CACHE.clear()
    analysis._BASE_PERFORMANCE_CACHE = None
    analysis._BASE_PERFORMANCE_IN_FLIGHT.clear()
    api_module.db_manager = None


@pytest.mark.asyncio
async def test_replay_cache_filters_strategies_and_runs_off_loop(replay_environment):
    history, fills, calls, _history_reads = replay_environment
    event_loop_thread = threading.get_ident()

    alpha, _ = await analysis._load_synthetic_exits("alpha")
    beta, _ = await analysis._load_synthetic_exits("beta")

    assert [row["strategy_id"] for row in alpha] == ["alpha"]
    assert [row["strategy_id"] for row in beta] == ["beta"]
    assert len(calls) == 1
    assert calls[0] != event_loop_thread

    history["snapshots"].append({"as_of_ms": 2, "rows": []})
    await analysis._load_synthetic_exits("alpha")
    assert len(calls) == 2

    fills.append({"_id": "fill-2", "timestamp": 2, "event_type": "filled"})
    await analysis._load_synthetic_exits("alpha")
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_combined_history_reader_is_preferred(replay_environment):
    _history, _fills, _calls, history_reads = replay_environment

    await analysis._load_synthetic_exits("alpha")

    assert history_reads == ["combined"]


@pytest.mark.asyncio
async def test_version_probe_falls_back_to_the_full_history_reader(
    replay_environment, monkeypatch
):
    history, _fills, _calls, _history_reads = replay_environment

    class VersionOnlyRepository:
        def __init__(self, *_args):
            pass

        def round_exchange_history_version(self):
            return history["cut_over_ms"], 1, len(history["snapshots"])

        def round_exchange_history(self):
            return history

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        VersionOnlyRepository,
    )

    rows, cut_over_ms = await analysis._load_synthetic_exits("alpha")

    assert rows == [{"strategy_id": "alpha", "event_type": "filled"}]
    assert cut_over_ms == 1


@pytest.mark.asyncio
async def test_concurrent_strategy_reads_share_one_exchange_history_query(
    replay_environment,
):
    _history, _fills, _calls, history_reads = replay_environment

    await asyncio.gather(
        analysis._load_synthetic_exits("alpha"),
        analysis._load_synthetic_exits("beta"),
    )

    assert len(history_reads) == 1


@pytest.mark.asyncio
async def test_execution_events_are_read_once_per_version(replay_environment):
    _history, fills, _calls, _history_reads = replay_environment
    fills.append({"_id": "fill-2", "timestamp": 2, "event_type": "filled"})
    mongodb = api_module.db_manager.mongodb_adapter

    rows, _latest_fill_id = await analysis._load_execution_events(mongodb)

    assert mongodb.db["execution_events"].find_calls == 1
    assert [row["_id"] for row in rows] == ["fill-1", "fill-2"]
    assert mongodb.db["execution_events"].sort_calls == [("timestamp", -1)]
    assert mongodb.db["execution_events"].to_list_lengths == [analysis._ROUND_MAX_FILLS]


def test_strategy_performance_default_dependency_timeout_matches_production_budget():
    assert analysis.constants.ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS == 5.0


@pytest.mark.asyncio
async def test_bounded_heavy_accepts_a_short_optional_overlay_budget(monkeypatch):
    monkeypatch.setattr(analysis, "_PERFORMANCE_OVERLAY_TIMEOUT_SECONDS", 0.001)

    def slow_read():
        sleep(0.05)

    with pytest.raises(analysis._AnalyticsDependencyTimeout):
        await analysis._run_bounded_heavy(
            slow_read,
            timeout_seconds=analysis._PERFORMANCE_OVERLAY_TIMEOUT_SECONDS,
        )


@pytest.mark.asyncio
async def test_concurrent_strategy_reads_share_one_mongo_query(replay_environment):
    _history, fills, _calls, _history_reads = replay_environment
    fills[0]["strategy_id"] = "alpha"
    mongodb = api_module.db_manager.mongodb_adapter
    started = asyncio.Event()
    release = asyncio.Event()
    original_find = mongodb.db.find

    def slow_find(*args, **kwargs):
        cursor = original_find(*args, **kwargs)
        original_to_list = cursor.to_list

        async def wait_for_release(length=None):
            started.set()
            await release.wait()
            return await original_to_list(length)

        cursor.to_list = wait_for_release
        return cursor

    mongodb.db.find = slow_find
    first = asyncio.create_task(analysis._load_execution_events(mongodb, "alpha"))
    await started.wait()
    second = asyncio.create_task(analysis._load_execution_events(mongodb, "alpha"))
    await asyncio.sleep(0)

    assert mongodb.db.find_calls == 1
    release.set()
    assert await first == await second


@pytest.mark.asyncio
async def test_synthetic_exits_reuse_execution_events_read(replay_environment):
    _history, fills, _calls, _history_reads = replay_environment
    fills[0]["strategy_id"] = "alpha"
    mongodb = api_module.db_manager.mongodb_adapter
    original_load = analysis._load_execution_events

    async def fail_if_read_again(*_args, **_kwargs):
        raise AssertionError("execution events should be reused")

    analysis._load_execution_events = fail_if_read_again
    try:
        rows, latest_fill_id = await original_load(mongodb)
        synthetic_rows, _ = await analysis._load_synthetic_exits(
            "alpha",
            execution_events=rows,
            latest_fill_id=latest_fill_id,
        )
    finally:
        analysis._load_execution_events = original_load

    assert synthetic_rows


@pytest.mark.asyncio
async def test_performance_passes_shared_events_to_synthetic_exits(
    replay_environment, monkeypatch
):
    _history, _fills, _calls, _history_reads = replay_environment
    rows = [{"strategy_id": "alpha", "event_type": "filled"}]
    mysql = SimpleNamespace(query_range=lambda *_args, **_kwargs: [])
    mongodb = api_module.db_manager.mongodb_adapter
    api_module.db_manager = SimpleNamespace(
        mysql_adapter=mysql, mongodb_adapter=mongodb
    )
    execution_loader = AsyncMock(return_value=(rows, "fill-1"))
    synthetic_loader = AsyncMock(return_value=([], None))
    monkeypatch.setattr(analysis, "_load_execution_events", execution_loader)
    monkeypatch.setattr(analysis, "_load_synthetic_exits", synthetic_loader)
    monkeypatch.setattr(
        analysis,
        "_orphaned_lots_from_the_cache",
        AsyncMock(return_value={"status": "enabled", "entries": []}),
    )
    monkeypatch.setattr(
        analysis,
        "_base_performance",
        AsyncMock(
            return_value={
                "alpha": {
                    "outcome": analysis.outcome_stats([], known_book=True),
                    "breakdown": PnlBreakdown(realized=0.0, unrealized=0.0),
                },
                "__legacy_exit_side_mapped__": 0,
            }
        ),
    )
    monkeypatch.setattr(
        analysis,
        "_timed_leg_replay",
        AsyncMock(
            return_value={
                "complete": False,
                "outcomes": [],
                "realized": 0.0,
                "held_unrealized": 0.0,
                "unmatched_quantity": 0.0,
                "unmatched_lots": 0,
            }
        ),
    )

    try:
        await analysis.compute_strategy_performance("alpha")
    finally:
        api_module.db_manager = None

    execution_loader.assert_awaited_once_with(mongodb, "alpha")
    synthetic_loader.assert_awaited_once_with(
        "alpha", execution_events=rows, latest_fill_id="fill-1"
    )


@pytest.mark.asyncio
async def test_concurrent_different_strategy_reads_stay_isolated(replay_environment):
    _history, fills, _calls, _history_reads = replay_environment
    fills[0]["strategy_id"] = "alpha"
    fills.append(
        {"_id": "fill-2", "timestamp": 2, "event_type": "filled", "strategy_id": "beta"}
    )
    mongodb = api_module.db_manager.mongodb_adapter
    started = asyncio.Event()
    release = asyncio.Event()
    original_find = mongodb.db.find

    def slow_find(*args, **kwargs):
        cursor = original_find(*args, **kwargs)
        original_to_list = cursor.to_list

        async def wait_for_release(length=None):
            started.set()
            await release.wait()
            return await original_to_list(length)

        cursor.to_list = wait_for_release
        return cursor

    mongodb.db.find = slow_find
    first = asyncio.create_task(analysis._load_execution_events(mongodb, "alpha"))
    second = asyncio.create_task(analysis._load_execution_events(mongodb, "beta"))
    await started.wait()
    await asyncio.sleep(0)

    assert mongodb.db.find_calls == 2
    release.set()
    alpha, _ = await first
    beta, _ = await second
    assert [row["strategy_id"] for row in alpha] == ["alpha"]
    assert [row["strategy_id"] for row in beta] == ["beta"]


@pytest.mark.asyncio
async def test_execution_event_timeout_clears_shared_read_for_retry(
    replay_environment, monkeypatch
):
    _history, fills, _calls, _history_reads = replay_environment
    fills[0]["strategy_id"] = "alpha"
    mongodb = api_module.db_manager.mongodb_adapter
    original_find = mongodb.db.find

    def slow_find(*args, **kwargs):
        cursor = original_find(*args, **kwargs)
        original_to_list = cursor.to_list

        async def timeout_to_list(length=None):
            await asyncio.sleep(0.05)
            return await original_to_list(length)

        cursor.to_list = timeout_to_list
        return cursor

    mongodb.db.find = slow_find
    monkeypatch.setattr(
        analysis.constants, "ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS", 0.001
    )
    with pytest.raises(analysis._AnalyticsDependencyTimeout):
        await analysis._load_execution_events(mongodb, "alpha")
    assert not analysis._EXECUTION_EVENTS_IN_FLIGHT

    mongodb.db.find = original_find
    monkeypatch.setattr(analysis.constants, "ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS", 5.0)
    rows, _latest = await analysis._load_execution_events(mongodb, "alpha")
    assert [row["strategy_id"] for row in rows] == ["alpha"]
    assert mongodb.db.find_calls == 2


@pytest.mark.asyncio
async def test_execution_events_use_the_dedicated_analytics_pool(replay_environment):
    _history, fills, _calls, _history_reads = replay_environment
    primary = _Mongo([])
    analytics = _Mongo(fills)
    mongodb = SimpleNamespace(
        db={"execution_events": primary},
        analytics_db={"execution_events": analytics},
    )

    rows, _latest_fill_id = await analysis._load_execution_events(mongodb)

    assert [row["_id"] for row in rows] == ["fill-1"]
    assert analytics.find_calls == 1
    assert primary.find_calls == 0


@pytest.mark.asyncio
async def test_strategy_performance_reads_only_the_requested_strategy(
    replay_environment,
):
    _history, fills, _calls, _history_reads = replay_environment
    fills[0]["strategy_id"] = "alpha"
    fills.append(
        {"_id": "fill-2", "timestamp": 2, "event_type": "filled", "strategy_id": "beta"}
    )
    mongodb = api_module.db_manager.mongodb_adapter

    rows, _latest_fill_id = await analysis._load_execution_events(mongodb, "alpha")

    assert [row["strategy_id"] for row in rows] == ["alpha"]
    assert mongodb.db.find_filters[-1][0][0]["strategy_id"] == "alpha"


@pytest.mark.asyncio
async def test_forced_mongodb_execution_event_read_bypasses_mysql(
    replay_environment, monkeypatch
):
    _history, fills, _calls, _history_reads = replay_environment
    fills[0]["strategy_id"] = "alpha"
    mongodb = api_module.db_manager.mongodb_adapter
    mysql_reader = Mock(side_effect=AssertionError("MySQL should be bypassed"))
    monkeypatch.setattr(
        "data_manager.services.historic_analytics.read_execution_events_incremental",
        mysql_reader,
    )

    rows, _latest_fill_id = await analysis._load_execution_events(
        mongodb,
        "alpha",
        force_mongodb=True,
    )

    assert [row["strategy_id"] for row in rows] == ["alpha"]
    assert mongodb.db["execution_events"].find_calls == 1
    mysql_reader.assert_not_called()


@pytest.mark.asyncio
async def test_strategy_performance_projection_keeps_replay_fields(
    replay_environment,
):
    _history, fills, _calls, _history_reads = replay_environment
    fills[0]["strategy_id"] = "alpha"
    mongodb = api_module.db_manager.mongodb_adapter

    await analysis._load_execution_events(mongodb, "alpha")

    projection = mongodb.db.find_filters[-1][1]["projection"]
    assert projection == analysis._EXECUTION_EVENT_PROJECTION
    assert {
        "event_type",
        "strategy_id",
        "side",
        "position_side",
        "fill_qty",
        "price",
        "order_id",
        "payload",
    } <= set(projection)


@pytest.mark.asyncio
async def test_execution_events_read_is_capped_and_restores_chronological_order(
    replay_environment, monkeypatch
):
    _history, _fills, _calls, _history_reads = replay_environment
    rows = [
        {"_id": f"fill-{index}", "timestamp": index, "event_type": "filled"}
        for index in range(2048)
    ]
    mongodb = _Mongo(rows)
    monkeypatch.setattr(analysis, "_ROUND_MAX_FILLS", 1024)

    result, latest_id = await analysis._load_execution_events(
        SimpleNamespace(db={"execution_events": mongodb})
    )

    assert len(result) == 1024
    assert [row["timestamp"] for row in result] == list(range(1024, 2048))
    assert latest_id == "fill-2047"
    assert mongodb.to_list_lengths == [1024]


@pytest.mark.asyncio
async def test_production_sized_execution_event_read_records_duration(
    replay_environment, caplog
):
    _history, _fills, _calls, _history_reads = replay_environment
    rows = [
        {"_id": f"fill-{index}", "timestamp": index, "event_type": "filled"}
        for index in range(analysis._ROUND_MAX_FILLS)
    ]
    mongodb = _Mongo(rows)
    started = monotonic()

    with caplog.at_level("INFO", logger=analysis.logger.name):
        result, latest_id = await analysis._load_execution_events(
            SimpleNamespace(db={"execution_events": mongodb})
        )

    elapsed = monotonic() - started
    assert len(result) == analysis._ROUND_MAX_FILLS
    assert latest_id == f"fill-{analysis._ROUND_MAX_FILLS - 1}"
    assert elapsed >= 0
    assert "operation=find_sort_to_list" in caplog.text
    assert f"limit={analysis._ROUND_MAX_FILLS}" in caplog.text
    assert "duration=" in caplog.text


@pytest.mark.asyncio
async def test_execution_events_timeout_is_bounded_and_structured(
    replay_environment, monkeypatch, caplog
):
    _history, fills, _calls, _history_reads = replay_environment
    mongodb = _Mongo(fills)

    async def slow_to_list(length=None):
        await asyncio.sleep(0.05)
        return mongodb.fills[:length]

    cursor = _Cursor(mongodb.fills, mongodb)
    cursor.to_list = slow_to_list
    mongodb.find = lambda *_args, **_kwargs: cursor
    monkeypatch.setattr(
        analysis.constants, "ANALYTICS_DEPENDENCY_TIMEOUT_SECONDS", 0.001
    )

    with caplog.at_level("WARNING", logger=analysis.logger.name):
        with pytest.raises(
            analysis._AnalyticsDependencyTimeout, match="read timed out"
        ):
            await analysis._load_execution_events(
                SimpleNamespace(db={"execution_events": mongodb})
            )

    assert "stage=execution_events_read" in caplog.text
    assert "outcome=timeout" in caplog.text
    assert "limit=50000" in caplog.text


@pytest.mark.asyncio
async def test_legacy_repository_without_version_probe_still_replays(
    replay_environment, monkeypatch
):
    history, _fills, calls, _history_reads = replay_environment

    class LegacyRepository:
        def __init__(self, *_args):
            pass

        def round_exchange_history(self):
            return history

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        LegacyRepository,
    )

    rows, cut_over_ms = await analysis._load_synthetic_exits("alpha")

    assert rows == [{"strategy_id": "alpha", "event_type": "filled"}]
    assert cut_over_ms == 1
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_warm_request_does_not_replay_again(
    replay_environment, monkeypatch, caplog
):
    _history, _fills, _calls, history_reads = replay_environment
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "apply")
    replay = AsyncMock(return_value={"outcomes": [], "realized": 0, "complete": False})
    monkeypatch.setattr(analysis, "_timed_leg_replay", replay)

    with caplog.at_level("INFO", logger=analysis.logger.name):
        await analysis.compute_strategy_performance("alpha")
        await analysis.compute_strategy_performance("alpha")

    assert replay.await_count == 1
    assert len(history_reads) == 1
    assert "stage=response_build" in caplog.text
    assert "duration=" in caplog.text


@pytest.mark.asyncio
async def test_exchange_history_cache_expires(replay_environment):
    _history, _fills, _calls, history_reads = replay_environment

    await analysis._load_synthetic_exits("alpha")
    analysis._EXCHANGE_HISTORY_CACHE_AT = (
        monotonic() - analysis._EXCHANGE_HISTORY_CACHE_TTL_SECONDS - 1
    )
    await analysis._load_synthetic_exits("alpha")

    assert history_reads == ["combined", "combined"]


@pytest.mark.asyncio
async def test_mysql_execution_events_cache_reuses_recent_read(
    replay_environment, monkeypatch
):
    _history, _fills, _calls, _history_reads = replay_environment
    mysql = SimpleNamespace(query_range=lambda *_args, **_kwargs: [])
    mongodb = api_module.db_manager.mongodb_adapter
    api_module.db_manager = SimpleNamespace(
        mysql_adapter=mysql, mongodb_adapter=mongodb
    )

    def read_events(*_args, **kwargs):
        return (
            [{"strategy_id": kwargs["strategy_id"], "event_type": "filled"}],
            "fill-1",
        )

    reader = Mock(side_effect=read_events)
    monkeypatch.setattr(
        "data_manager.services.historic_analytics.read_execution_events_incremental",
        reader,
    )

    first = await analysis._load_execution_events(mongodb, "alpha")
    second = await analysis._load_execution_events(mongodb, "alpha")

    assert first == second
    assert reader.call_count == 1


@pytest.mark.asyncio
async def test_mysql_execution_events_cache_is_scoped_to_each_strategy(
    replay_environment, monkeypatch
):
    _history, _fills, _calls, _history_reads = replay_environment
    mysql = SimpleNamespace(query_range=lambda *_args, **_kwargs: [])
    mongodb = api_module.db_manager.mongodb_adapter
    api_module.db_manager = SimpleNamespace(
        mysql_adapter=mysql, mongodb_adapter=mongodb
    )

    def read_events(*_args, **kwargs):
        return (
            [{"strategy_id": kwargs["strategy_id"], "event_type": "filled"}],
            "fill-2",
        )

    reader = Mock(side_effect=read_events)
    monkeypatch.setattr(
        "data_manager.services.historic_analytics.read_execution_events_incremental",
        reader,
    )

    alpha, _ = await analysis._load_execution_events(mongodb, "alpha")
    beta, _ = await analysis._load_execution_events(mongodb, "beta")

    assert [row["strategy_id"] for row in alpha] == ["alpha"]
    assert [row["strategy_id"] for row in beta] == ["beta"]
    assert reader.call_count == 2
    assert [call.kwargs["strategy_id"] for call in reader.call_args_list] == [
        "alpha",
        "beta",
    ]


@pytest.mark.asyncio
async def test_mysql_execution_events_in_flight_is_scoped_to_each_strategy(
    replay_environment, monkeypatch
):
    _history, _fills, _calls, _history_reads = replay_environment
    mysql = SimpleNamespace(query_range=lambda *_args, **_kwargs: [])
    mongodb = api_module.db_manager.mongodb_adapter
    api_module.db_manager = SimpleNamespace(
        mysql_adapter=mysql, mongodb_adapter=mongodb
    )
    started = threading.Event()
    release = threading.Event()

    def read_events(*_args, **kwargs):
        started.set()
        release.wait(timeout=2)
        strategy_id = kwargs["strategy_id"]
        return (
            [
                {"strategy_id": strategy_id, "event_type": "filled"},
            ],
            "fill-3",
        )

    monkeypatch.setattr(
        "data_manager.services.historic_analytics.read_execution_events_incremental",
        read_events,
    )
    alpha_task = asyncio.create_task(analysis._load_execution_events(mongodb, "alpha"))
    beta_task = asyncio.create_task(analysis._load_execution_events(mongodb, "beta"))
    await asyncio.to_thread(started.wait, 1)
    release.set()

    alpha, _ = await alpha_task
    beta, _ = await beta_task

    assert [row["strategy_id"] for row in alpha] == ["alpha"]
    assert [row["strategy_id"] for row in beta] == ["beta"]


@pytest.mark.asyncio
async def test_concurrent_requests_share_in_flight_replay(
    replay_environment, monkeypatch
):
    _history, _fills, calls, _history_reads = replay_environment
    started = threading.Event()
    release = threading.Event()

    def slow_build(rows, exchange_history):
        calls.append(threading.get_ident())
        started.set()
        release.wait(timeout=2)
        return [{"strategy_id": "alpha"}]

    monkeypatch.setattr(
        "data_manager.services.round_book.build_synthetic_exits", slow_build
    )
    first = asyncio.create_task(analysis._load_synthetic_exits("alpha"))
    second = asyncio.create_task(analysis._load_synthetic_exits("alpha"))
    await asyncio.to_thread(started.wait, 1)
    assert len(calls) == 1
    release.set()

    await asyncio.gather(first, second)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_repeated_performance_requests_reuse_leg_replay(
    replay_environment, monkeypatch
):
    _history, _fills, _calls, _history_reads = replay_environment
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "apply")
    monkeypatch.setattr(
        analysis, "_load_synthetic_exits", AsyncMock(return_value=([], None))
    )
    replay = AsyncMock(return_value={"outcomes": [], "realized": 0, "complete": False})
    monkeypatch.setattr(analysis, "_timed_leg_replay", replay)

    first_rows, first_version = await analysis._load_execution_events(
        api_module.db_manager.mongodb_adapter
    )
    second_rows, second_version = await analysis._load_execution_events(
        api_module.db_manager.mongodb_adapter
    )
    first = await analysis.compute_strategy_performance("alpha")
    second = await analysis.compute_strategy_performance("alpha")

    assert second_rows == first_rows
    assert second_version == first_version
    assert first["stats"] == second["stats"]
    assert {
        key: value for key, value in first["metadata"].items() if key != "calculated_at"
    } == {
        key: value
        for key, value in second["metadata"].items()
        if key != "calculated_at"
    }
    assert replay.await_count == 1


@pytest.mark.asyncio
async def test_base_performance_replay_runs_off_event_loop_and_is_cached(
    replay_environment, monkeypatch
):
    _history, fills, _calls, _history_reads = replay_environment
    event_loop_thread = threading.get_ident()
    threads = []

    def calculate(rows):
        threads.append(threading.get_ident())
        return {"alpha": {"outcome": {}, "breakdown": object()}}

    monkeypatch.setattr(analysis, "_calculate_base_performance", calculate)
    mongodb = api_module.db_manager.mongodb_adapter
    await analysis._base_performance(mongodb, fills, "fill-1", "alpha")
    await analysis._base_performance(mongodb, fills, "fill-1", "alpha")

    assert len(threads) == 1
    assert threads[0] != event_loop_thread


@pytest.mark.asyncio
async def test_empty_exchange_history_returns_empty_result(replay_environment):
    history, _fills, calls, _history_reads = replay_environment
    history["snapshots"] = []

    rows, cut_over_ms = await analysis._load_synthetic_exits("alpha")

    assert rows == []
    assert cut_over_ms == 1
    assert calls == []


@pytest.mark.asyncio
async def test_failed_replay_is_removed_from_in_flight_cache(
    replay_environment, monkeypatch
):
    def fail_build(rows, exchange_history):
        raise RuntimeError("replay failed")

    monkeypatch.setattr(
        "data_manager.services.round_book.build_synthetic_exits", fail_build
    )

    with pytest.raises(RuntimeError, match="replay failed"):
        await analysis._load_synthetic_exits("alpha")

    assert analysis._SYNTHETIC_EXITS_IN_FLIGHT == {}


@pytest.mark.asyncio
async def test_synthetic_replay_uses_the_short_overlay_budget(
    replay_environment, monkeypatch
):
    def slow_build(_rows, _exchange_history):
        sleep(0.05)
        return []

    monkeypatch.setattr(
        "data_manager.services.round_book.build_synthetic_exits", slow_build
    )
    monkeypatch.setattr(analysis, "_PERFORMANCE_OVERLAY_TIMEOUT_SECONDS", 0.001)

    with pytest.raises(analysis._AnalyticsDependencyTimeout):
        await analysis._load_synthetic_exits("alpha")


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"earliest": 1, "latest": 3, "snapshot_count": 2}, (1, 3, 2)),
        ({"earliest": None, "latest": None, "snapshot_count": 0}, (None, None, 0)),
    ],
)
def test_round_exchange_history_version(row, expected):
    class Result:
        def mappings(self):
            return self

        def first(self):
            return row

    repository = object.__new__(LedgerRepository)
    repository._run = lambda _query: Result()

    assert repository.round_exchange_history_version() == expected


def _slow_history_environment(monkeypatch, replay_environment, delay):
    """Make the exchange history read take ``delay`` s with the production 10 ms request bound."""
    history, _fills, _calls, history_reads = replay_environment
    repo_class = analysis_repo_class()

    def slow_combined(self):
        history_reads.append("combined")
        sleep(delay)
        return (history["cut_over_ms"], 1, len(history["snapshots"])), history

    monkeypatch.setattr(
        repo_class, "round_exchange_history_with_version", slow_combined
    )
    monkeypatch.setattr(analysis, "_PERFORMANCE_OVERLAY_TIMEOUT_SECONDS", 0.01)
    return history_reads


def analysis_repo_class():
    from data_manager.db.repositories import ledger_repository

    return ledger_repository.LedgerRepository


@pytest.mark.asyncio
async def test_slow_exchange_history_finishes_and_serves_the_next_request(
    replay_environment, monkeypatch
):
    history_reads = _slow_history_environment(monkeypatch, replay_environment, 0.2)

    with pytest.raises(analysis._AnalyticsDependencyTimeout):
        await analysis._load_synthetic_exits("alpha")
    await asyncio.sleep(0.4)
    rows, cut_over_ms = await analysis._load_synthetic_exits("alpha")

    assert history_reads == ["combined"]
    assert analysis._EXCHANGE_HISTORY_CACHE is not None
    assert cut_over_ms == 1
    assert rows


@pytest.mark.asyncio
async def test_concurrent_requests_during_a_slow_read_make_one_read(
    replay_environment, monkeypatch
):
    history_reads = _slow_history_environment(monkeypatch, replay_environment, 0.2)

    results = await asyncio.gather(
        *(analysis._load_synthetic_exits("alpha") for _ in range(10)),
        return_exceptions=True,
    )
    await asyncio.sleep(0.4)

    assert len(history_reads) == 1
    assert all(isinstance(r, analysis._AnalyticsDependencyTimeout) for r in results)
    assert analysis._EXCHANGE_HISTORY_IN_FLIGHT == {}


@pytest.mark.asyncio
async def test_failed_exchange_history_read_leaves_no_cache_and_retries(
    replay_environment, monkeypatch
):
    history, _fills, _calls, history_reads = replay_environment
    repo_class = analysis_repo_class()
    good = repo_class.round_exchange_history_with_version

    def failing(self):
        history_reads.append("failed")
        raise RuntimeError("mysql down")

    monkeypatch.setattr(repo_class, "round_exchange_history_with_version", failing)
    with pytest.raises(RuntimeError, match="mysql down"):
        await analysis._load_synthetic_exits("alpha")

    assert analysis._EXCHANGE_HISTORY_CACHE is None
    assert analysis._EXCHANGE_HISTORY_IN_FLIGHT == {}
    monkeypatch.setattr(repo_class, "round_exchange_history_with_version", good)
    await analysis._load_synthetic_exits("alpha")
    assert history_reads == ["failed", "combined"]


@pytest.mark.asyncio
async def test_version_change_refreshes_once(replay_environment):
    history, _fills, _calls, history_reads = replay_environment
    await analysis._load_synthetic_exits("alpha")
    first = analysis._EXCHANGE_HISTORY_CACHE
    analysis._EXCHANGE_HISTORY_CACHE_AT = (
        monotonic() - analysis._EXCHANGE_HISTORY_CACHE_TTL_SECONDS - 1
    )
    history["snapshots"] = [{"as_of_ms": 2, "rows": []}, {"as_of_ms": 3, "rows": []}]

    await asyncio.gather(
        analysis._load_synthetic_exits("alpha"),
        analysis._load_synthetic_exits("beta"),
    )

    assert history_reads == ["combined", "combined"]
    refreshed = analysis._EXCHANGE_HISTORY_CACHE
    assert refreshed is not None
    assert refreshed is not first
    assert refreshed[1][2] == 2


async def _expire_cache_then_slow_read(monkeypatch, replay_environment, age):
    """Prime the cache, make it ``age`` s old, then make the next read slow."""
    await analysis._load_synthetic_exits("alpha")
    analysis._EXCHANGE_HISTORY_CACHE_AT = monotonic() - age
    _slow_history_environment(monkeypatch, replay_environment, 0.3)


@pytest.mark.asyncio
async def test_stale_copy_serves_while_under_the_max_age(
    replay_environment, monkeypatch, caplog
):
    await _expire_cache_then_slow_read(
        monkeypatch,
        replay_environment,
        analysis._EXCHANGE_HISTORY_CACHE_TTL_SECONDS + 1,
    )
    caplog.set_level("WARNING", logger=analysis.logger.name)

    first = await analysis._load_synthetic_exits("alpha")
    second = await analysis._load_synthetic_exits("beta")
    await asyncio.sleep(0.5)

    assert first[1] == 1
    assert second[1] == 1
    stale_warnings = [r for r in caplog.records if "stale copy" in r.getMessage()]
    assert len(stale_warnings) == 1


@pytest.mark.asyncio
async def test_stale_copy_older_than_the_max_age_raises_the_timeout(
    replay_environment, monkeypatch
):
    await _expire_cache_then_slow_read(
        monkeypatch,
        replay_environment,
        analysis._EXCHANGE_HISTORY_STALE_MAX_SECONDS + 1,
    )

    with pytest.raises(analysis._AnalyticsDependencyTimeout):
        await analysis._load_synthetic_exits("alpha")
    await asyncio.sleep(0.5)


@pytest.mark.asyncio
async def test_stale_copy_of_another_source_is_not_served(
    replay_environment, monkeypatch
):
    await _expire_cache_then_slow_read(
        monkeypatch,
        replay_environment,
        analysis._EXCHANGE_HISTORY_CACHE_TTL_SECONDS + 1,
    )
    cached = analysis._EXCHANGE_HISTORY_CACHE
    assert cached is not None
    analysis._EXCHANGE_HISTORY_CACHE = (cached[0] + 1, cached[1], cached[2])

    with pytest.raises(analysis._AnalyticsDependencyTimeout):
        await analysis._load_synthetic_exits("alpha")
    await asyncio.sleep(0.5)


@pytest.mark.asyncio
async def test_failed_background_read_is_logged_with_type_and_elapsed(
    replay_environment, monkeypatch, caplog
):
    repo_class = analysis_repo_class()

    def failing(self):
        raise RuntimeError("mysql down")

    monkeypatch.setattr(repo_class, "round_exchange_history_with_version", failing)
    caplog.set_level("WARNING", logger=analysis.logger.name)

    with pytest.raises(RuntimeError):
        await analysis._load_synthetic_exits("alpha")
    await asyncio.sleep(0)

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "shared read done outcome=error" in m
        and "error_type=RuntimeError" in m
        and "elapsed_ms=" in m
        for m in messages
    )


@pytest.mark.asyncio
async def test_fresh_cache_starts_no_task(replay_environment, monkeypatch):
    await analysis._load_synthetic_exits("alpha")
    created: list[str] = []
    real_create_task = asyncio.create_task

    def spy(coro, *args, **kwargs):
        created.append(coro.__qualname__)
        return real_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(analysis.asyncio, "create_task", spy)

    await analysis._load_synthetic_exits("beta")

    assert not [name for name in created if "read_history" in name]


def test_exchange_history_budgets_are_pinned():
    assert analysis._EXCHANGE_HISTORY_CACHE_TTL_SECONDS == 60.0
    assert analysis._EXCHANGE_HISTORY_STALE_MAX_SECONDS == 600.0
    assert analysis._PERFORMANCE_OVERLAY_TIMEOUT_SECONDS == 0.01


class _GatedBuild:
    """Synthetic-exits builds that finish only when the test releases them.

    Each build ``i`` (0-based) blocks on its own Event, so the 0.01 s request wait always times out while a
    build is held, and a build finishes only at the point the test chooses: no test races a real thread.
    """

    def __init__(self, rows_for=None, fail_on=()):
        self.lock = threading.Lock()
        self.calls = 0
        self.gates = [threading.Event() for _ in range(16)]
        self.fail_on = set(fail_on)
        self.rows_for = rows_for or (
            lambda i: [
                {"strategy_id": "alpha", "event_type": "filled", "_id": f"exit-{i + 1}"}
            ]
        )

    def build(self, rows, exchange_history):
        with self.lock:
            index = self.calls
            self.calls += 1
        # Safety bound only: every test releases its gates; this keeps a broken test from hanging CI.
        self.gates[index].wait(timeout=30)
        if index in self.fail_on:
            raise RuntimeError("boom")
        return self.rows_for(index)

    def release(self, index):
        self.gates[index].set()

    def release_all(self):
        for gate in self.gates:
            gate.set()


def _prewarm_exchange_history(history):
    """Fill the exchange-history cache so the 0.01 s history wait never races a thread either."""
    assert api_module.db_manager is not None
    mysql = api_module.db_manager.mysql_adapter
    snapshots = history["snapshots"]
    analysis._EXCHANGE_HISTORY_CACHE = (
        id(mysql),
        (
            history["cut_over_ms"],
            max((row["as_of_ms"] for row in snapshots), default=None),
            len(snapshots),
        ),
        history,
    )
    analysis._EXCHANGE_HISTORY_CACHE_AT = monotonic()


@pytest_asyncio.fixture
async def gated(replay_environment, monkeypatch):
    """A gated build on its own executor, with the exchange history already cached.

    Teardown releases every held build and waits for its thread on the test's own loop, so no thread outlives
    the test or calls back into a closed loop.
    """
    history, _fills, _calls, _reads = replay_environment
    gate = _GatedBuild()
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="test-gated")
    monkeypatch.setattr(analysis, "_ANALYTICS_EXECUTOR", executor)
    monkeypatch.setattr(
        "data_manager.services.round_book.build_synthetic_exits", gate.build
    )
    monkeypatch.setattr(analysis, "_PERFORMANCE_OVERLAY_TIMEOUT_SECONDS", 0.01)
    _prewarm_exchange_history(history)
    yield gate
    gate.release_all()
    await asyncio.to_thread(executor.shutdown, True)
    await asyncio.sleep(0)


async def _settle():
    """Wait until every in-flight build has ended and its done-callback has run."""
    tasks = list(analysis._SYNTHETIC_EXITS_IN_FLIGHT.values())
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0)


async def _release_and_settle(gate, index):
    gate.release(index)
    await _settle()


async def _load(fill_id):
    return await analysis._load_synthetic_exits(
        "alpha", execution_events=[{"_id": fill_id}], latest_fill_id=fill_id
    )


async def _build_first_cache(gate):
    """Build 0 runs while its waiter times out, then finishes and fills the cache."""
    with pytest.raises(analysis._AnalyticsDependencyTimeout):
        await _load("f1")
    await _release_and_settle(gate, 0)
    assert analysis._SYNTHETIC_EXITS_CACHE is not None


@pytest.mark.asyncio
async def test_slow_build_fills_the_cache_for_the_next_call(gated):
    await _build_first_cache(gated)
    rows, _ = await _load("f1")

    assert len(rows) == 1
    assert gated.calls == 1
    assert analysis._SYNTHETIC_EXITS_IN_FLIGHT == {}


@pytest.mark.asyncio
async def test_failed_build_pops_in_flight_keeps_last_good_and_retries(gated):
    gated.fail_on = {1}
    await _build_first_cache(gated)
    good = analysis._SYNTHETIC_EXITS_CACHE

    rows, _ = await _load("f2")  # build 1 starts and is held: the f1 rows serve
    await _release_and_settle(gated, 1)  # build 1 fails
    assert analysis._SYNTHETIC_EXITS_IN_FLIGHT == {}
    assert analysis._SYNTHETIC_EXITS_CACHE is good
    retry_rows, _ = await _load("f2")  # the failure left no entry: build 2 starts
    await _release_and_settle(gated, 2)

    assert len(rows) == 1
    assert len(retry_rows) == 1
    assert gated.calls == 3
    cached = analysis._SYNTHETIC_EXITS_CACHE
    assert cached is not None
    assert cached[0][1] == "f2"


@pytest.mark.asyncio
async def test_new_fill_serves_old_rows_with_one_build_in_flight(gated):
    await _build_first_cache(gated)

    rows_f2, _ = await _load("f2")
    rows_f3, _ = await _load("f3")
    assert len(analysis._SYNTHETIC_EXITS_IN_FLIGHT) == 1
    await _release_and_settle(gated, 1)

    assert len(rows_f2) == 1
    assert len(rows_f3) == 1
    assert gated.calls == 2
    assert analysis._SYNTHETIC_EXITS_IN_FLIGHT == {}


@pytest.mark.asyncio
async def test_stale_limit_is_honoured(gated):
    await _build_first_cache(gated)
    analysis._SYNTHETIC_EXITS_CACHE_AT -= (
        analysis._SYNTHETIC_EXITS_STALE_MAX_SECONDS + 1
    )

    with pytest.raises(analysis._AnalyticsDependencyTimeout) as raised:
        await _load("f2")

    assert raised.value.stage == "synthetic_exits"


@pytest.mark.asyncio
async def test_timeout_log_names_synthetic_exits(
    replay_environment, monkeypatch, caplog
):
    rows = [{"strategy_id": "alpha", "event_type": "filled"}]
    mysql = SimpleNamespace(query_range=lambda *_args, **_kwargs: [])
    assert api_module.db_manager is not None
    mongodb = api_module.db_manager.mongodb_adapter
    api_module.db_manager = SimpleNamespace(
        mysql_adapter=mysql, mongodb_adapter=mongodb
    )
    timeout = analysis._AnalyticsDependencyTimeout()
    timeout.stage = "synthetic_exits"
    monkeypatch.setattr(
        analysis, "_load_execution_events", AsyncMock(return_value=(rows, "fill-1"))
    )
    monkeypatch.setattr(
        analysis, "_load_synthetic_exits", AsyncMock(side_effect=timeout)
    )
    monkeypatch.setattr(
        analysis,
        "_orphaned_lots_from_the_cache",
        AsyncMock(return_value={"status": "enabled", "entries": []}),
    )
    monkeypatch.setattr(
        analysis,
        "_base_performance",
        AsyncMock(
            return_value={
                "alpha": {
                    "outcome": analysis.outcome_stats([], known_book=True),
                    "breakdown": PnlBreakdown(realized=0.0, unrealized=0.0),
                },
                "__legacy_exit_side_mapped__": 0,
            }
        ),
    )
    caplog.set_level("WARNING", logger=analysis.logger.name)

    try:
        await analysis.compute_strategy_performance("alpha")
    finally:
        api_module.db_manager = None

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "bounded dependency timeout stage=synthetic_exits" in m for m in messages
    )


def _fill(fill_id, timestamp):
    return {
        "_id": fill_id,
        "strategy_id": "alpha",
        "event_type": "filled",
        "timestamp": timestamp,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "quantity": 1.0,
        "price": 100.0,
    }


def _performance_environment(monkeypatch, history, fills):
    """Route performance with real-shaped fills; the leg replay's realized counts fills plus synthetic exits."""
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "apply")
    assert api_module.db_manager is not None
    api_module.db_manager = SimpleNamespace(
        mysql_adapter=SimpleNamespace(query_range=lambda *_a, **_k: []),
        mongodb_adapter=api_module.db_manager.mongodb_adapter,
    )
    _prewarm_exchange_history(history)
    monkeypatch.setattr(
        analysis,
        "_load_execution_events",
        AsyncMock(side_effect=lambda *_a, **_k: (list(fills), fills[-1]["_id"])),
    )
    monkeypatch.setattr(
        analysis,
        "_orphaned_lots_from_the_cache",
        AsyncMock(return_value={"status": "enabled", "entries": []}),
    )
    monkeypatch.setattr(
        analysis,
        "_base_performance",
        AsyncMock(
            return_value={
                "alpha": {
                    "outcome": analysis.outcome_stats([], known_book=True),
                    "breakdown": PnlBreakdown(realized=0.0, unrealized=0.0),
                },
                "__legacy_exit_side_mapped__": 0,
            }
        ),
    )

    async def replay(rows, *_args, synthetic_rows=None, **_kwargs):
        return {
            "complete": True,
            "outcomes": [],
            "realized": float(len(rows) + len(synthetic_rows or [])),
            "held_unrealized": 0.0,
            "orphaned_unrealized": 0.0,
            "orphaned_lots": 0,
            "ledger_closed_unrealized": 0.0,
            "ledger_closed_lots": 0,
            "unmatched_quantity": 0.0,
            "unmatched_lots": 0,
        }

    monkeypatch.setattr(analysis, "_timed_leg_replay", replay)


async def _first_performance_build(gate):
    """Build 0 is released before the first request; its result is ignored, then it fills the cache."""
    gate.release(0)
    await analysis.compute_strategy_performance("alpha")
    await _settle()
    assert analysis._SYNTHETIC_EXITS_CACHE is not None


@pytest.mark.asyncio
async def test_stale_serve_does_not_reuse_leg_book_of_older_fills(
    replay_environment, gated, monkeypatch
):
    history = replay_environment[0]
    fills = [_fill("f1", 1)]
    _performance_environment(monkeypatch, history, fills)
    try:
        await _first_performance_build(gated)
        fills.append(_fill("f2", 2))
        second = await analysis.compute_strategy_performance("alpha")  # build 1 held
        fills.append(_fill("f3", 3))
        third = await analysis.compute_strategy_performance("alpha")
        await _release_and_settle(gated, 1)
    finally:
        api_module.db_manager = None

    assert gated.calls == 2
    assert second["stats"]["realized_pnl"] == 3.0
    assert third["stats"]["realized_pnl"] == 4.0


@pytest.mark.asyncio
async def test_fresh_build_after_stale_serve_does_not_reuse_stale_leg_book(
    replay_environment, gated, monkeypatch
):
    history = replay_environment[0]
    # The f2 build carries one more exit than the f1 rows served stale.
    gated.rows_for = lambda i: [
        {"strategy_id": "alpha", "event_type": "filled"} for _ in range(i + 1)
    ]
    fills = [_fill("f1", 1)]
    _performance_environment(monkeypatch, history, fills)
    try:
        await _first_performance_build(gated)
        fills.append(_fill("f2", 2))
        stale = await analysis.compute_strategy_performance("alpha")  # build 1 held
        await _release_and_settle(gated, 1)
        cached = analysis._SYNTHETIC_EXITS_CACHE
        assert cached is not None
        assert cached[0][1] == "f2"
        fresh = await analysis.compute_strategy_performance("alpha")
    finally:
        api_module.db_manager = None

    assert gated.calls == 2
    assert stale["stats"]["realized_pnl"] == 3.0
    assert fresh["stats"]["realized_pnl"] == 4.0


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["cut_over", "source"])
async def test_stale_rows_of_another_cut_over_or_source_are_not_served(
    replay_environment, gated, other
):
    history = replay_environment[0]
    await _build_first_cache(gated)
    cached = analysis._SYNTHETIC_EXITS_CACHE
    assert cached is not None
    version, rows, cut_over = cached
    if other == "cut_over":
        history["cut_over_ms"] = 2
    else:
        analysis._SYNTHETIC_EXITS_CACHE = (
            (version[0], version[1], version[2] + 1),
            rows,
            cut_over,
        )

    with pytest.raises(analysis._AnalyticsDependencyTimeout) as raised:
        await _load("f2")

    assert raised.value.stage == "synthetic_exits"


@pytest.mark.asyncio
async def test_stuck_build_past_the_age_cap_blocks_a_second_build(gated, caplog):
    caplog.set_level("WARNING", logger=analysis.logger.name)
    with pytest.raises(analysis._AnalyticsDependencyTimeout):
        await _load("f1")  # build 0 is held: its thread keeps running
    (stuck,) = analysis._SYNTHETIC_EXITS_IN_FLIGHT.values()
    (key,) = analysis._SYNTHETIC_EXITS_STARTED
    # Fake clock: the build started longer ago than the cap.
    analysis._SYNTHETIC_EXITS_STARTED[key] -= (
        analysis._SYNTHETIC_EXITS_BUILD_MAX_SECONDS + 1
    )
    for fill_id in ("f2", "f3"):
        with pytest.raises(analysis._AnalyticsDependencyTimeout):
            await _load(fill_id)

    assert list(analysis._SYNTHETIC_EXITS_IN_FLIGHT.values()) == [stuck]
    assert not stuck.cancelled()
    stuck_logs = [r for r in caplog.records if "build stuck" in r.getMessage()]
    assert len(stuck_logs) == 1
    await _release_and_settle(gated, 0)
    assert analysis._SYNTHETIC_EXITS_IN_FLIGHT == {}
    rows, _ = await _load(
        "f4"
    )  # the old build is done: build 1 starts, the f1 rows serve
    assert len(analysis._SYNTHETIC_EXITS_IN_FLIGHT) == 1
    await _release_and_settle(gated, 1)

    assert len(rows) == 1
    assert gated.calls == 2


@pytest.mark.asyncio
async def test_cancelled_build_leaves_no_entry_and_no_cache(gated):
    with pytest.raises(analysis._AnalyticsDependencyTimeout):
        await _load("f1")
    (task,) = analysis._SYNTHETIC_EXITS_IN_FLIGHT.values()
    task.cancel()
    await _settle()

    assert analysis._SYNTHETIC_EXITS_IN_FLIGHT == {}
    assert analysis._SYNTHETIC_EXITS_CACHE is None


@pytest.mark.asyncio
async def test_stale_serve_omits_only_the_newer_build_exits(
    replay_environment, gated, monkeypatch
):
    """A stale serve may omit exits a newer build would add; it never omits the newer fills."""
    history = replay_environment[0]
    fills = [_fill("f1", 1)]
    seen: list[tuple[list[str], list[str]]] = []
    _performance_environment(monkeypatch, history, fills)
    replay = analysis._timed_leg_replay

    async def recording_replay(rows, *args, synthetic_rows=None, **kwargs):
        seen.append(
            (
                [row["_id"] for row in rows],
                [row["_id"] for row in synthetic_rows or []],
            )
        )
        return await replay(rows, *args, synthetic_rows=synthetic_rows, **kwargs)

    monkeypatch.setattr(analysis, "_timed_leg_replay", recording_replay)
    try:
        await _first_performance_build(gated)
        fills.append(_fill("f2", 2))
        await analysis.compute_strategy_performance("alpha")  # build 1 held
    finally:
        api_module.db_manager = None

    assert seen[-1] == (["f1", "f2"], ["exit-1"])
