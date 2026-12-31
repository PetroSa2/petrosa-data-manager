"""petrosa-data-manager#823: round fills come from the MySQL historic copy plus uncopied Mongo docs."""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from mongomock_motor import AsyncMongoMockClient
from pymongo.errors import NetworkTimeout

import constants
from data_manager.api.routes import analysis
from data_manager.services.report_precompute import ReportPrecomputer

NOW = datetime.now(UTC)


def _mysql_row(
    order_id, side, qty, price, minutes_ago, strategy="order_flow_imbalance"
):
    return {
        "event_key": f"{order_id}:filled",
        "decision_id": f"d-{order_id}",
        "strategy_id": strategy,
        "order_id": order_id,
        "event_type": "filled",
        "timestamp": (NOW - timedelta(minutes=minutes_ago)).replace(tzinfo=None),
        "reason": None,
        "symbol": "BTCUSDT",
        "side": side,
        "qty": Decimal(str(qty)),
        "fill_qty": Decimal(str(qty)),
        "fill_quantity": None,
        "price": Decimal(str(price)),
        "fill_price": Decimal(str(price)),
        "fill_time": None,
        "fee": Decimal("0.01"),
        "fee_asset": "USDT",
        "pnl": None,
        "payload": json.dumps({"position_side": "LONG"}),
    }


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None


class _Connection:
    def __init__(self, mysql):
        self.mysql = mysql

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params):
        self.mysql.calls.append((str(statement), params))
        if self.mysql.error:
            raise self.mysql.error
        if "ledger_exchange_positions_snapshot" in str(statement):
            return _Result([])  # no exchange history: these rows are fills
        return _Result(self.mysql.rows)


class FakeMySQL:
    def __init__(self, rows=None, error=None):
        self.rows = rows or []
        self.error = error
        self.calls: list = []

    def _ensure_connected(self):
        return SimpleNamespace(begin=lambda: _Connection(self))


def test_round_overlay_snapshot_without_timestamp_is_unavailable():
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    repository = object.__new__(LedgerRepository)
    repository._run = lambda *args, **kwargs: _Result([{"as_of_ms": None}])

    assert repository.round_overlay_snapshot() == {"as_of_ms": None, "rows": []}


class _Cursor:
    def __init__(self, collection, query):
        self.collection, self.query = collection, query

    def sort(self, *_args):
        return self

    async def to_list(self, length):
        self.collection.queries.append(self.query)
        if self.collection.error and "mysql_copied_at" in self.query:
            raise self.collection.error
        return list(self.collection.docs)


class FakeCollection:
    def __init__(self, docs=None, error=None):
        self.docs = docs or []
        self.error = error
        self.queries: list = []

    def find(self, query, projection=None):
        return _Cursor(self, query)


def _fresh_snapshot():
    # The time of the call, not NOW: a full run can pass the 30 min snapshot limit after collection.
    return {"as_of_ms": int(datetime.now(UTC).timestamp() * 1000), "rows": []}


def _manager(collection, mysql):
    mongodb = SimpleNamespace(
        analytics_db={"execution_events": collection}, db=object()
    )
    return SimpleNamespace(mongodb_adapter=mongodb, mysql_adapter=mysql)


@pytest.fixture(autouse=True)
def _overlay_off(monkeypatch):
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "off")


def test_mysql_row_takes_the_mongo_document_shape():
    doc = analysis._mysql_round_row(_mysql_row("o1", "BUY", 0.01, 50000, 5))
    assert doc["fill_qty"] == pytest.approx(0.01) and isinstance(doc["fill_qty"], float)
    assert doc["timestamp"].tzinfo is not None
    assert doc["payload"] == {"position_side": "LONG"}
    bad = analysis._mysql_round_row(
        {**_mysql_row("o2", "BUY", 1, 1, 1), "payload": "{"}
    )
    assert bad["payload"] == {}


def test_merge_keeps_each_event_once_in_time_order():
    later = {"order_id": "a", "event_type": "filled", "timestamp": NOW, "src": "mysql"}
    earlier = {"order_id": "b", "event_type": "filled", "timestamp": NOW - timedelta(1)}
    dup = {"order_id": "a", "event_type": "filled", "timestamp": NOW, "src": "mongo"}
    merged = analysis._merge_round_fills([later], [dup, earlier], cap=10)
    assert [r["order_id"] for r in merged] == ["b", "a"]
    assert merged[1]["src"] == "mysql"
    assert len(analysis._merge_round_fills([later], [earlier], cap=1)) == 1


