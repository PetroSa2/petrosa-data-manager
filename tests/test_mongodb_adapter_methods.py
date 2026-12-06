"""
Coverage for MongoDBAdapter methods beyond _prepare_for_bson (which already has
tests). Motor client is mocked at the collection level.
"""

from datetime import UTC, datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError

from data_manager.db.base_adapter import DatabaseError
from data_manager.db.mongodb_adapter import MongoDBAdapter


@pytest.fixture
def adapter():
    """Build a connected adapter with mocked motor client."""
    a = MongoDBAdapter("mongodb://localhost:27017/test_db")
    a.client = MagicMock()
    a.db = MagicMock()
    a._connected = True
    return a


class TestExtractDbName:
    def test_explicit_database_name_overrides_connection_string(self):
        a = MongoDBAdapter(
            "mongodb://localhost:27017/wrong_database",
            database_name="petrosa_data_manager",
        )
        assert a.db_name == "petrosa_data_manager"

    def test_extracts_db_name_from_uri(self):
        a = MongoDBAdapter("mongodb://localhost:27017/mydb")
        assert a.db_name == "mydb"

    def test_strips_query_params(self):
        a = MongoDBAdapter("mongodb://host:27017/mydb?authSource=admin")
        assert a.db_name == "mydb"

    def test_returns_default_when_no_db(self):
        a = MongoDBAdapter("mongodb://localhost:27017")
        assert a.db_name == "petrosa_data_manager"

    def test_returns_default_when_empty_segment(self):
        a = MongoDBAdapter("mongodb://localhost:27017/")
        assert a.db_name == "petrosa_data_manager"


class TestPerformanceSnapshotIndexes:
    @pytest.mark.asyncio
    async def test_ensure_indexes_creates_unique_strategy_index(self, adapter):
        coll = MagicMock()
        coll.index_information = AsyncMock(return_value={})
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("performance_snapshots")

        indexes = coll.create_indexes.call_args.args[0]
        strategy_indexes = [
            index for index in indexes if index.document["key"] == {"strategy_id": 1}
        ]
        assert len(strategy_indexes) == 1
        assert strategy_indexes[0].document["unique"] is True


class TestConnectDisconnect:
    def test_connect_initializes_client(self):
        with patch(
            "data_manager.db.mongodb_adapter.motor_asyncio.AsyncIOMotorClient"
        ) as Cli:
            mock_client = MagicMock()
            Cli.return_value = mock_client
            a = MongoDBAdapter("mongodb://localhost:27017/test_db")
            a.connect()
            assert a._connected is True
            assert a.client is mock_client

            primary_call = Cli.call_args_list[0]
            assert primary_call.kwargs["serverSelectionTimeoutMS"] == 5000
            assert primary_call.kwargs["connectTimeoutMS"] == 5000
            assert primary_call.kwargs["socketTimeoutMS"] == 5000
            assert primary_call.kwargs["maxPoolSize"] == 8

            analytics_call = Cli.call_args_list[1]
            assert analytics_call.kwargs["maxPoolSize"] == 8
            assert analytics_call.kwargs["serverSelectionTimeoutMS"] == 5000
            assert analytics_call.kwargs["connectTimeoutMS"] == 5000
            assert analytics_call.kwargs["socketTimeoutMS"] == 5000

            lease_call = Cli.call_args_list[2]
            assert lease_call.kwargs["maxPoolSize"] == 2
            assert lease_call.kwargs["serverSelectionTimeoutMS"] == 5000
            assert lease_call.kwargs["connectTimeoutMS"] == 5000
            assert lease_call.kwargs["socketTimeoutMS"] == 5000

            readiness_call = Cli.call_args_list[3]
            assert readiness_call.kwargs["maxPoolSize"] == 1
            assert readiness_call.kwargs["serverSelectionTimeoutMS"] == 5000
            assert readiness_call.kwargs["connectTimeoutMS"] == 5000
            assert readiness_call.kwargs["socketTimeoutMS"] == 5000

    def test_connect_wraps_exception(self):
        with patch(
            "data_manager.db.mongodb_adapter.motor_asyncio.AsyncIOMotorClient",
            side_effect=RuntimeError("can't connect"),
        ):
            a = MongoDBAdapter("mongodb://localhost:27017/test_db")
            with pytest.raises(
                DatabaseError, match="Failed to connect to MongoDB"
            ) as exc_info:
                a.connect()
            assert "Failed to connect" in str(exc_info.value)

    def test_connect_uses_retention_timeout_override(self):
        with patch(
            "data_manager.db.mongodb_adapter.motor_asyncio.AsyncIOMotorClient"
        ) as Cli:
            a = MongoDBAdapter(
                "mongodb://localhost:27017/test_db",
                server_selection_timeout_ms=30_000,
            )
            a.connect()
            assert all(
                call.kwargs["serverSelectionTimeoutMS"] == 30_000
                for call in Cli.call_args_list
            )

    def test_disconnect_clears_state(self):
        a = MongoDBAdapter("mongodb://localhost:27017/test_db")
        a.client = MagicMock()
        a.readiness_client = MagicMock()
        readiness_client = a.readiness_client
        a._connected = True
        a.disconnect()
        assert a._connected is False
        a.client.close.assert_called_once()
        readiness_client.close.assert_called_once()

    def test_disconnect_when_never_connected(self):
        a = MongoDBAdapter("mongodb://localhost:27017/test_db")
        # client is None — disconnect must not raise
        a.disconnect()
        assert a._connected is False


