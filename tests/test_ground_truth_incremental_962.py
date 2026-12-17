"""petrosa-data-manager#962: the incremental read returns exactly what a full windowed read returns."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from mongomock_motor import AsyncMongoMockClient

from data_manager.services import exchange_ground_truth_inputs as module

T0 = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
SPAN = timedelta(days=30)


class _Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clk = _Clock()
    monkeypatch.setattr(module, "_now", clk)
    return clk


def _row(pid, entry, stamp=None, exit_=None, timestamp=None, **extra):
    row = {
        "strategy_position_id": pid,
        "strategy_id": "s1",
        "symbol": "BTCUSDT",
        "entry_time": entry,
        "exit_time": exit_,
        "timestamp": timestamp or entry,
        **extra,
    }
    if stamp is not None:
        row["_updated_at"] = stamp
    return row


def _setup():
    db = AsyncMongoMockClient(tz_aware=True).test
    return db, SimpleNamespace(db=db)


async def _equal_to_full(cache, mongo, start, end):
    got, info = await cache.read(mongo, start, end)
    full = await module.read_position_rows(mongo, start, end)
    assert sorted(got, key=lambda r: r["strategy_position_id"]) == sorted(
        full, key=lambda r: r["strategy_position_id"]
    )
    assert info["source"] == "fresh"
    return got


@pytest.mark.asyncio
async def test_mixed_changes_match_full_read(clock):
    db, mongo = _setup()
    end = T0
    start = end - SPAN
    coll = db.strategy_positions
    old = T0 - timedelta(days=2)
    await coll.insert_many(
        [
            _row("keep", old, stamp=old),
            _row("update", old, stamp=old, side="BUY"),
            _row("leaves", old, stamp=old),
            _row("deleted", old, stamp=old),
            _row("nostamp-old", old),
        ]
    )
    cache = module.PositionRowCache()
    await _equal_to_full(cache, mongo, start, end)

    clock.now = T0 + timedelta(minutes=10)
    end2 = clock.now
    start2 = end2 - SPAN
    new_t = T0 + timedelta(minutes=5)
    await coll.insert_one(_row("inserted", new_t, stamp=new_t))
    await coll.insert_one(_row("nostamp-new", new_t))  # no _updated_at yet
    await coll.update_one(
        {"strategy_position_id": "update"},
        {"$set": {"side": "SELL", "_updated_at": new_t}},
    )
    await coll.update_one(  # moves out of the window
        {"strategy_position_id": "leaves"},
        {
            "$set": {
                "entry_time": start - timedelta(days=9),
                "exit_time": start - timedelta(days=8),
                "_updated_at": new_t,
            }
        },
    )
    got = await _equal_to_full(cache, mongo, start2, end2)
    ids = {r["strategy_position_id"] for r in got}
    assert {"inserted", "nostamp-new", "keep"} <= ids
    assert "leaves" not in ids
    assert (
        next(r for r in got if r["strategy_position_id"] == "update")["side"] == "SELL"
    )
    assert all("_id" not in r for r in got)

    # A delete inside the window is corrected by the 6 h full re-read.
    await coll.delete_one({"strategy_position_id": "deleted"})
    clock.now = T0 + timedelta(minutes=20)
    got, _ = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert "deleted" in {
        r["strategy_position_id"] for r in got
    }  # still held, the known limit
    clock.now = T0 + timedelta(hours=7)
    got = await _equal_to_full(cache, mongo, clock.now - SPAN, clock.now)
    assert "deleted" not in {r["strategy_position_id"] for r in got}


@pytest.mark.asyncio
async def test_first_call_reads_window_then_only_changed_rows(clock, monkeypatch):
    db, mongo = _setup()
    queries = []
    real = module._fetch_rows

    async def spy(mongodb, query, fields):
        queries.append(query)
        return await real(mongodb, query, fields)

    monkeypatch.setattr(module, "_fetch_rows", spy)
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)
    clock.now = T0 + timedelta(minutes=5)
    await cache.read(mongo, clock.now - SPAN, clock.now)
    assert queries[0] == module._window_prefilter(T0 - SPAN, T0)
    since = T0 - module.INCREMENTAL_MARGIN
    assert queries[1] == {
        "$or": [
            {"_updated_at": {"$gte": since}},
            {"_updated_at": {"$exists": False}, "timestamp": {"$gte": since}},
        ]
    }


@pytest.mark.asyncio
async def test_row_cap_raises_and_never_serves_a_cut_window(clock, monkeypatch):
    db, mongo = _setup()
    monkeypatch.setattr(module, "MAX_POSITION_ROWS", 2)
    t = T0 - timedelta(days=1)
    await db.strategy_positions.insert_many(
        [_row(f"r{i}", t, stamp=t) for i in range(2)]
    )
    cache = module.PositionRowCache()
    got, _ = await cache.read(mongo, T0 - SPAN, T0)
    assert len(got) == 2
    await db.strategy_positions.insert_one(_row("r2", t, stamp=T0))
    clock.now = T0 + timedelta(minutes=1)
    with pytest.raises(module.GroundTruthInputError):
        await cache.read(mongo, clock.now - SPAN, clock.now)
    assert len(cache._copies[SPAN.total_seconds()].rows) <= 2


@pytest.mark.asyncio
async def test_failure_serves_last_good_with_age_and_counts(clock, monkeypatch):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)

    async def boom(*_a, **_k):
        raise TimeoutError("atlas")

    monkeypatch.setattr(module, "_fetch_rows", boom)
    counter = module.position_read_total.labels("incremental", "failure")
    before = counter._value.get()
    clock.now = T0 + timedelta(minutes=30)
    got, info = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert [r["strategy_position_id"] for r in got] == ["a"]
    assert info == {"source": "last_good", "age_seconds": 1800.0}
    assert counter._value.get() == before + 1


@pytest.mark.asyncio
async def test_copy_older_than_24h_is_not_served(clock, monkeypatch):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)

    async def boom(*_a, **_k):
        raise TimeoutError("atlas")

    monkeypatch.setattr(module, "_fetch_rows", boom)
    clock.now = T0 + timedelta(hours=24, seconds=1)
    with pytest.raises(TimeoutError):
        await cache.read(mongo, clock.now - SPAN, clock.now)


@pytest.mark.asyncio
async def test_failure_without_a_copy_raises_as_before(clock, monkeypatch):
    _db, mongo = _setup()

    async def boom(*_a, **_k):
        raise TimeoutError("atlas")

    monkeypatch.setattr(module, "_fetch_rows", boom)
    with pytest.raises(TimeoutError):
        await module.PositionRowCache().read(mongo, T0 - SPAN, T0)


@pytest.mark.asyncio
async def test_windows_are_cached_separately_and_bounded(clock):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    for days in (1, 5, 10, 20, 30):
        got, _ = await cache.read(mongo, T0 - timedelta(days=days), T0)
        assert len(got) == 1 or days == 1
    assert len(cache._copies) == module.MAX_CACHED_WINDOWS


def _fetch_spy(monkeypatch):
    queries = []
    real = module._fetch_rows

    async def spy(mongodb, query, fields):
        queries.append(query)
        return await real(mongodb, query, fields)

    monkeypatch.setattr(module, "_fetch_rows", spy)
    return queries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("elapsed", "mode_full"),
    [
        (module.FULL_REREAD_INTERVAL - timedelta(seconds=1), False),
        (module.FULL_REREAD_INTERVAL, True),
    ],
)
async def test_full_reread_happens_at_the_interval(
    clock, monkeypatch, elapsed, mode_full
):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)
    # A later read in between must not reset the full-read clock.
    clock.now = T0 + timedelta(minutes=1)
    await cache.read(mongo, clock.now - SPAN, clock.now)
    queries = _fetch_spy(monkeypatch)
    clock.now = T0 + elapsed
    await cache.read(mongo, clock.now - SPAN, clock.now)
    is_full = queries[0] == module._window_prefilter(clock.now - SPAN, clock.now)
    assert is_full is mode_full


@pytest.mark.asyncio
async def test_earlier_end_forces_a_full_read(clock, monkeypatch):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=5), stamp=T0))
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)
    queries = _fetch_spy(monkeypatch)
    end = T0 - timedelta(days=2)  # a report for an earlier window of the same length
    got, _ = await cache.read(mongo, end - SPAN, end)
    assert queries == [module._window_prefilter(end - SPAN, end)]
    assert [r["strategy_position_id"] for r in got] == ["a"]


@pytest.mark.asyncio
async def test_unchanged_row_ages_out_of_the_window(clock):
    db, mongo = _setup()
    entry = T0 - SPAN + timedelta(minutes=30)  # leaves the window within the hour
    await db.strategy_positions.insert_one(
        _row("aging", entry, stamp=entry, exit_=entry + timedelta(minutes=10))
    )
    cache = module.PositionRowCache()
    got, _ = await cache.read(mongo, T0 - SPAN, T0)
    assert len(got) == 1
    clock.now = T0 + timedelta(
        hours=2
    )  # untouched, now older than the window, no full re-read yet
    got = await _equal_to_full(cache, mongo, clock.now - SPAN, clock.now)
    assert got == []


@pytest.mark.asyncio
async def test_stale_copy_is_served_at_exactly_24h(clock, monkeypatch):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)

    async def boom(*_a, **_k):
        raise TimeoutError("atlas")

    monkeypatch.setattr(module, "_fetch_rows", boom)
    clock.now = T0 + timedelta(hours=24)
    got, info = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert len(got) == 1 and info["source"] == "last_good"
    assert info["age_seconds"] == 24 * 3600.0


@pytest.mark.asyncio
@pytest.mark.parametrize(("lag_seconds", "seen"), [(59, True), (61, False)])
async def test_incremental_cut_overlaps_the_previous_read_by_the_margin(
    clock, lag_seconds, seen
):
    db, mongo = _setup()
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)
    # Written with a stamp that lags the previous read start (a pod clock behind this one).
    stamp = T0 - timedelta(seconds=lag_seconds)
    await db.strategy_positions.insert_one(
        _row("skewed", T0 - timedelta(days=1), stamp=stamp)
    )
    clock.now = T0 + timedelta(minutes=1)
    got, _ = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert ("skewed" in {r["strategy_position_id"] for r in got}) is seen


@pytest.mark.asyncio
async def test_row_cap_is_exact_on_full_and_incremental_reads(clock, monkeypatch):
    db, mongo = _setup()
    monkeypatch.setattr(module, "MAX_POSITION_ROWS", 3)
    t = T0 - timedelta(days=1)
    await db.strategy_positions.insert_many(
        [_row(f"r{i}", t, stamp=t) for i in range(3)]
    )
    cache = module.PositionRowCache()
    got, _ = await cache.read(mongo, T0 - SPAN, T0)  # exactly the cap is fine
    assert len(got) == 3
    await db.strategy_positions.insert_one(_row("r3", t, stamp=T0))
    clock.now = T0 + timedelta(minutes=1)
    with pytest.raises(module.GroundTruthInputError):
        await cache.read(mongo, clock.now - SPAN, clock.now)  # merged = 4
    with pytest.raises(module.GroundTruthInputError):
        await module.PositionRowCache().read(
            mongo, clock.now - SPAN, clock.now
        )  # full = 4


@pytest.mark.asyncio
async def test_row_cap_applies_to_the_fetch_itself(clock, monkeypatch):
    db, mongo = _setup()
    monkeypatch.setattr(module, "MAX_POSITION_ROWS", 2)
    t = T0 - timedelta(days=1)
    await db.strategy_positions.insert_many(
        [_row(f"r{i}", t, stamp=t) for i in range(3)]
    )
    with pytest.raises(module.GroundTruthInputError):
        await module._fetch_rows(mongo, {}, {"_id": 1})
    monkeypatch.setattr(module, "MAX_POSITION_ROWS", 3)
    assert len(await module._fetch_rows(mongo, {}, {"_id": 1})) == 3


@pytest.mark.asyncio
async def test_pinned_window_is_not_evicted_by_other_windows(clock):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    for days in (30, 1, 5, 10, 20, 7, 3):
        await cache.read(mongo, T0 - timedelta(days=days), T0)
    keys = set(cache._copies)
    assert module.PINNED_WINDOW_SECONDS in keys
    assert len(keys) == module.MAX_CACHED_WINDOWS
    # The others are dropped least recently refreshed first.
    assert keys == {30 * 86400.0, 7 * 86400.0, 3 * 86400.0}


@pytest.mark.asyncio
async def test_refreshed_window_is_kept_over_a_staler_one(clock):
    db, mongo = _setup()
    cache = module.PositionRowCache()
    for days in (1, 5, 10):
        await cache.read(mongo, T0 - timedelta(days=days), T0)
    await cache.read(mongo, T0 - timedelta(days=1), T0)  # 1 is now the freshest
    await cache.read(mongo, T0 - timedelta(days=20), T0)  # evicts 5, the stalest
    assert set(cache._copies) == {86400.0, 10 * 86400.0, 20 * 86400.0}


@pytest.mark.asyncio
async def test_compute_ground_truth_reports_a_last_good_marker(monkeypatch):
    class _Cache:
        async def read(self, *_a):
            return [], {"source": "last_good", "age_seconds": 120.0}

    monkeypatch.setattr(module, "POSITION_CACHE", _Cache())
    monkeypatch.setattr(
        module,
        "read_order_journal",
        lambda *_a: ({}, {}, set(), []),
    )

    class _Client:
        async def fills(self, *_a):
            return []

        async def orders(self, *_a):
            return []

    db_manager = SimpleNamespace(mongodb_adapter=object(), mysql_adapter=object())
    report = await module.compute_ground_truth(db_manager, 30.0, client=_Client())
    assert report["metadata"]["position_rows_source"] == "last_good"
    assert report["metadata"]["position_rows_age_seconds"] == 120.0


@pytest.mark.asyncio
async def test_fresh_report_has_no_marker(monkeypatch):
    class _Cache:
        async def read(self, *_a):
            return [], {"source": "fresh", "age_seconds": 0.0}

    monkeypatch.setattr(module, "POSITION_CACHE", _Cache())
    monkeypatch.setattr(module, "read_order_journal", lambda *_a: ({}, {}, set(), []))
    db_manager = SimpleNamespace(mongodb_adapter=object(), mysql_adapter=object())
    report = await module.compute_ground_truth(
        db_manager, 30.0, client=SimpleNamespace()
    )
    assert "position_rows_source" not in report["metadata"]


def _boom(monkeypatch):
    async def boom(*_a, **_k):
        raise TimeoutError("atlas")

    monkeypatch.setattr(module, "_fetch_rows", boom)


@pytest.mark.asyncio
async def test_last_good_age_counts_from_the_last_successful_read(clock, monkeypatch):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)
    clock.now = T0 + timedelta(hours=1)  # incremental success: the age restarts here
    await cache.read(mongo, clock.now - SPAN, clock.now)
    _boom(monkeypatch)
    clock.now = T0 + timedelta(hours=1, minutes=10)
    _, info = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert info == {"source": "last_good", "age_seconds": 600.0}
    clock.now = T0 + timedelta(hours=1, minutes=20)  # a failure does not reset the age
    _, info = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert info["age_seconds"] == 1200.0


@pytest.mark.asyncio
async def test_last_good_serves_only_rows_inside_the_requested_window(
    clock, monkeypatch
):
    db, mongo = _setup()
    day = timedelta(days=1)
    await db.strategy_positions.insert_many(
        [
            _row("inside", T0 - 2 * day, stamp=T0),
            _row("ages-out", T0 - timedelta(days=29, hours=22), stamp=T0),
        ]
    )
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)
    _boom(monkeypatch)
    clock.now = T0 + timedelta(hours=12)  # "ages-out" now lies before the window start
    got, info = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert info["source"] == "last_good"
    assert [r["strategy_position_id"] for r in got] == ["inside"]


@pytest.mark.asyncio
async def test_rows_outside_the_window_are_excluded_on_full_and_incremental(clock):
    db, mongo = _setup()
    day = timedelta(days=1)
    await db.strategy_positions.insert_many(
        [
            _row("in", T0 - day, stamp=T0 - day),
            _row("old", T0 - 40 * day, stamp=T0 - 40 * day),
        ]
    )
    cache = module.PositionRowCache()
    got, _ = await cache.read(mongo, T0 - SPAN, T0)
    assert [r["strategy_position_id"] for r in got] == ["in"]
    clock.now = T0 + timedelta(minutes=5)
    new_t = T0 + timedelta(minutes=2)
    # Changed after the last read, but entirely before the window: never enters the copy.
    await db.strategy_positions.insert_one(_row("old2", T0 - 50 * day, stamp=new_t))
    got, _ = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert [r["strategy_position_id"] for r in got] == ["in"]


@pytest.mark.asyncio
async def test_rows_without_an_id_are_keyed_by_mongo_id(clock):
    """Documented rule: no strategy_position_id means the row is keyed by its _id (never merged with others)."""
    db, mongo = _setup()
    old = T0 - timedelta(days=2)
    first = await db.strategy_positions.insert_one(
        {"strategy_id": "s1", "entry_time": old, "timestamp": old, "_updated_at": old}
    )
    await db.strategy_positions.insert_one(
        {"strategy_id": "s2", "entry_time": old, "timestamp": old, "_updated_at": old}
    )
    cache = module.PositionRowCache()
    got, _ = await cache.read(mongo, T0 - SPAN, T0)
    assert sorted(r["strategy_id"] for r in got) == ["s1", "s2"]
    clock.now = T0 + timedelta(minutes=5)
    await db.strategy_positions.update_one(
        {"_id": first.inserted_id},
        {"$set": {"symbol": "ETHUSDT", "_updated_at": T0 + timedelta(minutes=1)}},
    )
    got, _ = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert sorted((r["strategy_id"], r.get("symbol")) for r in got) == [
        ("s1", "ETHUSDT"),
        ("s2", None),
    ]
    assert all("_id" not in r for r in got)


@pytest.mark.asyncio
async def test_duplicate_position_ids_collapse_to_one_row(clock):
    """Documented rule: rows sharing a strategy_position_id are one position; the last one read wins."""
    db, mongo = _setup()
    old = T0 - timedelta(days=2)
    await db.strategy_positions.insert_many(
        [
            _row("dup", old, stamp=old, side="BUY"),
            _row("dup", old, stamp=old, side="SELL"),
        ]
    )
    cache = module.PositionRowCache()
    got, _ = await cache.read(mongo, T0 - SPAN, T0)
    assert [(r["strategy_position_id"], r["side"]) for r in got] == [("dup", "SELL")]
    clock.now = T0 + timedelta(minutes=5)
    await db.strategy_positions.insert_one(
        _row("dup", old, stamp=T0 + timedelta(minutes=1), side="HOLD")
    )
    got, _ = await cache.read(mongo, clock.now - SPAN, clock.now)
    assert [(r["strategy_position_id"], r["side"]) for r in got] == [("dup", "HOLD")]
    assert len(cache._copies[SPAN.total_seconds()].rows) == 1


@pytest.mark.asyncio
async def test_a_different_database_handle_resets_the_copies(clock, monkeypatch):
    db1, mongo1 = _setup()
    old = T0 - timedelta(days=2)
    await db1.strategy_positions.insert_one(_row("one", old, stamp=old))
    cache = module.PositionRowCache()
    await cache.read(mongo1, T0 - SPAN, T0)
    db2, mongo2 = _setup()
    await db2.strategy_positions.insert_one(_row("two", old, stamp=old))
    clock.now = T0 + timedelta(minutes=5)
    got, _ = await cache.read(mongo2, clock.now - SPAN, clock.now)
    assert [r["strategy_position_id"] for r in got] == ["two"]  # full read, no merge
    assert cache._owner is mongo2
    assert len(cache._copies) == 1
    # The same handle keeps its copy: a failure serves it.
    _boom(monkeypatch)
    got, info = await cache.read(mongo2, clock.now - SPAN, clock.now)
    assert info["source"] == "last_good" and len(got) == 1
    # A new handle never serves the old handle's copy.
    with pytest.raises(TimeoutError):
        await cache.read(mongo1, clock.now - SPAN, clock.now)


@pytest.mark.asyncio
async def test_read_counter_counts_each_mode_and_result_once(clock, monkeypatch):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))

    def count(mode, result):
        return module.position_read_total.labels(mode, result)._value.get()

    base = {
        k: count(*k)
        for k in [
            ("full", "success"),
            ("incremental", "success"),
            ("incremental", "failure"),
            ("full", "failure"),
        ]
    }
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - SPAN, T0)
    assert count("full", "success") == base[("full", "success")] + 1
    assert count("incremental", "success") == base[("incremental", "success")]
    clock.now = T0 + timedelta(minutes=5)
    await cache.read(mongo, clock.now - SPAN, clock.now)
    assert count("full", "success") == base[("full", "success")] + 1
    assert count("incremental", "success") == base[("incremental", "success")] + 1
    assert count("incremental", "failure") == base[("incremental", "failure")]
    _boom(monkeypatch)
    clock.now = T0 + timedelta(minutes=10)
    await cache.read(mongo, clock.now - SPAN, clock.now)
    assert count("incremental", "failure") == base[("incremental", "failure")] + 1
    assert count("full", "failure") == base[("full", "failure")]
    assert count("incremental", "success") == base[("incremental", "success")] + 1


@pytest.mark.asyncio
async def test_inactive_copies_are_dropped_after_the_ttl_and_the_pinned_one_kept(clock):
    """petrosa-data-manager#1006: an unrequested span must not keep its rows alive forever."""
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    for days in (30, 5, 10):
        await cache.read(mongo, T0 - timedelta(days=days), T0)
    assert len(cache._copies) == 3
    clock.now = T0 + module.INACTIVE_WINDOW_TTL + timedelta(seconds=1)
    await cache.read(mongo, clock.now - timedelta(days=7), clock.now)
    assert set(cache._copies) == {30 * 86400.0, 7 * 86400.0}


@pytest.mark.asyncio
async def test_a_copy_inside_the_ttl_is_kept(clock):
    db, mongo = _setup()
    await db.strategy_positions.insert_one(_row("a", T0 - timedelta(days=1), stamp=T0))
    cache = module.PositionRowCache()
    await cache.read(mongo, T0 - timedelta(days=5), T0)
    clock.now = T0 + module.INACTIVE_WINDOW_TTL - timedelta(seconds=1)
    await cache.read(mongo, clock.now - timedelta(days=7), clock.now)
    assert set(cache._copies) == {5 * 86400.0, 7 * 86400.0}