@pytest.mark.asyncio
async def test_rounds_read_mysql_and_only_uncopied_mongo_docs():
    mysql = FakeMySQL(
        [
            _mysql_row("o1", "BUY", 0.01, 50000, 120),
            _mysql_row("o2", "SELL", 0.01, 50100, 60),
        ]
    )
    collection = FakeCollection()
    report = await analysis.compute_closed_rounds(
        _manager(collection, mysql), "order_flow_imbalance", 90
    )

    sql, params = mysql.calls[0]
    assert "FROM execution_events" in sql and "strategy_id = :strategy_id" in sql
    assert params["strategy_id"] == "order_flow_imbalance"
    assert params["events"] == ["filled", "partial_fill"]
    assert params["start"].tzinfo is None  # MySQL stores naive UTC
    [mongo_query] = collection.queries
    assert mongo_query["mysql_copied_at"] == {"$exists": False}
    assert report["metadata"]["fills_read"] == 2
    assert report["metadata"]["fills_source"] == "mysql"
    assert report["metadata"]["uncopied_read"] == "ok"
    assert report["strategies"]["order_flow_imbalance"]["fills"] == 2
    assert report.get("status") != "partial"


@pytest.mark.asyncio
async def test_mysql_failure_falls_back_to_the_mongo_read():
    mongo_fill = analysis._mysql_round_row(_mysql_row("m1", "BUY", 0.01, 50000, 30))
    collection = FakeCollection(docs=[mongo_fill])
    report = await analysis.compute_closed_rounds(
        _manager(collection, FakeMySQL(error=RuntimeError("mysql down"))),
        "order_flow_imbalance",
        90,
    )
    [mongo_query] = collection.queries
    assert "mysql_copied_at" not in mongo_query
    assert report["metadata"]["fills_source"] == "mongo"
    assert report["metadata"]["fills_read"] == 1


@pytest.mark.asyncio
async def test_uncopied_failure_keeps_mysql_rows_and_reports_partial():
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    collection = FakeCollection(error=NetworkTimeout("slow atlas"))
    report = await analysis.compute_closed_rounds(
        _manager(collection, mysql), "order_flow_imbalance", 90
    )
    assert report["metadata"]["fills_read"] == 1
    assert report["metadata"]["uncopied_read"] == "failed"
    assert report["status"] == "partial"


@pytest.mark.asyncio
async def test_any_mongo_error_on_the_uncopied_read_is_partial_not_500():
    from pymongo.errors import ServerSelectionTimeoutError

    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    collection = FakeCollection(error=ServerSelectionTimeoutError("no primary"))
    report = await analysis.compute_closed_rounds(
        _manager(collection, mysql), "order_flow_imbalance", 90
    )
    assert report["status"] == "partial"
    assert report["metadata"]["fills_read"] == 1


@pytest.mark.asyncio
async def test_mongo_only_fill_is_merged_and_a_copied_one_counted_once():
    """A fill whose dual-write failed is only in Mongo; one in both stores is counted once."""
    in_both = _mysql_row("o1", "BUY", 0.01, 50000, 120)
    mysql = FakeMySQL([in_both])
    mongo_only = analysis._mysql_round_row(_mysql_row("o2", "SELL", 0.01, 50100, 30))
    duplicate = analysis._mysql_round_row(in_both)
    collection = FakeCollection(docs=[duplicate, mongo_only])
    report = await analysis.compute_closed_rounds(
        _manager(collection, mysql), "order_flow_imbalance", 90
    )
    assert report["metadata"]["fills_read"] == 2
    assert report["strategies"]["order_flow_imbalance"]["fills"] == 2


@pytest.mark.asyncio
async def test_sql_bounds_order_and_uncopied_lookback():
    mysql = FakeMySQL([])
    collection = FakeCollection()
    await analysis.compute_closed_rounds(
        _manager(collection, mysql), "order_flow_imbalance", 90
    )
    sql, params = mysql.calls[0]
    assert "timestamp >= :start AND timestamp <= :end" in sql
    assert "ORDER BY timestamp LIMIT :cap" in sql and "DESC" not in sql
    assert "MAX_EXECUTION_TIME" in sql
    assert params["end"] - params["start"] == timedelta(days=90)
    [mongo_query] = collection.queries
    since = mongo_query["timestamp"]["$gte"]
    assert mongo_query["timestamp"]["$lte"] - since == timedelta(
        seconds=analysis._ROUND_UNCOPIED_LOOKBACK_SECONDS
    )


