import json
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from data_manager.db.write_result import WriteResult
from data_manager.maintenance import copy_historic_trading_history as copier
from data_manager.maintenance.copy_historic_trading_history import (
    _collection_names,
    _parse_args,
    _timestamp,
    copy_collection,
)


class Cursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, *_args):
        return self

    async def to_list(self, *, length):
        documents, self.documents = self.documents[:length], self.documents[length:]
        return documents


class Collection:
    def __init__(self, documents):
        self.documents = documents
        self.query = None
        self.stamped = []

    def find(self, query):
        self.query = query
        return Cursor(self.documents.copy())

    async def create_index(self, keys, **kwargs):
        self.index = keys

    async def update_many(self, query, update):
        assert "mysql_copied_at" in update["$set"]
        self.stamped.extend(query["_id"]["$in"])


class Mysql:
    def __init__(self, failed=0, foreign=()):
        self.batches = []
        self.natural_keys = []
        self.failed = failed
        self.foreign = set(foreign)  # trade ids MySQL stores under another symbol

    def existing_trade_keys(self, trade_ids):
        return {(self.symbol, i) for i in trade_ids if i not in self.foreign} | {
            ("OTHERUSDT", i) for i in trade_ids if i in self.foreign
        }

    def write_batch(
        self, models, collection, batch_size, *, insert_only=False, natural_key=None
    ):
        self.symbol = models[0].symbol
        self.batches.append((models, collection, batch_size, insert_only))
        self.natural_keys.append(natural_key)
        return WriteResult(inserted=len(models) - self.failed, failed=self.failed)


def event(timestamp="2026-08-08T12:00:00Z"):
    return {
        "_id": "e1",
        "decision_id": "decision-1",
        "strategy_id": "strategy-1",
        "order_id": "order-1",
        "event_type": "filled",
        "timestamp": timestamp,
    }


def trade(timestamp="2026-08-09T12:00:00Z"):
    return {
        "_id": "t1",
        "symbol": "BTCUSDT",
        "trade_id": 1,
        "timestamp": timestamp,
        "price": "100",
        "quantity": "2",
        "quote_quantity": "200",
        "is_buyer_maker": True,
        "order_id": "order-1",
        "commission": "0.01",
        "commission_asset": "USDT",
        "trade_time": timestamp,
        "extracted_at": timestamp,
        "extractor_version": "1.0.0",
        "source": "binance",
    }


def test_collection_names_include_plain_and_symbol_trades():
    assert _collection_names(["trades", "trades_BTCUSDT", "other"], None) == [
        "trades",
        "trades_BTCUSDT",
    ]
    assert _collection_names(["trades_BTCUSDT"], "trades_BTCUSDT") == ["trades_BTCUSDT"]


def test_collection_names_reject_unknown_collection():
    with pytest.raises(ValueError, match="not found") as error:
        _collection_names(["execution_events"], "trades")
    assert "trades" in str(error.value)


def test_timestamp_accepts_datetime_epoch_and_naive_iso_values():
    aware = datetime(2026, 8, 8, tzinfo=UTC)
    assert _timestamp(aware) is aware
    assert _timestamp(0) == datetime(1970, 1, 1, tzinfo=UTC)
    assert _timestamp("2026-08-08T00:00:00") == aware


@pytest.mark.parametrize(
    "value",
    [
        1786147200,
        1786147200000,
        "1786147200000",
    ],
)
def test_timestamp_accepts_epoch_seconds_and_milliseconds(value):
    assert _timestamp(value) == datetime(2026, 8, 8, tzinfo=UTC)


@pytest.mark.parametrize(
    "value, expected",
    [
        (1786147200.5, datetime(2026, 8, 8, 0, 0, 0, 500000, tzinfo=UTC)),
        (Decimal("1786147200000"), datetime(2026, 8, 8, tzinfo=UTC)),
    ],
)
def test_timestamp_accepts_float_seconds_and_decimal_milliseconds(value, expected):
    assert _timestamp(value) == expected


def test_timestamp_normalizes_iso_and_bson_datetimes_to_utc():
    assert _timestamp("2026-08-09T01:30:00+02:00") == datetime(
        2026, 8, 8, 23, 30, tzinfo=UTC
    )
    bson_datetime = datetime(2026, 8, 8, 12, 0)
    assert _timestamp(bson_datetime) == bson_datetime.replace(tzinfo=UTC)