class TestWrite:
    @pytest.mark.asyncio
    async def test_raises_when_not_connected(self, adapter):
        adapter._connected = False
        with pytest.raises(DatabaseError, match="Not connected"):
            await adapter.write([], "any")

    @pytest.mark.asyncio
    async def test_empty_models_returns_zero(self, adapter):
        assert await adapter.write([], "any") == 0

    @pytest.mark.asyncio
    async def test_write_inserts_with_synthetic_id(self, adapter):
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "timestamp": datetime(2026, 1, 1, tzinfo=UTC),
            "value": Decimal("1.5"),
        }
        coll = MagicMock()
        coll.insert_many = AsyncMock(
            return_value=MagicMock(inserted_ids=["BTCUSDT_1767225600000"])
        )
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        n = await adapter.write([model], "candles_BTCUSDT")
        assert n == 1
        # Verify document had a synthetic _id and Decimal was converted.
        doc = coll.insert_many.call_args[0][0][0]
        assert doc["_id"] == "BTCUSDT_1767225600000"
        assert doc["value"] == 1.5  # Decimal → float

    @pytest.mark.asyncio
    async def test_write_stamps_strategy_position_updates(self, adapter):
        model = MagicMock()
        model.model_dump.return_value = {"strategy_position_id": "position-1"}
        coll = MagicMock()
        coll.insert_many = AsyncMock(return_value=MagicMock(inserted_ids=["id"]))
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.write([model], "strategy_positions")

        assert isinstance(
            coll.insert_many.call_args.args[0][0]["_updated_at"], datetime
        )

    @pytest.mark.asyncio
    async def test_analytics_write_copies_computed_at_to_timestamp(self, adapter):
        computed_at = datetime(2026, 1, 1, tzinfo=UTC)
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "metadata": {"computed_at": computed_at},
        }
        coll = MagicMock()
        coll.insert_many = AsyncMock(return_value=MagicMock(inserted_ids=["id"]))
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.write([model], "analytics_BTCUSDT_regime")

        doc = coll.insert_many.call_args.args[0][0]
        assert doc["timestamp"] == computed_at

    @pytest.mark.asyncio
    async def test_signals_with_same_millisecond_use_signal_ids(self, adapter):
        models = []
        for signal_id in ("signal-1", "signal-2"):
            model = MagicMock()
            model.model_dump.return_value = {
                "signal_id": signal_id,
                "symbol": "BTCUSDT",
                "timestamp": datetime(2026, 1, 1, tzinfo=UTC),
            }
            models.append(model)
        coll = MagicMock()
        coll.insert_many = AsyncMock(
            return_value=MagicMock(inserted_ids=["signal-1", "signal-2"])
        )
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        result = await adapter.write(models, "signals")

        assert result.inserted == 2
        assert result.duplicates == 0
        assert [doc["_id"] for doc in coll.insert_many.call_args.args[0]] == [
            "signal-1",
            "signal-2",
        ]

    @pytest.mark.asyncio
    async def test_bulk_write_error_reports_duplicate_and_other_counts(self, adapter):
        model = MagicMock()
        model.model_dump.return_value = {"signal_id": "signal-1"}
        error = BulkWriteError(
            {
                "nInserted": 3,
                "writeErrors": [
                    {"code": 11000, "errmsg": "duplicate"},
                    {"code": 11000, "errmsg": "duplicate"},
                    {"code": 121, "errmsg": "document validation failed"},
                ],
            }
        )
        coll = MagicMock()
        coll.insert_many = AsyncMock(side_effect=error)
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        result = await adapter.write([model] * 6, "signals")

        assert result.inserted == 3
        assert result.duplicates == 2
        assert result.failed == 1

    @pytest.mark.asyncio
    async def test_duplicate_key_error_returns_partial(self, adapter):
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "timestamp": datetime(2026, 1, 1, tzinfo=UTC),
        }
        # DuplicateKeyError.details is read-only via property; pass via constructor.
        err = DuplicateKeyError("dup", details={"nInserted": 3})
        coll = MagicMock()
        coll.insert_many = AsyncMock(side_effect=err)
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        result = await adapter.write([model, model, model, model, model], "x")
        assert result == 3

    @pytest.mark.asyncio
    async def test_duplicate_key_error_no_details_returns_zero(self, adapter):
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "timestamp": datetime(2026, 1, 1, tzinfo=UTC),
        }
        err = DuplicateKeyError("dup")
        coll = MagicMock()
        coll.insert_many = AsyncMock(side_effect=err)
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        result = await adapter.write([model], "x")
        assert result == 0

    @pytest.mark.asyncio
    async def test_pymongo_error_with_duplicate_msg_returns_zero(self, adapter):
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "timestamp": datetime(2026, 1, 1, tzinfo=UTC),
        }
        coll = MagicMock()
        coll.insert_many = AsyncMock(side_effect=PyMongoError("duplicate key error"))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        assert await adapter.write([model], "x") == 0

    @pytest.mark.asyncio
    async def test_klines_index_is_unique_and_ascending(self, adapter):
        coll = MagicMock()
        coll.create_index = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("klines_1h")

        coll.create_index.assert_any_await(
            [("symbol", 1), ("timestamp", 1)],
            unique=True,
            name="symbol_timestamp_unique",
        )
        assert coll.create_index.await_count == 2

    @pytest.mark.asyncio
    async def test_pymongo_error_raises_database_error(self, adapter):
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "timestamp": datetime(2026, 1, 1, tzinfo=UTC),
        }
        coll = MagicMock()
        coll.insert_many = AsyncMock(side_effect=PyMongoError("connection refused"))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        with pytest.raises(DatabaseError, match="Failed to write"):
            await adapter.write([model], "x")

    @pytest.mark.asyncio
    async def test_string_timestamp_is_parsed(self, adapter):
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "timestamp": "2026-01-01T00:00:00+00:00",
        }
        coll = MagicMock()
        coll.insert_many = AsyncMock(return_value=MagicMock(inserted_ids=["x"]))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        await adapter.write([model], "x")
        doc = coll.insert_many.call_args[0][0][0]
        # Timestamp should have been parsed to datetime
        assert isinstance(doc["timestamp"], datetime)

    @pytest.mark.asyncio
    async def test_double_tz_suffix_timestamp_is_normalized(self, adapter):
        """Regression for #263: '+00:00Z' double suffix must not raise."""
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "timestamp": "2026-08-24T00:00:00+00:00Z",
        }
        coll = MagicMock()
        coll.insert_many = AsyncMock(return_value=MagicMock(inserted_ids=["x"]))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        n = await adapter.write([model], "klines_15m")
        assert n == 1
        doc = coll.insert_many.call_args[0][0][0]
        assert isinstance(doc["timestamp"], datetime)
        assert doc["timestamp"] == datetime(2026, 8, 24, 0, 0, 0, tzinfo=UTC)

    @pytest.mark.asyncio
    async def test_bare_z_suffix_timestamp_is_normalized(self, adapter):
        """Regression for #263: bare 'Z' with no numeric offset must not raise."""
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "timestamp": "2026-08-24T00:00:00Z",
        }
        coll = MagicMock()
        coll.insert_many = AsyncMock(return_value=MagicMock(inserted_ids=["x"]))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        n = await adapter.write([model], "klines_15m")
        assert n == 1
        doc = coll.insert_many.call_args[0][0][0]
        assert isinstance(doc["timestamp"], datetime)
        assert doc["timestamp"] == datetime(2026, 8, 24, 0, 0, 0, tzinfo=UTC)

    @pytest.mark.asyncio
    async def test_offset_only_timestamp_is_parsed_directly(self, adapter):
        """A well-formed numeric-offset timestamp is stored as UTC."""
        model = MagicMock()
        model.model_dump.return_value = {
            "symbol": "BTCUSDT",
            "timestamp": "2026-08-24T00:00:00+05:00",
        }
        coll = MagicMock()
        coll.insert_many = AsyncMock(return_value=MagicMock(inserted_ids=["x"]))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        n = await adapter.write([model], "klines_15m")
        assert n == 1
        doc = coll.insert_many.call_args[0][0][0]
        assert isinstance(doc["timestamp"], datetime)
        assert doc["timestamp"].utcoffset().total_seconds() == 0
        assert doc["timestamp"].hour == 19