@pytest.mark.asyncio
async def test_report_mode_global_read_uses_mysql(monkeypatch):
    """The default orphan-marking mode reads every strategy's fills first (no strategy filter)."""
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    collection = FakeCollection()
    report = await analysis.compute_closed_rounds(_manager(collection, mysql), None, 30)
    sql, params = mysql.calls[0]
    assert "strategy_id = :strategy_id" not in sql and "strategy_id" not in params
    assert report["metadata"]["fills_source"] == "mysql"
    assert report["metadata"]["fills_read"] == 1


@pytest.mark.asyncio
async def test_rounds_request_reads_live_closed_order_ids(monkeypatch):
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    collection = FakeCollection()

    class NoLiveRead:
        def __init__(self, mysql, mongodb):
            self.mysql = mysql
            self.mongodb = mongodb

        def round_exchange_history(self):
            return {"cut_over_ms": None, "snapshots": []}

        def round_overlay_snapshot(self):
            return _fresh_snapshot()

        def closed_entry_order_ids(self):
            return set()

        async def live_closed_entry_order_ids(self):
            return {"o1"}

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository", NoLiveRead
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    report = await analysis.compute_closed_rounds(_manager(collection, mysql), None, 30)

    assert report["orphan_overlay"] == "enabled"
    assert report["strategies"]["order_flow_imbalance"]["ledger_closed_rounds"] == 1


@pytest.mark.asyncio
async def test_strategy_rounds_records_scoped_total_stage(monkeypatch):
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    collection = FakeCollection()
    stages = []

    monkeypatch.setattr(
        analysis,
        "record_report_stage",
        lambda *args, **kwargs: stages.append((args, kwargs)),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "off")
    await analysis.compute_closed_rounds(
        _manager(collection, mysql), "order_flow_imbalance", 30
    )

    assert any(
        args[1] == "total" and kwargs["scope"] == "strategy" for args, kwargs in stages
    )


@pytest.mark.asyncio
async def test_missing_snapshot_is_reported_as_unavailable(monkeypatch):
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    collection = FakeCollection()

    class MissingSnapshot:
        def __init__(self, mysql, mongodb):
            self.mysql = mysql
            self.mongodb = mongodb

        def round_exchange_history(self):
            return {"cut_over_ms": None, "snapshots": []}

        def round_overlay_snapshot(self):
            return {"as_of_ms": None, "rows": []}

        def closed_entry_order_ids(self):
            return set()

        async def live_closed_entry_order_ids(self):
            return set()

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        MissingSnapshot,
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    report = await analysis.compute_closed_rounds(_manager(collection, mysql), None, 30)

    assert report["orphan_overlay"] == "missing"


@pytest.mark.asyncio
async def test_failed_exchange_history_read_never_replaces_a_complete_report_1159(
    monkeypatch,
):
    leg = {"symbol": "BTCUSDT", "position_side": "LONG", "quantity": 0.01}
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    history_down = False

    def history(self):
        if history_down:
            raise RuntimeError("mysql gone away")
        # The leg is gone from the second snapshot: a synthetic exit closes the round.
        return {
            "cut_over_ms": now_ms - 86_400_000,
            "snapshots": [
                {
                    "as_of_ms": now_ms - 3_600_000,
                    "rows": [{**leg, "mark_price": 51000.0}],
                },
                {"as_of_ms": now_ms - 60_000, "rows": []},
            ],
        }

    repo = _repo_reads(closed=set)
    monkeypatch.setattr(repo, "round_exchange_history", history)
    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository", repo
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "apply")
    manager = _manager(
        FakeCollection(), FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    )
    cache: Any = AsyncMongoMockClient()["live"]
    precomputer = ReportPrecomputer(
        SimpleNamespace(mongodb_adapter=SimpleNamespace(db=cache))
    )

    async def compute():
        return await analysis.compute_closed_rounds(manager, None, 30)

    await precomputer._refresh("rounds", compute)
    history_down = True
    failed = await compute()
    await precomputer._refresh("rounds", compute)
    served = await precomputer.get("rounds", window_days=30)

    assert failed["status"] == "partial"
    assert failed["orphan_overlay"] == "enabled"
    assert failed["strategies"]["order_flow_imbalance"]["open_rounds"] == 1
    assert served is not None
    kept = served["strategies"]["order_flow_imbalance"]
    assert (kept["closed_rounds"], kept["open_rounds"]) == (1, 0)