@pytest.mark.parametrize(
    "value, expected",
    [
        (
            "2026-08-09T17:23:11.349000+00:00Z",
            datetime(2026, 8, 9, 17, 23, 11, 349000, tzinfo=UTC),
        ),
        (
            "2026-08-09T17:23:11+00:00Z",
            datetime(2026, 8, 9, 17, 23, 11, tzinfo=UTC),
        ),
    ],
)
def test_timestamp_accepts_numeric_offset_before_trailing_z(value, expected):
    assert _timestamp(value) == expected


def test_timestamp_rejects_garbage_string():
    with pytest.raises(ValueError, match="invalid timestamp") as error:
        _timestamp("not-a-date")
    assert "invalid timestamp" in str(error.value)


def test_model_accepts_production_shaped_trade_fill():
    document = trade("2026-08-09T17:23:11.349000+00:00Z")
    document.update(
        order_id=None,
        commission=None,
        commission_asset=None,
    )

    model = copier._model("trades", document)

    assert model.timestamp == datetime(2026, 8, 9, 17, 23, 11, 349000, tzinfo=UTC)
    assert model.trade_id == 1
    assert model.order_id is None
    assert model.commission is None
    assert model.commission_asset is None
    assert str(model.price) == "100"
    assert str(model.quantity) == "2"
    assert str(model.quote_quantity) == "200"


def test_model_preserves_large_binance_trade_id():
    document = trade()
    document["trade_id"] = 8_552_889_559

    model = copier._model("trades", document)

    assert model.trade_id == 8_552_889_559


@pytest.mark.parametrize("value", [float("nan"), 10**30])
def test_timestamp_rejects_invalid_numeric_values(value):
    with pytest.raises(ValueError, match="timestamp") as error:
        _timestamp(value)
    assert "timestamp" in str(error.value)


def test_timestamp_rejects_timezone_conversion_failures():
    class BrokenTimezone(tzinfo):
        def utcoffset(self, _value):
            raise OverflowError("timezone overflow")

    with pytest.raises(ValueError, match="timestamp") as error:
        _timestamp(datetime(2026, 8, 8, tzinfo=BrokenTimezone()))
    assert "timestamp" in str(error.value)


def test_checkpoint_reads_json_object_and_rejects_other_values(tmp_path: Path):
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps({"trades": "2026-08-09T00:00:00Z"}))
    assert copier._checkpoint(checkpoint)["trades"].endswith("Z")
    checkpoint.write_text("[]")
    with pytest.raises(ValueError, match="object") as error:
        copier._checkpoint(checkpoint)
    assert "object" in str(error.value)


@pytest.mark.asyncio
async def test_copy_is_dry_run_by_default_and_reports_days():
    collection = Collection([event(), event("2026-08-09T12:00:00Z")])
    mysql = Mysql()

    result = await copy_collection(
        collection,
        mysql,
        "execution_events",
        batch_size=1,
        apply=False,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )

    assert result["rows"] == 2
    assert result["days"] == {"2026-08-08": 1, "2026-08-09": 1}
    assert mysql.batches == []


@pytest.mark.asyncio
async def test_execution_event_normalizes_epoch_milliseconds_and_reports_utc_day():
    mysql = Mysql()
    result = await copy_collection(
        Collection([event(1786147200000)]),
        mysql,
        "execution_events",
        batch_size=10,
        apply=True,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )

    assert result["days"] == {"2026-08-08": 1}
    assert mysql.batches[0][0][0].timestamp == datetime(2026, 8, 8, tzinfo=UTC)


@pytest.mark.asyncio
async def test_copy_reports_invalid_documents():
    result = await copy_collection(
        Collection([{"timestamp": "not-a-date"}]),
        Mysql(),
        "execution_events",
        batch_size=10,
        apply=False,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )
    assert result["invalid"] == 1


@pytest.mark.asyncio
async def test_apply_writes_batches_and_checkpoint(tmp_path: Path):
    collection = Collection([trade()])
    mysql = Mysql()
    checkpoint_path = tmp_path / "checkpoint.json"
    checkpoint = {}

    result = await copy_collection(
        collection,
        mysql,
        "trades_BTCUSDT",
        batch_size=10,
        apply=True,
        checkpoint=checkpoint,
        checkpoint_path=checkpoint_path,
        since=None,
        until=None,
    )

    assert result["rows"] == 1
    assert mysql.batches[0][1:] == ("trades", 10, True)
    assert json.loads(checkpoint_path.read_text())["trades_BTCUSDT"]