class TestWriteBatch:
    def test_raises_not_implemented(self):
        a = MongoDBAdapter("mongodb://localhost:27017/test")
        with pytest.raises(NotImplementedError) as exc_info:
            a.write_batch([], "any")
        assert "Use write()" in str(exc_info.value)


class TestQueryRange:
    @pytest.mark.asyncio
    async def test_raises_when_not_connected(self, adapter):
        adapter._connected = False
        with pytest.raises(DatabaseError, match="Not connected"):
            await adapter.query_range(
                "x",
                datetime(2026, 1, 1, tzinfo=UTC),
                datetime(2026, 1, 2, tzinfo=UTC),
            )

    @pytest.mark.asyncio
    async def test_returns_documents_with_id_stripped(self, adapter):
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.to_list = AsyncMock(
            return_value=[
                {"_id": "abc", "symbol": "BTCUSDT", "value": 1},
                {"_id": "def", "symbol": "BTCUSDT", "value": 2},
            ]
        )
        coll = MagicMock()
        coll.find.return_value = cursor
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        results = await adapter.query_range(
            "x",
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC),
            symbol="BTCUSDT",
        )
        assert len(results) == 2
        assert "_id" not in results[0]
        assert "_id" not in results[1]
        # Query filter contained symbol.
        called_q = coll.find.call_args[0][0]
        assert called_q["symbol"] == "BTCUSDT"

    @pytest.mark.asyncio
    async def test_pymongo_error_raises_database_error(self, adapter):
        coll = MagicMock()
        coll.find.side_effect = PyMongoError("read timeout")
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        with pytest.raises(DatabaseError, match="Failed to query range"):
            await adapter.query_range(
                "x",
                datetime(2026, 1, 1, tzinfo=UTC),
                datetime(2026, 1, 2, tzinfo=UTC),
            )

    @pytest.mark.asyncio
    async def test_limit_pushes_skip_and_limit_onto_cursor(self, adapter):
        # petrosa-data-manager#331: limit/offset must be pushed onto the
        # Mongo cursor (skip/limit), not applied by slicing the full result
        # list in Python.
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.skip.return_value = cursor
        cursor.limit.return_value = cursor
        cursor.to_list = AsyncMock(
            return_value=[{"_id": "a", "symbol": "BTCUSDT", "value": 1}]
        )
        coll = MagicMock()
        coll.find.return_value = cursor
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        results = await adapter.query_range(
            "x",
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC),
            symbol="BTCUSDT",
            limit=5,
            offset=10,
        )
        assert len(results) == 1
        cursor.skip.assert_called_once_with(10)
        cursor.limit.assert_called_once_with(5)

    @pytest.mark.asyncio
    async def test_descending_sorts_newest_first(self, adapter):
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.to_list = AsyncMock(return_value=[])
        coll = MagicMock()
        coll.find.return_value = cursor
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.query_range(
            "x",
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC),
            descending=True,
        )
        # DESCENDING == -1 in pymongo.
        cursor.sort.assert_called_once_with("timestamp", -1)

    @pytest.mark.asyncio
    async def test_no_limit_does_not_call_skip_or_limit(self, adapter):
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.to_list = AsyncMock(return_value=[])
        coll = MagicMock()
        coll.find.return_value = cursor
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.query_range(
            "x",
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC),
        )
        cursor.skip.assert_not_called()
        cursor.limit.assert_not_called()


class TestQueryLatest:
    @pytest.mark.asyncio
    async def test_strips_id(self, adapter):
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.limit.return_value = cursor
        cursor.to_list = AsyncMock(return_value=[{"_id": "x", "v": 1}])
        coll = MagicMock()
        coll.find.return_value = cursor
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        result = await adapter.query_latest("x", symbol="BTCUSDT", limit=3)
        assert "_id" not in result[0]

    @pytest.mark.asyncio
    async def test_sorts_new_and_legacy_documents_by_computation_time(self, adapter):
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.limit.return_value = cursor
        cursor.to_list = AsyncMock(return_value=[])
        coll = MagicMock()
        coll.find.return_value = cursor
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.query_latest("analytics_BTCUSDT_regime", limit=1)

        cursor.sort.assert_called_once_with(
            [
                ("timestamp", -1),
                ("metadata.computed_at", -1),
                ("_id", -1),
            ]
        )

    @pytest.mark.asyncio
    async def test_raises_when_not_connected(self, adapter):
        adapter._connected = False
        with pytest.raises(DatabaseError, match="Not connected"):
            await adapter.query_latest("x")