@pytest.mark.asyncio
async def test_live_store_runtime_error_is_partial_with_the_overlay_left_off(
    monkeypatch,
):
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    collection = FakeCollection()

    class BrokenLiveRead:
        def __init__(self, mysql, mongodb):
            self.mysql = mysql
            self.mongodb = mongodb

        def round_exchange_history(self):
            return {"cut_over_ms": None, "snapshots": []}

        def round_overlay_snapshot(self):
            return _fresh_snapshot()

        def closed_entry_order_ids(self):
            return set()

        async def live_closed_entry_order_ids(self):
            raise RuntimeError("mongo down")

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        BrokenLiveRead,
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    report = await analysis.compute_closed_rounds(_manager(collection, mysql), None, 30)

    assert report["orphan_overlay"] == "partial"
    assert report["status"] == "partial"
    assert report["strategies"]["order_flow_imbalance"].get("orphaned_lots", 0) == 0


@pytest.mark.asyncio
async def test_live_closed_order_timeout_is_partial_with_the_overlay_left_off(
    monkeypatch,
):
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    collection = FakeCollection()
    # The live read cannot finish inside the budget: it waits for a gate opened after the call. A sleep longer
    # than the budget is not enough: the historic reads run beside it, and when they take longer than the sleep
    # the live read is already done when its result is awaited, so nothing times out (#975).
    live_gate = asyncio.Event()

    class SlowLiveRead:
        def __init__(self, mysql, mongodb):
            self.mysql = mysql
            self.mongodb = mongodb

        def round_exchange_history(self):
            return {"cut_over_ms": None, "snapshots": []}

        def round_overlay_snapshot(self):
            return _fresh_snapshot()

        def closed_entry_order_ids(self):
            return {"o1"}

        async def live_closed_entry_order_ids(self):
            await live_gate.wait()
            return {"live-closure"}

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository", SlowLiveRead
    )
    monkeypatch.setattr(analysis, "_LIVE_CLOSED_IDS_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    try:
        # the outer bound turns a lost timeout (a hang) into a failure instead of a stuck run
        report = await asyncio.wait_for(
            analysis.compute_closed_rounds(_manager(collection, mysql), None, 30), 10
        )
    finally:
        live_gate.set()
        await asyncio.sleep(0)  # let the shielded read finish

    assert report["orphan_overlay"] == "partial"
    assert report["status"] == "partial"
    assert report["strategies"]["order_flow_imbalance"].get("orphaned_lots", 0) == 0


def _repo_with_live(live, closed=frozenset()):
    class Repo:
        def __init__(self, mysql, mongodb):
            pass

        def round_exchange_history(self):
            return {"cut_over_ms": None, "snapshots": []}

        def round_overlay_snapshot(self):
            return _fresh_snapshot()

        def closed_entry_order_ids(self):
            return set(closed)

        live_closed_entry_order_ids = live

    return Repo


@pytest.mark.asyncio
async def test_default_live_budget_waits_for_a_normal_read(monkeypatch):
    """The default budget is far above 10 ms: a 50 ms live read is used, not timed out."""

    async def live(self):
        await asyncio.sleep(0.05)
        return {"o1"}

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _repo_with_live(live),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    report = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )

    assert report["orphan_overlay"] == "enabled"
    assert report["strategies"]["order_flow_imbalance"]["ledger_closed_rounds"] == 1


@pytest.mark.asyncio
async def test_failed_historic_read_leaves_the_shared_live_read_running(monkeypatch):
    cancelled = []

    async def live(self):
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return {"o1"}

    Repo = _repo_with_live(live)

    def broken(self):
        raise RuntimeError("mysql down")

    Repo.closed_entry_order_ids = broken
    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository", Repo
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    report = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )
    await asyncio.sleep(0.15)

    # #999: other requests may wait on the shared read, so it is never cancelled; it refreshes the last-good copy.
    assert report["orphan_overlay"] == "missing"
    assert cancelled == []
    assert analysis._live_closed_last_good[1] == {"o1"}