@pytest.mark.asyncio
async def test_account_fill_is_written_insert_only_and_reports_day():
    mysql = Mysql()
    result = await copy_collection(
        Collection([trade()]),
        mysql,
        "trades",
        batch_size=10,
        apply=True,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )

    assert result == {
        "collection": "trades",
        "rows": 1,
        "invalid": 0,
        "inserted": 1,
        "duplicates": 0,
        "failed": 0,
        "trade_id_conflicts": 0,
        "days": {"2026-08-09": 1},
    }
    model = mysql.batches[0][0][0]
    assert model.order_id == "order-1"
    assert mysql.batches[0][1:] == ("trades", 10, True)
    assert mysql.natural_keys == [("symbol", "trade_id")]


@pytest.mark.asyncio
async def test_account_fill_normalizes_numeric_id_and_millisecond_timestamps():
    document = trade("1786235400000")
    document["order_id"] = 123456789
    document["trade_time"] = 1786235400000
    document["extracted_at"] = datetime(2026, 8, 9, 12, tzinfo=UTC)
    mysql = Mysql()

    result = await copy_collection(
        Collection([document]),
        mysql,
        "trades",
        batch_size=10,
        apply=True,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )

    assert result["rows"] == 1
    assert result["invalid"] == 0
    model = mysql.batches[0][0][0]
    assert model.order_id == "123456789"
    assert model.timestamp == datetime(2026, 8, 9, 0, 30, tzinfo=UTC)
    assert result["days"] == {"2026-08-09": 1}


@pytest.mark.asyncio
async def test_account_fill_accepts_present_null_exchange_fields():
    document = trade()
    document["timestamp"] = datetime(2026, 8, 9, 12, tzinfo=UTC)
    document["order_id"] = None
    document["commission"] = None
    document["commission_asset"] = None
    mysql = Mysql()

    result = await copy_collection(
        Collection([document]),
        mysql,
        "trades",
        batch_size=10,
        apply=True,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )

    assert result["rows"] == 1
    assert result["invalid"] == 0
    model = mysql.batches[0][0][0]
    assert model.order_id is None
    assert model.commission is None
    assert model.commission_asset is None


@pytest.mark.asyncio
async def test_account_fill_reports_utc_day_for_offset_timestamp():
    document = trade("2026-08-09T00:30:00+02:00")
    document["trade_time"] = datetime(
        2026, 8, 9, 0, 30, tzinfo=timezone(timedelta(hours=2))
    )
    mysql = Mysql()

    result = await copy_collection(
        Collection([document]),
        mysql,
        "trades",
        batch_size=10,
        apply=False,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )

    assert result["days"] == {"2026-08-08": 1}


@pytest.mark.asyncio
async def test_account_fill_missing_required_column_is_invalid():
    document = trade()
    del document["commission_asset"]

    mysql = Mysql()
    result = await copy_collection(
        Collection([document]),
        mysql,
        "trades",
        batch_size=10,
        apply=True,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )

    assert result["invalid"] == 1
    assert result["rows"] == 0
    assert mysql.batches == []


@pytest.mark.asyncio
async def test_account_fill_non_finite_order_id_is_invalid():
    document = trade()
    document["order_id"] = float("nan")
    mysql = Mysql()

    result = await copy_collection(
        Collection([document]),
        mysql,
        "trades",
        batch_size=10,
        apply=True,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )

    assert result["invalid"] == 1
    assert result["rows"] == 0
    assert mysql.batches == []


@pytest.mark.asyncio
async def test_checkpoint_and_date_bounds_are_added_to_query():
    collection = Collection([event()])
    await copy_collection(
        collection,
        Mysql(),
        "execution_events",
        batch_size=10,
        apply=False,
        checkpoint={"execution_events": "2026-08-07T00:00:00+00:00"},
        checkpoint_path=None,
        since=datetime(2026, 8, 8, tzinfo=UTC),
        until=datetime(2026, 8, 9, tzinfo=UTC),
    )

    assert collection.query["timestamp"]["$gt"] == datetime(2026, 8, 8, tzinfo=UTC)
    assert collection.query["timestamp"]["$lt"] == datetime(2026, 8, 9, tzinfo=UTC)


def test_parse_args_rejects_non_positive_batch_size():
    with pytest.raises(SystemExit) as error:
        _parse_args(["--batch-size", "0"])
    assert error.value.code == 2