class TestGetRecordCount:
    @pytest.mark.asyncio
    async def test_returns_count(self, adapter):
        coll = MagicMock()
        coll.count_documents = AsyncMock(return_value=42)
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        assert (
            await adapter.get_record_count(
                "x",
                start=datetime(2026, 1, 1, tzinfo=UTC),
                end=datetime(2026, 1, 2, tzinfo=UTC),
                symbol="BTCUSDT",
            )
            == 42
        )

    @pytest.mark.asyncio
    async def test_raises_when_not_connected(self, adapter):
        adapter._connected = False
        with pytest.raises(DatabaseError, match="Not connected"):
            await adapter.get_record_count("x")

    @pytest.mark.asyncio
    async def test_pymongo_error_raises_database_error(self, adapter):
        coll = MagicMock()
        coll.count_documents = AsyncMock(side_effect=PyMongoError("x"))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        with pytest.raises(DatabaseError, match="Failed to count"):
            await adapter.get_record_count("x")


class TestEnsureIndexes:
    @pytest.mark.asyncio
    async def test_creates_strategy_position_updated_at_index(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("strategy_positions")

        indexes = coll.create_indexes.call_args.args[0]
        assert {"_updated_at": 1} in [index.document["key"] for index in indexes]

    @pytest.mark.asyncio
    async def test_creates_schema_specific_indexes(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        await adapter.ensure_indexes("schemas")
        coll.create_indexes.assert_called_once()
        # Schemas collection should have its five indexes plus TTL coverage.
        indexes = coll.create_indexes.call_args[0][0]
        assert len(indexes) == 6

    @pytest.mark.asyncio
    async def test_creates_default_time_series_indexes(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        await adapter.ensure_indexes("trades_BTCUSDT")
        indexes = coll.create_indexes.call_args[0][0]
        # Raw trades use a partial TTL after the historic copy is recorded.
        assert len(indexes) == 3
        assert any("expireAfterSeconds" in ix.document for ix in indexes)

    @pytest.mark.asyncio
    async def test_normalizes_naive_iso_timestamps_to_utc(self, adapter):
        adapter.db.__getitem__ = MagicMock(return_value=MagicMock())
        coll = adapter.db["trades_BTCUSDT"]
        coll.insert_many = AsyncMock(return_value=MagicMock(inserted_ids=["one"]))

        from pydantic import BaseModel

        class Event(BaseModel):
            timestamp: str

        await adapter.write([Event(timestamp="2026-10-02T12:00:00")], "trades_BTCUSDT")

        stored = coll.insert_many.call_args.args[0][0]
        assert stored["timestamp"].tzinfo is not None
        assert stored["timestamp"].utcoffset().total_seconds() == 0

    @pytest.mark.asyncio
    async def test_rejects_invalid_timestamp_before_mongo_write(self, adapter):
        coll = MagicMock()
        coll.insert_many = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        from pydantic import BaseModel

        class Event(BaseModel):
            timestamp: str

        with pytest.raises(ValueError, match="invalid timestamp"):
            await adapter.write([Event(timestamp="not-a-date")], "trades_BTCUSDT")
        coll.insert_many.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_unique_extractor_kline_index(self, adapter):
        coll = MagicMock()
        coll.create_index = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("klines_1h")

        coll.create_index.assert_any_await(
            [("symbol", 1), ("timestamp", 1)],
            unique=True,
            name="symbol_timestamp_unique",
        )
        assert coll.create_index.await_count == 2

    @pytest.mark.asyncio
    async def test_klines_count_filter_matches_explain_index_contract(self, adapter):
        coll = MagicMock()
        coll.create_index = AsyncMock()
        coll.count_documents = AsyncMock(return_value=7)
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("klines_1h")
        count = await adapter.get_record_count(
            "klines_1h",
            start=datetime(2026, 1, 1, tzinfo=UTC),
            end=datetime(2026, 1, 2, tzinfo=UTC),
            symbol="BTCUSDT",
        )

        assert count == 7
        coll.count_documents.assert_awaited_once_with(
            {
                "timestamp": {
                    "$gte": datetime(2026, 1, 1, tzinfo=UTC),
                    "$lt": datetime(2026, 1, 2, tzinfo=UTC),
                },
                "symbol": "BTCUSDT",
            }
        )
        assert any(
            call.args[0]
            == [
                ("symbol", 1),
                ("timestamp", 1),
            ]
            for call in coll.create_index.await_args_list
        )

    @pytest.mark.asyncio
    async def test_creates_intents_collection_indexes(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        await adapter.ensure_indexes("intents")
        indexes = coll.create_indexes.call_args[0][0]
        # intent_id (unique), strategy_id, decision_id (sparse), timestamp,
        # received_at TTL (data-manager#244) = 5
        assert len(indexes) == 5
        # The received_at TTL index self-heals the Atlas-quota fix (dm#244):
        # a dedicated name on the subscriber-set received_at datetime.
        import constants

        ttl = [ix for ix in indexes if "expireAfterSeconds" in ix.document]
        assert len(ttl) == 1
        assert ttl[0].document["name"] == "received_at_ttl_1d"
        assert ttl[0].document["expireAfterSeconds"] == constants.INTENTS_TTL_SECONDS
        timestamp = [ix for ix in indexes if ix.document["key"] == {"timestamp": 1}]
        assert len(timestamp) == 1
        assert "expireAfterSeconds" not in timestamp[0].document

    @pytest.mark.asyncio
    async def test_lease_indexes_use_isolated_database(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.lease_db = MagicMock()
        adapter.lease_db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("service_leases")

        adapter.lease_db.__getitem__.assert_called_once_with("service_leases")
        coll.create_indexes.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_creates_cio_decisions_collection_indexes(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        await adapter.ensure_indexes("cio_decisions")
        indexes = coll.create_indexes.call_args[0][0]
        # decision_id (unique), strategy_id, timestamp, action,
        # received_at TTL (2026-09-20) = 5
        assert len(indexes) == 5
        # 2026-09-20: unlike signals (maintenance-job-only, which is exactly
        # why it went unapplied in prod undetected), cio_decisions bakes its
        # TTL self-heal into ensure_indexes from day one, mirroring intents.
        import constants

        ttl = [ix for ix in indexes if "expireAfterSeconds" in ix.document]
        assert len(ttl) == 1
        assert ttl[0].document["name"] == "received_at_ttl_1d"
        assert (
            ttl[0].document["expireAfterSeconds"] == constants.CIO_DECISIONS_TTL_SECONDS
        )

    # Collections whose rows must also live in MySQL (the historic copy) use a
    # partial TTL so only confirmed copied rows can expire.
    MYSQL_COPY_REQUIRED = (
        "execution_events",
        "pnl_events",
        "trades_BTCUSDT",
        "trades_ETHUSDT",
        "positions",
        "daily_pnl",
    )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("collection", MYSQL_COPY_REQUIRED)
    async def test_mysql_copy_required_collections_get_guarded_ttl(
        self, adapter, collection
    ):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        coll.aggregate.return_value.to_list = AsyncMock(return_value=[])  # #984
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes(collection)

        indexes = coll.create_indexes.call_args.args[0]
        ttl = [ix for ix in indexes if "expireAfterSeconds" in ix.document]
        assert len(ttl) == 1
        if collection in {"execution_events", "trades_BTCUSDT"}:
            assert ttl[0].document["partialFilterExpression"] == {
                "mysql_copied_at": {"$exists": True}
            }

    def test_copy_required_ttls_are_not_disabled_without_proof(self):
        import constants

        assert constants.HISTORIC_COPY_PROOF_ENABLED is False

    @pytest.mark.asyncio
    async def test_copy_required_ttls_are_enabled_after_proof(
        self, adapter, monkeypatch
    ):
        import constants

        monkeypatch.setattr(constants, "HISTORIC_COPY_PROOF_ENABLED", True)
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("execution_events")
        indexes = coll.create_indexes.call_args.args[0]
        ttl = [ix for ix in indexes if "expireAfterSeconds" in ix.document]
        assert len(ttl) == 1
        assert ttl[0].document["partialFilterExpression"] == {
            "mysql_copied_at": {"$exists": True}
        }

        await adapter.ensure_indexes("trades_BTCUSDT")
        indexes = coll.create_indexes.call_args.args[0]
        ttl = [ix for ix in indexes if "expireAfterSeconds" in ix.document]
        assert len(ttl) == 1
        assert ttl[0].document["expireAfterSeconds"] == constants.TRADES_TTL_SECONDS

    @pytest.mark.asyncio
    async def test_execution_events_index_supports_filter_and_descending_timestamp(
        self, adapter
    ):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("execution_events")

        indexes = coll.create_indexes.call_args.args[0]
        matching = [
            index
            for index in indexes
            if index.document.get("name") == "event_type_timestamp_desc"
        ]
        assert len(matching) == 1
        assert matching[0].document["key"] == {
            "event_type": 1,
            "timestamp": -1,
        }
        strategy_matching = [
            index
            for index in indexes
            if index.document.get("name") == "strategy_event_type_timestamp_desc"
        ]
        assert len(strategy_matching) == 1
        assert strategy_matching[0].document["key"] == {
            "strategy_id": 1,
            "event_type": 1,
            "timestamp": -1,
        }

    @pytest.mark.asyncio
    async def test_swallows_pymongo_error(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock(side_effect=PyMongoError("x"))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        # Must not raise.
        await adapter.ensure_indexes("any")

    @pytest.mark.asyncio
    async def test_ttl_is_retried_when_another_index_fails(self, adapter):
        coll = MagicMock()
        coll.index_information = AsyncMock(return_value={})
        coll.create_indexes = AsyncMock(side_effect=PyMongoError("duplicate key"))
        coll.create_index = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("positions")

        # The TTL retry, then the overlay index on its own (#955).
        coll.create_index.assert_any_await(
            [("_ttl_expires_at", 1)],
            expireAfterSeconds=30 * 86400,
            name="application_ttl",
            partialFilterExpression={"_ttl_expires_at": {"$exists": True}},
        )
        assert coll.create_index.await_count == 2

    @pytest.mark.asyncio
    async def test_ttl_retry_error_is_swallowed(self, adapter):
        coll = MagicMock()
        coll.index_information = AsyncMock(return_value={})
        coll.create_indexes = AsyncMock(side_effect=PyMongoError("duplicate key"))
        coll.create_index = AsyncMock(side_effect=PyMongoError("ttl failure"))
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("positions")

        # The TTL retry and the overlay index both fail and both are swallowed.
        assert coll.create_index.await_count == 2

    @pytest.mark.asyncio
    async def test_strategy_lifecycle_states_index_supports_live_reads(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("strategy_lifecycle_states")

        indexes = coll.create_indexes.call_args.args[0]
        matching = [
            index
            for index in indexes
            if index.document.get("name") == "strategy_id_timestamp_desc"
        ]
        assert len(matching) == 1
        assert matching[0].document["key"] == {"strategy_id": 1, "timestamp": -1}

    @pytest.mark.asyncio
    async def test_state_collection_ttl_is_partial(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("positions")

        ttl = [
            index
            for index in coll.create_indexes.call_args.args[0]
            if "expireAfterSeconds" in index.document
        ]
        assert len(ttl) == 1
        assert ttl[0].document["key"] == {"_ttl_expires_at": 1}
        assert ttl[0].document["partialFilterExpression"] == {
            "_ttl_expires_at": {"$exists": True}
        }

    @pytest.mark.asyncio
    async def test_ttl_coverage_fails_for_missing_index(self, adapter):
        coll = MagicMock()
        coll.create_indexes = AsyncMock()
        coll.index_information = AsyncMock(return_value={"_id_": {"key": {"_id": 1}}})
        database = MagicMock()
        database.list_collection_names = AsyncMock(return_value=["positions"])
        database.__getitem__ = MagicMock(return_value=coll)
        adapter.client.list_database_names = AsyncMock(return_value=["petrosa"])
        adapter.client.__getitem__ = MagicMock(return_value=database)

        with pytest.raises(DatabaseError, match="no verified TTL index"):
            await adapter.ensure_ttl_coverage()

    @pytest.mark.asyncio
    async def test_ttl_coverage_heals_rest_then_raises_for_unregistered_989(
        self, adapter, caplog
    ):
        coll = MagicMock()
        coll.index_information = AsyncMock(
            return_value={
                "application_ttl": {
                    "key": {"_ttl_expires_at": 1},
                    "expireAfterSeconds": 30 * 86400,
                    "partialFilterExpression": {"_ttl_expires_at": {"$exists": True}},
                }
            }
        )
        database = MagicMock()
        database.list_collection_names = AsyncMock(
            return_value=["no_such_registered_collection_989", "positions"]
        )
        database.__getitem__ = MagicMock(return_value=coll)
        adapter.client.list_database_names = AsyncMock(return_value=["petrosa"])
        adapter.client.__getitem__ = MagicMock(return_value=database)
        adapter.ensure_indexes = AsyncMock()

        with pytest.raises(
            DatabaseError,
            match=r"no registered TTL policy: petrosa\.no_such_registered_collection_989$",
        ):
            await adapter.ensure_ttl_coverage()

        adapter.ensure_indexes.assert_awaited_once_with("positions", database=database)
        assert "no_such_registered_collection_989 has no registered TTL" in caplog.text

    @pytest.mark.asyncio
    async def test_ttl_coverage_checks_application_databases_only(self, adapter):
        coll = MagicMock()
        coll.index_information = AsyncMock(
            return_value={
                "application_ttl": {
                    "key": {"_ttl_expires_at": 1},
                    "expireAfterSeconds": 30 * 86400,
                    "partialFilterExpression": {"_ttl_expires_at": {"$exists": True}},
                }
            }
        )
        application_db = MagicMock()
        application_db.list_collection_names = AsyncMock(return_value=["positions"])
        application_db.__getitem__ = MagicMock(return_value=coll)
        adapter.client.list_database_names = AsyncMock(
            return_value=["petrosa", "admin", "config", "local"]
        )
        adapter.client.__getitem__ = MagicMock(return_value=application_db)
        adapter.ensure_indexes = AsyncMock()

        await adapter.ensure_ttl_coverage()

        adapter.ensure_indexes.assert_awaited_once_with(
            "positions", database=application_db
        )

    @pytest.mark.asyncio
    async def test_ttl_coverage_checks_each_application_database(self, adapter):
        def database_with_verified_ttl():
            coll = MagicMock()
            coll.index_information = AsyncMock(
                return_value={
                    "application_ttl": {
                        "key": {"_ttl_expires_at": 1},
                        "expireAfterSeconds": 30 * 86400,
                        "partialFilterExpression": {
                            "_ttl_expires_at": {"$exists": True}
                        },
                    }
                }
            )
            database = MagicMock()
            database.list_collection_names = AsyncMock(return_value=["positions"])
            database.__getitem__ = MagicMock(return_value=coll)
            return database

        first_database = database_with_verified_ttl()
        second_database = database_with_verified_ttl()
        adapter.client.list_database_names = AsyncMock(
            return_value=["petrosa", "binance", "admin", "config", "local"]
        )
        adapter.client.__getitem__ = MagicMock(
            side_effect={
                "petrosa": first_database,
                "binance": second_database,
            }.__getitem__
        )
        adapter.ensure_indexes = AsyncMock()

        await adapter.ensure_ttl_coverage()

        assert adapter.ensure_indexes.await_args_list == [
            (("positions",), {"database": first_database}),
            (("positions",), {"database": second_database}),
        ]

    @pytest.mark.asyncio
    async def test_existing_ttl_index_is_reused_without_option_conflict(self, adapter):
        coll = MagicMock()
        coll.index_information = AsyncMock(
            return_value={
                "_ttl_inserted_at_ttl": {
                    "key": {"_ttl_inserted_at": 1},
                    "expireAfterSeconds": 30 * 86400,
                }
            }
        )
        coll.create_indexes = AsyncMock()
        coll.drop_index = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("signals")

        indexes = coll.create_indexes.call_args.args[0]
        assert not any(
            index.document.get("key") == {"_ttl_inserted_at": 1}
            and "expireAfterSeconds" in index.document
            for index in indexes
        )
        coll.drop_index.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_conflicting_ttl_index_name_is_repaired(self, adapter):
        coll = MagicMock()
        coll.index_information = AsyncMock(
            return_value={
                "application_ttl": {
                    "key": {"timestamp": 1},
                    "expireAfterSeconds": 3600,
                }
            }
        )
        coll.create_indexes = AsyncMock()
        coll.drop_index = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("trading_configs_audit")

        coll.drop_index.assert_awaited_once_with("application_ttl")
        indexes = coll.create_indexes.call_args.args[0]
        assert any(
            index.document.get("key") == {"_ttl_expires_at": 1}
            and index.document.get("expireAfterSeconds") == 30 * 86400
            for index in indexes
        )

    @pytest.mark.asyncio
    async def test_equivalent_legacy_index_name_is_reused(self, adapter):
        coll = MagicMock()
        coll.index_information = AsyncMock(
            return_value={
                "idx_timestamp": {"key": {"timestamp": 1}},
                "symbol_timestamp": {"key": {"symbol": 1, "timestamp": 1}},
            }
        )
        coll.create_indexes = AsyncMock()
        coll.drop_index = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("trading_configs_audit")

        indexes = coll.create_indexes.call_args.args[0]
        assert not any(
            index.document.get("key") == {"timestamp": 1} for index in indexes
        )
        coll.drop_index.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_existing_ttl_replaces_plain_index_request(self, adapter):
        coll = MagicMock()
        coll.index_information = AsyncMock(
            return_value={
                "timestamp_1": {
                    "key": {"timestamp": 1},
                    "expireAfterSeconds": 604800,
                },
            }
        )
        coll.create_indexes = AsyncMock()
        coll.drop_index = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("intents")

        assert not any(
            index.document.get("key") == {"timestamp": 1}
            and "expireAfterSeconds" not in index.document
            for index in coll.create_indexes.call_args.args[0]
        )

    @pytest.mark.asyncio
    async def test_config_rate_limits_replaces_conflicting_ttl_without_duplicate_key(
        self, adapter
    ):
        coll = MagicMock()
        coll.index_information = AsyncMock(
            return_value={
                "application_ttl": {
                    "key": {"timestamp": 1},
                    "expireAfterSeconds": 30 * 86400,
                }
            }
        )
        coll.create_indexes = AsyncMock()
        coll.drop_index = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("config_rate_limits")

        coll.drop_index.assert_awaited_once_with("application_ttl")
        indexes = coll.create_indexes.call_args.args[0]
        ttl_indexes = [
            index
            for index in indexes
            if index.document.get("key") == {"timestamp": 1}
            and "expireAfterSeconds" in index.document
        ]
        assert len(ttl_indexes) == 1
        assert ttl_indexes[0].document["expireAfterSeconds"] == 3600
        assert ttl_indexes[0].document["name"] == "timestamp_ttl_1h"

    @pytest.mark.asyncio
    async def test_mismatched_proposed_ttl_options_are_replaced(
        self, adapter, monkeypatch
    ):
        from data_manager.persistence_registry import TTLPolicy

        monkeypatch.setattr(
            "data_manager.db.mongodb_adapter.ttl_policy_for_collection",
            lambda _collection: TTLPolicy(
                "timestamp", 30 * 86400, {"historic_copy": {"$exists": True}}
            ),
        )
        monkeypatch.setattr(
            "data_manager.db.mongodb_adapter.constants.HISTORIC_COPY_PROOF_ENABLED",
            True,
        )
        coll = MagicMock()
        coll.index_information = AsyncMock(return_value={})
        coll.create_indexes = AsyncMock()
        coll.drop_index = AsyncMock()
        adapter.db.__getitem__ = MagicMock(return_value=coll)

        await adapter.ensure_indexes("execution_events")

        indexes = coll.create_indexes.call_args.args[0]
        ttl = [
            index
            for index in indexes
            if index.document.get("key") == {"timestamp": 1}
            and "expireAfterSeconds" in index.document
        ]
        assert len(ttl) == 1
        assert ttl[0].document["partialFilterExpression"] == {
            "historic_copy": {"$exists": True}
        }

    @pytest.mark.asyncio
    async def test_raises_when_not_connected(self, adapter):
        adapter._connected = False
        with pytest.raises(DatabaseError, match="Not connected"):
            await adapter.ensure_indexes("any")


class TestDeleteRange:
    @pytest.mark.asyncio
    async def test_returns_deleted_count(self, adapter):
        coll = MagicMock()
        coll.delete_many = AsyncMock(return_value=MagicMock(deleted_count=5))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        result = await adapter.delete_range(
            "x",
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC),
            symbol="BTCUSDT",
        )
        assert result == 5

    @pytest.mark.asyncio
    async def test_raises_when_not_connected(self, adapter):
        adapter._connected = False
        with pytest.raises(DatabaseError, match="Not connected"):
            await adapter.delete_range(
                "x",
                datetime(2026, 1, 1, tzinfo=UTC),
                datetime(2026, 1, 2, tzinfo=UTC),
            )

    @pytest.mark.asyncio
    async def test_pymongo_error_raises_database_error(self, adapter):
        coll = MagicMock()
        coll.delete_many = AsyncMock(side_effect=PyMongoError("x"))
        adapter.db.__getitem__ = MagicMock(return_value=coll)
        with pytest.raises(DatabaseError, match="Failed to delete"):
            await adapter.delete_range(
                "x",
                datetime(2026, 1, 1, tzinfo=UTC),
                datetime(2026, 1, 2, tzinfo=UTC),
            )


class TestListCollections:
    @pytest.mark.asyncio
    async def test_returns_collection_names(self, adapter):
        adapter.db.list_collection_names = AsyncMock(
            return_value=["candles_BTCUSDT", "trades_BTCUSDT"]
        )
        assert await adapter.list_collections() == [
            "candles_BTCUSDT",
            "trades_BTCUSDT",
        ]

    @pytest.mark.asyncio
    async def test_raises_when_not_connected(self, adapter):
        adapter._connected = False
        with pytest.raises(DatabaseError, match="Not connected"):
            await adapter.list_collections()

    @pytest.mark.asyncio
    async def test_pymongo_error_raises_database_error(self, adapter):
        adapter.db.list_collection_names = AsyncMock(side_effect=PyMongoError("x"))
        with pytest.raises(DatabaseError, match="Failed to list"):
            await adapter.list_collections()


class TestConfigurationMethods:
    @pytest.mark.asyncio
    async def test_get_app_config_returns_none_when_not_connected(self, adapter):
        adapter._connected = False
        assert await adapter.get_app_config() is None

    @pytest.mark.asyncio
    async def test_get_app_config_returns_document(self, adapter):
        adapter.db.app_config.find_one = AsyncMock(return_value={"k": "v"})
        assert await adapter.get_app_config() == {"k": "v"}

    @pytest.mark.asyncio
    async def test_get_app_config_returns_none_on_exception(self, adapter):
        adapter.db.app_config.find_one = AsyncMock(side_effect=RuntimeError("x"))
        assert await adapter.get_app_config() is None

    @pytest.mark.asyncio
    async def test_upsert_app_config_returns_id_for_new(self, adapter):
        adapter.db.app_config.replace_one = AsyncMock(
            return_value=MagicMock(upserted_id="new-id")
        )
        result = await adapter.upsert_app_config({"k": "v"}, {"by": "tester"})
        assert result == "new-id"

    @pytest.mark.asyncio
    async def test_upsert_app_config_returns_updated_for_existing(self, adapter):
        adapter.db.app_config.replace_one = AsyncMock(
            return_value=MagicMock(upserted_id=None)
        )
        assert await adapter.upsert_app_config({"k": "v"}, {}) == "updated"

    @pytest.mark.asyncio
    async def test_upsert_app_config_returns_none_when_disconnected(self, adapter):
        adapter._connected = False
        assert await adapter.upsert_app_config({}, {}) is None

    @pytest.mark.asyncio
    async def test_upsert_app_config_returns_none_on_exception(self, adapter):
        adapter.db.app_config.replace_one = AsyncMock(side_effect=RuntimeError("x"))
        assert await adapter.upsert_app_config({}, {}) is None

    @pytest.mark.asyncio
    async def test_get_global_config(self, adapter):
        adapter.db.strategy_configs_global.find_one = AsyncMock(
            return_value={"strategy_id": "s1"}
        )
        result = await adapter.get_global_config("s1")
        assert result == {"strategy_id": "s1"}

    @pytest.mark.asyncio
    async def test_get_global_config_returns_none_on_exception(self, adapter):
        adapter.db.strategy_configs_global.find_one = AsyncMock(
            side_effect=RuntimeError("x")
        )
        assert await adapter.get_global_config("s1") is None

    @pytest.mark.asyncio
    async def test_upsert_global_config_returns_id(self, adapter):
        adapter.db.strategy_configs_global.replace_one = AsyncMock(
            return_value=MagicMock(upserted_id="new")
        )
        result = await adapter.upsert_global_config("s1", {}, {})
        assert result == "new"

    @pytest.mark.asyncio
    async def test_upsert_global_config_returns_updated(self, adapter):
        adapter.db.strategy_configs_global.replace_one = AsyncMock(
            return_value=MagicMock(upserted_id=None)
        )
        assert await adapter.upsert_global_config("s1", {}, {}) == "updated"

    @pytest.mark.asyncio
    async def test_upsert_global_config_returns_none_on_exception(self, adapter):
        adapter.db.strategy_configs_global.replace_one = AsyncMock(
            side_effect=RuntimeError("x")
        )
        assert await adapter.upsert_global_config("s1", {}, {}) is None

    @pytest.mark.asyncio
    async def test_get_symbol_config(self, adapter):
        adapter.db.strategy_configs_symbol.find_one = AsyncMock(return_value={"k": "v"})
        assert await adapter.get_symbol_config("s1", "BTCUSDT") == {"k": "v"}

    @pytest.mark.asyncio
    async def test_get_symbol_config_returns_none_on_exception(self, adapter):
        adapter.db.strategy_configs_symbol.find_one = AsyncMock(
            side_effect=RuntimeError("x")
        )
        assert await adapter.get_symbol_config("s1", "BTCUSDT") is None

    @pytest.mark.asyncio
    async def test_upsert_symbol_config(self, adapter):
        adapter.db.strategy_configs_symbol.replace_one = AsyncMock(
            return_value=MagicMock(upserted_id=None)
        )
        assert await adapter.upsert_symbol_config("s1", "BTCUSDT", {}, {}) == "updated"

    @pytest.mark.asyncio
    async def test_upsert_symbol_config_returns_none_on_exception(self, adapter):
        adapter.db.strategy_configs_symbol.replace_one = AsyncMock(
            side_effect=RuntimeError("x")
        )
        assert await adapter.upsert_symbol_config("s1", "BTCUSDT", {}, {}) is None

    @pytest.mark.asyncio
    async def test_delete_global_config(self, adapter):
        adapter.db.strategy_configs_global.delete_one = AsyncMock(
            return_value=MagicMock(deleted_count=1)
        )
        assert await adapter.delete_global_config("s1") is True

    @pytest.mark.asyncio
    async def test_delete_global_config_returns_false_on_exception(self, adapter):
        adapter.db.strategy_configs_global.delete_one = AsyncMock(
            side_effect=RuntimeError("x")
        )
        assert await adapter.delete_global_config("s1") is False

    @pytest.mark.asyncio
    async def test_delete_symbol_config(self, adapter):
        adapter.db.strategy_configs_symbol.delete_one = AsyncMock(
            return_value=MagicMock(deleted_count=1)
        )
        assert await adapter.delete_symbol_config("s1", "BTCUSDT") is True

    @pytest.mark.asyncio
    async def test_delete_symbol_config_returns_false_on_exception(self, adapter):
        adapter.db.strategy_configs_symbol.delete_one = AsyncMock(
            side_effect=RuntimeError("x")
        )
        assert await adapter.delete_symbol_config("s1", "BTCUSDT") is False

    @pytest.mark.asyncio
    async def test_list_all_strategy_ids(self, adapter):
        adapter.db.strategy_configs_global.distinct = AsyncMock(
            return_value=["s1", "s2"]
        )
        adapter.db.strategy_configs_symbol.distinct = AsyncMock(
            return_value=["s2", "s3"]
        )
        ids = await adapter.list_all_strategy_ids()
        assert ids == ["s1", "s2", "s3"]

    @pytest.mark.asyncio
    async def test_list_all_strategy_ids_returns_empty_on_exception(self, adapter):
        adapter.db.strategy_configs_global.distinct = AsyncMock(
            side_effect=RuntimeError("x")
        )
        assert await adapter.list_all_strategy_ids() == []