@pytest.mark.asyncio
async def test_fills_read_timeout_still_records_the_total_stage(monkeypatch):
    stages = []
    monkeypatch.setattr(
        analysis,
        "record_report_stage",
        lambda *args, **kwargs: stages.append((args[1], kwargs["scope"])),
    )

    class TimeoutCollection:
        def find(self, query, projection=None):
            raise NetworkTimeout("read timed out")

    collection = TimeoutCollection()
    report = await analysis.compute_closed_rounds(
        _manager(collection, None), "order_flow_imbalance", 30
    )

    assert report["status"] == "partial"
    assert ("total", "strategy") in stages


class _SlowLiveMongo:
    """The live position stores as the real repository reads them: flat status queries, delayed reads."""

    def __init__(self, delays):
        self.delays = delays
        self.queries = []
        self.db = {
            "positions": self._collection("positions"),
            "strategy_positions": self._collection("strategy_positions"),
        }

    def _collection(self, name):
        mongo = self

        class _Cursor:
            def __init__(self, delay):
                self.delay = delay

            async def to_list(self, length=None):
                await asyncio.sleep(self.delay)
                return [{"count": 1, "chunks": ["o1\n"]}]

        class _Collection:
            def aggregate(self, pipeline):
                mongo.queries.append((name, pipeline[0]["$match"]))
                return _Cursor(mongo.delays.pop(0) if mongo.delays else 0.0)

        return _Collection()


@pytest.mark.asyncio
async def test_slow_live_refresh_serves_the_last_good_ids_and_refreshes_in_background(
    monkeypatch,
):
    """#955: a refresh past its budget (real query shape) keeps the overlay enabled from the last good copy."""
    from data_manager.db.repositories.ledger_repository import LedgerRepository

    # 4 reads per call (2 stores x 2 statuses): the first call is fast, the second has one slow read.
    mongo = _SlowLiveMongo([0.0] * 4 + [0.3])

    class Repo(LedgerRepository):
        def __init__(self, mysql, mongodb):
            super().__init__(None, mongo)

        def round_exchange_history(self):
            return {"cut_over_ms": None, "snapshots": []}

        def round_overlay_snapshot(self):
            return _fresh_snapshot()

        def closed_entry_order_ids(self):
            return {"o1"}

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository", Repo
    )
    monkeypatch.setattr(analysis, "_LIVE_CLOSED_IDS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])

    first = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )
    assert first["orphan_overlay"] == "enabled"
    refreshed_at = analysis._live_closed_last_good[0]

    second = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )
    assert second["orphan_overlay"] == "enabled"
    assert second.get("status") != "partial"
    assert all(
        q["status"] in ("closed_externally", "reconciled_to_exchange")
        for _name, q in mongo.queries
    )

    await asyncio.sleep(0.5)
    assert analysis._live_closed_last_good[0] > refreshed_at


def _closed_only_in_live_repo(live):
    """The id o1 is known only to the live read: the historic MySQL copy is empty."""
    return _repo_with_live(live)


@pytest.mark.asyncio
async def test_failed_refresh_serves_the_last_good_ids_and_marks_the_copy(monkeypatch):
    """#955: a failed refresh keeps the overlay, uses the copied ids, says so, and never overwrites the copy."""
    reads = []

    async def live(self):
        reads.append(1)
        if len(reads) == 1:
            return {"o1"}
        raise NetworkTimeout("live read timed out")

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _closed_only_in_live_repo(live),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])

    first = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )
    assert first["orphan_overlay"] == "enabled"
    assert "overlay_source" not in first
    assert "overlay_age_seconds" not in first
    kept = analysis._live_closed_last_good
    assert kept[1] == {"o1"}

    second = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )
    assert second["orphan_overlay"] == "enabled"
    assert second.get("status") != "partial"
    assert second["strategies"]["order_flow_imbalance"]["ledger_closed_rounds"] == 1
    assert second["overlay_source"] == "last_good"
    assert 0 <= second["overlay_age_seconds"] < 5
    assert analysis._live_closed_last_good is kept


@pytest.mark.asyncio
async def test_copy_from_the_last_refresh_pass_still_covers_a_missed_read_1159(
    monkeypatch,
):
    async def live(self):
        raise NetworkTimeout("live read timed out")

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _closed_only_in_live_repo(live),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    analysis._live_closed_last_good = (
        analysis.monotonic() - constants.REPORT_SLIPPAGE_INTERVAL_SECONDS - 1,
        {"o1"},
    )
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    report = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )

    assert report["orphan_overlay"] == "enabled"
    assert report["overlay_source"] == "last_good"