@pytest.mark.asyncio
async def test_run_connects_copies_and_disconnects(monkeypatch, tmp_path: Path):
    class Mongo:
        def __init__(self, *_args, **_kwargs):
            self.db = {"execution_events": Collection([event()])}
            self.connected = False
            self.disconnected = False

        def connect(self):
            self.connected = True

        def disconnect(self):
            self.disconnected = True

        async def list_collections(self):
            return ["execution_events"]

    class DatabaseMysql(Mysql):
        def __init__(self, *_args, **_kwargs):
            super().__init__()
            self.connected = False
            self.disconnected = False

        def connect(self):
            self.connected = True

        def disconnect(self):
            self.disconnected = True

    monkeypatch.setattr(copier, "MongoDBAdapter", Mongo)
    monkeypatch.setattr(copier, "MySQLAdapter", DatabaseMysql)
    args = _parse_args(["--apply", "--checkpoint", str(tmp_path / "state.json")])
    result = await copier.run(args)
    assert result[0]["rows"] == 1


def test_main_prints_results(monkeypatch, capsys):
    async def fake_run(_args):
        return [{"collection": "trades", "rows": 0}]

    monkeypatch.setattr(copier, "run", fake_run)
    assert copier.main([]) == 0
    assert '"collection": "trades"' in capsys.readouterr().out


def test_main_returns_nonzero_when_apply_accounting_has_a_gap(monkeypatch, capsys):
    async def fake_run(_args):
        return [
            {
                "collection": "trades",
                "rows": 2,
                "inserted": 1,
                "duplicates": 0,
                "failed": 0,
            }
        ]

    monkeypatch.setattr(copier, "run", fake_run)

    assert copier.main(["--apply"]) == 1
    assert '"rows": 2' in capsys.readouterr().out


def test_models_are_mapped_to_the_durable_table_names():
    assert SimpleNamespace(**trade()).symbol == "BTCUSDT"


def test_every_copied_collection_has_a_natural_key_that_is_a_real_column():
    assert set(copier.NATURAL_KEYS) == set(copier.COLLECTIONS)
    assert copier.NATURAL_KEYS == {
        "execution_events": "event_key",
        "trades": ("symbol", "trade_id"),
    }


def _at(second, doc_id, trade_id):
    stamp = datetime(2026, 8, 9, 12, 0, second, tzinfo=UTC)
    return {**trade(stamp), "_id": doc_id, "trade_id": trade_id}


async def _copy(collection, mysql, checkpoint, checkpoint_path, batch_size=10):
    return await copy_collection(
        collection,
        mysql,
        "trades_BTCUSDT",
        batch_size=batch_size,
        apply=True,
        checkpoint=checkpoint,
        checkpoint_path=checkpoint_path,
        since=None,
        until=None,
    )


@pytest.mark.asyncio
async def test_confirmed_batch_is_stamped_and_dry_run_is_not(tmp_path: Path):
    collection = Collection([trade()])
    await copy_collection(
        collection,
        Mysql(),
        "trades_BTCUSDT",
        batch_size=10,
        apply=False,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )
    assert collection.stamped == []

    await _copy(collection, Mysql(), {}, tmp_path / "c.json")
    assert collection.stamped == ["t1"]


@pytest.mark.asyncio
async def test_failed_batch_stays_unstamped_and_checkpoint_does_not_move(
    tmp_path: Path,
):
    collection = Collection([trade()])
    path = tmp_path / "c.json"

    result = await _copy(collection, Mysql(failed=1), {}, path)

    assert result["failed"] == 1
    assert collection.stamped == []
    assert not path.exists()


@pytest.mark.asyncio
async def test_stamped_document_matches_the_ttl_partial_filter():
    from data_manager.persistence_registry import ttl_policy_for_collection

    policy = ttl_policy_for_collection("trades_BTCUSDT")
    assert policy is not None
    pfe = policy.partial_filter_expression
    assert pfe == {"mysql_copied_at": {"$exists": True}}
    doc = {"_id": "t1"}
    assert (
        "mysql_copied_at" not in doc
    )  # unstamped: outside the TTL index, never expires

    class Stamping(Collection):
        async def update_many(self, query, update):
            doc.update(update["$set"])

    await _copy(Stamping([trade()]), Mysql(), {}, None)
    assert "mysql_copied_at" in doc  # stamped: inside the TTL index


@pytest.mark.asyncio
async def test_restart_at_batch_boundary_skips_no_row_with_a_shared_timestamp(
    tmp_path: Path,
):
    # Three rows share one timestamp; batch size 2 ends the first run's batch inside the tie.
    rows = [_at(1, "a", 1), _at(1, "b", 2), _at(1, "c", 3), _at(2, "d", 4)]
    path = tmp_path / "c.json"

    class OneBatch(Collection):
        def find(self, query):
            self.query = query
            return Cursor([r for r in self.documents if _after(r, query)][:2])

    def _after(row, query):
        bound = query.get("timestamp", {})
        at = row["timestamp"]
        if isinstance(at, str):
            at = _timestamp(at)
        if "$gte" in bound and at < bound["$gte"]:
            return False
        if "$or" not in query:
            return True
        return any(
            (
                "_id" in branch
                and at == branch["timestamp"]
                and row["_id"] > branch["_id"]["$gt"]
            )
            or ("_id" not in branch and at > branch["timestamp"]["$gt"])
            for branch in query["$or"]
        )

    seen = []
    mysql = Mysql()
    for _ in range(3):
        collection = OneBatch(rows)
        checkpoint = _read(path)
        await _copy(collection, mysql, checkpoint, path, batch_size=2)
        seen.extend(collection.stamped)

    assert seen == ["a", "b", "c", "d"]


def _read(path: Path):
    return copier._checkpoint(path)


def test_legacy_string_checkpoint_resumes_with_gte():
    query = copier._resume_query("2026-08-09T12:00:01+00:00", None, None)

    assert query == {"timestamp": {"$gte": datetime(2026, 8, 9, 12, 0, 1, tzinfo=UTC)}}


def test_compound_checkpoint_resumes_after_timestamp_and_id():
    at = datetime(2026, 8, 9, 12, 0, 1, tzinfo=UTC)
    until = datetime(2026, 8, 10, tzinfo=UTC)

    query = copier._resume_query(copier._position(at, "b"), None, until)

    assert query["$or"] == [
        {"timestamp": {"$gt": at}},
        {"timestamp": at, "_id": {"$gt": "b"}},
    ]
    assert query["timestamp"] == {"$gte": at, "$lt": until}


def test_compound_checkpoint_round_trips_an_objectid():
    from bson import ObjectId

    at = datetime(2026, 8, 9, tzinfo=UTC)
    oid = ObjectId()

    query = copier._resume_query(copier._position(at, oid), None, None)

    assert query["$or"][1]["_id"] == {"$gt": oid}


@pytest.mark.asyncio
async def test_same_trade_id_on_another_symbol_stays_unstamped(tmp_path: Path):
    # Before migration 021 MySQL is unique on trade_id alone: it holds trade 2 for OTHERUSDT, so this row was never inserted.
    rows = [_at(1, "a", 1), _at(2, "b", 2)]
    collection = Collection(rows)

    result = await _copy(collection, Mysql(foreign={2}), {}, tmp_path / "c.json")

    assert collection.stamped == ["a"]
    assert result["trade_id_conflicts"] == 1


class KeyedMysql:
    """Insert-only on event_key as MySQLAdapter does, with its order_id:event_type fallback (#1034)."""

    def __init__(self):
        self.rows: dict[str, object] = {}

    def write_batch(
        self, models, collection, batch_size, *, insert_only=False, natural_key=None
    ):
        inserted = duplicates = 0
        for model in models:
            record = model.model_dump()
            key = record.get("event_key") or (
                f"{record['order_id']}:{record['event_type']}"
            )
            if key in self.rows:
                duplicates += 1
            else:
                self.rows[key] = model
                inserted += 1
        return WriteResult(inserted=inserted, duplicates=duplicates)


@pytest.mark.asyncio
async def test_per_trade_fills_of_one_order_all_reach_mysql_before_the_stamp():
    """#1034: the MySQL event_key is the Mongo _id, so trade-keyed fills of one order are separate rows."""
    ids = [
        "BTCUSDT:order-1:1:filled",
        "BTCUSDT:order-1:2:filled",
        "ETHUSDT:order-1:1:filled",
    ]
    collection = Collection(
        [{**event(), "_id": doc_id, "symbol": doc_id.split(":")[0]} for doc_id in ids]
    )
    mysql = KeyedMysql()

    result = await copy_collection(
        collection,
        mysql,
        "execution_events",
        batch_size=10,
        apply=True,
        checkpoint={},
        checkpoint_path=None,
        since=None,
        until=None,
    )

    assert sorted(mysql.rows) == sorted(ids)
    assert result["inserted"] == 3 and result["duplicates"] == 0
    assert sorted(collection.stamped) == sorted(ids)