@pytest.mark.asyncio
async def test_last_good_copy_older_than_the_max_age_is_not_served(monkeypatch):
    async def live(self):
        raise NetworkTimeout("live read timed out")

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _closed_only_in_live_repo(live),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    analysis._live_closed_last_good = (
        analysis.monotonic() - analysis._LIVE_CLOSED_IDS_MAX_AGE_SECONDS - 5,
        {"o1"},
    )
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    report = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )

    assert (
        analysis._LIVE_CLOSED_IDS_MAX_AGE_SECONDS
        == constants.REPORT_SLIPPAGE_INTERVAL_SECONDS + 300
    )
    assert report["orphan_overlay"] == "partial"
    assert report["status"] == "partial"
    assert "overlay_source" not in report


@pytest.mark.asyncio
async def test_last_good_copy_is_not_served_when_the_historic_read_failed(monkeypatch):
    async def live(self):
        raise NetworkTimeout("live read timed out")

    Repo = _closed_only_in_live_repo(live)

    def broken(self):
        raise RuntimeError("mysql down")

    Repo.closed_entry_order_ids = broken
    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository", Repo
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    analysis._live_closed_last_good = (analysis.monotonic(), {"o1"})
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    report = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )

    assert report["orphan_overlay"] == "missing"
    assert "overlay_source" not in report


@pytest.mark.asyncio
async def test_background_read_records_its_own_duration_stage(monkeypatch):
    stages = []
    monkeypatch.setattr(
        analysis,
        "record_report_stage",
        lambda *args, **kwargs: stages.append(args[1]),
    )

    async def live(self):
        return {"o1"}

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _closed_only_in_live_repo(live),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    await analysis.compute_closed_rounds(_manager(FakeCollection(), mysql), None, 30)
    await asyncio.sleep(0)

    assert "live_closed_entry_order_ids_read" in stages


@pytest.mark.asyncio
async def test_failed_refresh_keeps_the_historic_ids_next_to_the_last_good_ones(
    monkeypatch,
):
    """#955: serving the last-good live ids must not drop the historic (MySQL) closed ids."""

    async def live(self):
        raise NetworkTimeout("live read timed out")

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _repo_with_live(live, closed={"h1"}),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    analysis._live_closed_last_good = (analysis.monotonic(), {"o1"})
    mysql = FakeMySQL(
        [
            _mysql_row("o1", "BUY", 0.01, 50000, 120),
            _mysql_row("h1", "BUY", 0.01, 50000, 121),
        ]
    )
    report = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )

    assert report["overlay_source"] == "last_good"
    lots = report["strategies"]["order_flow_imbalance"]["legs"]["BTCUSDT"]["LONG"]
    assert {lot["order_id"] for lot in lots["ledger_closed"]} == {"o1", "h1"}


@pytest.mark.asyncio
async def test_last_good_age_is_the_exact_elapsed_time(monkeypatch):
    """#955: overlay_age_seconds is now minus the copy's time, rounded to 0.1 s."""

    async def live(self):
        raise NetworkTimeout("live read timed out")

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _repo_with_live(live),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    monkeypatch.setattr(analysis, "monotonic", lambda: 1042.54)
    analysis._live_closed_last_good = (1000.0, {"o1"})
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    report = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30
    )

    assert report["overlay_age_seconds"] == 42.5


def _repo_reads(snapshot=None, closed=None, live=None):
    async def default_live(self):
        return set()

    class Repo:
        def __init__(self, mysql, mongodb):
            pass

        def round_exchange_history(self):
            return {"cut_over_ms": None, "snapshots": []}

        def round_overlay_snapshot(self):
            return snapshot() if snapshot else _fresh_snapshot()

        def closed_entry_order_ids(self):
            return closed() if closed else {"o1"}

        live_closed_entry_order_ids = live or default_live

    return Repo


def _raise_timeout():
    raise TimeoutError()


_OPEN_LIVE_GATES: list[asyncio.Event] = []


async def _slow_live(self):
    """A live read that cannot finish inside any budget: it waits for a gate the fixture below opens (#975)."""
    gate = asyncio.Event()
    _OPEN_LIVE_GATES.append(gate)
    await gate.wait()
    return set()


@pytest_asyncio.fixture
async def _release_live_gates():
    yield
    for gate in _OPEN_LIVE_GATES:
        gate.set()
    _OPEN_LIVE_GATES.clear()
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reads", "failed"),
    [
        ({"snapshot": _raise_timeout}, "round_overlay_snapshot"),
        ({"closed": _raise_timeout}, "closed_entry_order_ids"),
        ({"live": _slow_live}, "live_closed_entry_order_ids"),
    ],
)
async def test_overlay_input_timeout_names_the_read_and_every_read_time(
    monkeypatch, caplog, reads, failed, _release_live_gates
):
    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _repo_reads(**reads),
    )
    monkeypatch.setattr(analysis, "_LIVE_CLOSED_IDS_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    with caplog.at_level("WARNING"):
        report = await asyncio.wait_for(
            analysis.compute_closed_rounds(_manager(FakeCollection(), mysql), None, 30),
            10,
        )

    message = next(
        r.getMessage() for r in caplog.records if "failed read=" in r.getMessage()
    )
    assert f"failed read={failed}" in message
    assert "TimeoutError" in message
    assert "overlay inputs unavailable" in message
    for name in (
        "round_overlay_snapshot",
        "closed_entry_order_ids",
        "live_closed_entry_order_ids",
    ):
        assert f"{name}=" in message
    assert report["orphan_overlay"] in ("partial", "missing")


@pytest.mark.asyncio
async def test_overlay_timeout_message_carries_the_seconds_of_finished_reads(
    monkeypatch, caplog, _release_live_gates
):
    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _repo_reads(live=_slow_live),
    )
    monkeypatch.setattr(analysis, "_LIVE_CLOSED_IDS_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    with caplog.at_level("WARNING"):
        await asyncio.wait_for(
            analysis.compute_closed_rounds(_manager(FakeCollection(), mysql), None, 30),
            10,
        )

    message = next(
        r.getMessage() for r in caplog.records if "failed read=" in r.getMessage()
    )
    assert re.search(r"round_overlay_snapshot=\d+\.\d\ds", message)
    assert re.search(r"closed_entry_order_ids=\d+\.\d\ds", message)
    assert "live_closed_entry_order_ids=unfinished>" in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "overlay"), [("refresh", "enabled"), ("on_demand", "partial")]
)
async def test_only_the_refresh_waits_past_the_request_budget_for_the_live_read_1157(
    monkeypatch, source, overlay
):
    """#1157: no caller waits on the background refresh, so a read slower than the request budget keeps its overlay."""

    async def live(self):
        await asyncio.sleep(0.3)
        return {"o1"}

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _closed_only_in_live_repo(live),
    )
    monkeypatch.setattr(analysis, "_LIVE_CLOSED_IDS_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])
    report = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), mysql), None, 30, source=source
    )
    in_flight = analysis._live_closed_in_flight
    assert in_flight is not None
    await in_flight

    assert report["orphan_overlay"] == overlay
    assert (report.get("status") == "partial") is (source == "on_demand")
    assert "overlay_source" not in report


def test_refresh_budget_for_the_live_read_stays_at_least_10_seconds_1159():
    assert analysis._LIVE_CLOSED_IDS_REFRESH_TIMEOUT_SECONDS >= 10.0


def test_live_closed_ids_budget_covers_the_measured_reads():
    """#968: 2 h pod logs showed the live read unfinished at 1.09-2.67 s and the MySQL read up to 2.31 s; 1.0 s failed all."""
    assert analysis._LIVE_CLOSED_IDS_TIMEOUT_SECONDS >= 3.0


@pytest.mark.asyncio
async def test_finished_live_read_logs_its_duration(caplog):
    """#968: a read that outlived the request budget still reports its real duration, to size the budget from."""

    async def read():
        return {"o1"}

    task = asyncio.create_task(read())
    await task
    with caplog.at_level("INFO", logger=analysis.logger.name):
        analysis._remember_live_closed(task, started=analysis.monotonic() - 1.5)
    assert any(
        "live closed ids read finished in 1.5" in r.getMessage() for r in caplog.records
    )


@pytest.mark.asyncio
async def test_round_rows_only_come_with_a_strategy_and_match_closed_rounds():
    rows = [
        _mysql_row("o1", "BUY", 0.01, 50000, 120),
        _mysql_row("o2", "SELL", 0.01, 50100, 60),
    ]
    scoped = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), FakeMySQL(rows)), "order_flow_imbalance", 90
    )
    wide = await analysis.compute_closed_rounds(
        _manager(FakeCollection(), FakeMySQL(rows)), None, 90
    )

    stats = scoped["strategies"]["order_flow_imbalance"]
    [row] = scoped["round_rows"]
    assert len(scoped["round_rows"]) == stats["closed_rounds"] == 1
    assert (row["side"], row["quantity"], row["entry_price"], row["exit_price"]) == (
        "LONG",
        0.01,
        50000.0,
        50100.0,
    )
    assert row["symbol"] == "BTCUSDT" and "pnl" in row and "close_reason" in row
    assert "round_rows" not in wide and "round_rows_truncated" not in wide
    assert set(scoped) - {"round_rows"} == set(wide)


@pytest.mark.asyncio
async def test_fresh_live_closed_copy_is_served_without_a_new_read_999(monkeypatch):
    """#999: a copy inside the TTL is used as is: no read, no stale flag; past the TTL the read runs again."""
    reads = []

    async def live(self):
        reads.append(1)
        return {"o1"}

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _closed_only_in_live_repo(live),
    )
    monkeypatch.setattr(analysis, "_LIVE_CLOSED_IDS_CACHE_TTL_SECONDS", 30.0)
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])

    for _ in range(2):
        report = await analysis.compute_closed_rounds(
            _manager(FakeCollection(), mysql), None, 30
        )
        assert "overlay_source" not in report
    assert len(reads) == 1

    when, ids = analysis._live_closed_last_good
    analysis._live_closed_last_good = (when - 31.0, ids)
    await analysis.compute_closed_rounds(_manager(FakeCollection(), mysql), None, 30)
    assert len(reads) == 2


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_live_closed_read_999(monkeypatch):
    """#999: two requests at once (two callers on a lagging loop) start one read, not two."""
    reads = []

    async def live(self):
        reads.append(1)
        await asyncio.sleep(0.05)
        return {"o1"}

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _closed_only_in_live_repo(live),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])

    reports = await asyncio.gather(
        *(
            analysis.compute_closed_rounds(_manager(FakeCollection(), mysql), None, 30)
            for _ in range(2)
        )
    )
    assert len(reads) == 1
    assert all(r["orphan_overlay"] == "enabled" for r in reports)


def _slow_snapshot():
    time.sleep(0.2)
    return _fresh_snapshot()


@pytest.mark.asyncio
async def test_cancelled_owner_does_not_cancel_the_shared_live_read_999(monkeypatch):
    """#999: the request that started the shared live read is cancelled while its historic reads run; a request
    waiting on that read still gets the data, not CancelledError."""

    async def live(self):
        await asyncio.sleep(0.1)
        return {"o1"}

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _repo_reads(snapshot=_slow_snapshot, live=live),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])

    def request():
        return asyncio.create_task(
            analysis.compute_closed_rounds(_manager(FakeCollection(), mysql), None, 30)
        )

    owner = request()
    await asyncio.sleep(0.02)
    waiter = request()
    await asyncio.sleep(0.02)
    owner.cancel()
    report = await waiter

    assert owner.cancelled()
    assert report["orphan_overlay"] == "enabled"
    assert "overlay_source" not in report


@pytest.mark.asyncio
async def test_waiter_on_a_cancelled_shared_read_serves_the_last_good_copy_999(
    monkeypatch,
):
    """#999: a shared read that ends cancelled is a failed read for a waiter: last-good copy, stale flag."""

    async def live(self):
        await asyncio.sleep(10)

    monkeypatch.setattr(
        "data_manager.db.repositories.ledger_repository.LedgerRepository",
        _repo_reads(snapshot=_slow_snapshot, live=live),
    )
    monkeypatch.setenv("ROUND_ORPHAN_MARKING", "report")
    analysis._live_closed_last_good = (analysis.monotonic(), {"o1"})
    mysql = FakeMySQL([_mysql_row("o1", "BUY", 0.01, 50000, 120)])

    waiter = asyncio.create_task(
        analysis.compute_closed_rounds(_manager(FakeCollection(), mysql), None, 30)
    )
    await asyncio.sleep(0.05)
    analysis._live_closed_in_flight.cancel()
    report = await waiter

    assert report["overlay_source"] == "last_good"
