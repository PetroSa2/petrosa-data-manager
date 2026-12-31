"""
Pytest configuration and fixtures for the Data Manager service.
"""

import os
from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("DEPLOYMENT_TIER", "qa")

import pytest
from mongomock import aggregate as mongomock_aggregate

import constants

# Disable OpenTelemetry auto-initialization during tests
os.environ["OTEL_NO_AUTO_INIT"] = "1"
os.environ["OTEL_SDK_DISABLED"] = "true"
os.environ["OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED"] = "false"
os.environ["ENVIRONMENT"] = "testing"


def pytest_configure(config):
    """Setup before any tests are run."""
    os.environ["OTEL_NO_AUTO_INIT"] = "1"
    os.environ["OTEL_SDK_DISABLED"] = "true"
    os.environ["DEPLOYMENT_TIER"] = "qa"


_mongomock_array_operator = mongomock_aggregate._Parser._handle_array_operator


def _array_operator_for_live_ids(parser, operator, value):
    if operator == "$range":
        return list(range(*(parser.parse(item) for item in value)))
    if operator == "$reduce":
        result = parser.parse(value["initialValue"])
        for item in parser.parse(value["input"]):
            result = mongomock_aggregate._Parser(
                parser._doc_dict,
                dict(parser._user_vars, value=result, this=item),
                ignore_missing_keys=parser._ignore_missing_keys,
            ).parse(value["in"])
        return result
    if operator == "$slice":  # mongomock takes the start literally, not "$$start"
        value = [value[0], parser.parse(value[1]), *value[2:]]
    return _mongomock_array_operator(parser, operator, value)


@pytest.fixture(scope="session", autouse=True)
def mongomock_operators_for_live_ids():
    """mongomock lacks $range, $reduce and a variable $slice start, which the live closed ids read uses (#1159)."""
    with patch.object(
        mongomock_aggregate._Parser,
        "_handle_array_operator",
        _array_operator_for_live_ids,
    ):
        yield


@pytest.fixture(autouse=True)
def enable_legacy_mysql_writes_for_existing_route_tests(monkeypatch):
    """Keep pre-read-only route tests focused on their existing behavior."""
    monkeypatch.setattr(constants, "GENERIC_MYSQL_WRITES_ENABLED", True)
    monkeypatch.setenv("DEPLOYMENT_TIER", "qa")


@pytest.fixture(autouse=True)
def reset_scorecard_process_caches():
    """The scorecard's fill and decision caches are process-wide; no test may see another's."""
    from data_manager.api.routes import strategy_net_r

    strategy_net_r._reset_fill_cache()
    strategy_net_r._reset_decision_cache()
    yield
    strategy_net_r._reset_fill_cache()
    strategy_net_r._reset_decision_cache()


@pytest.fixture
def mock_nats_client():
    """Create a mock NATS client."""
    client = AsyncMock()
    client.is_connected = True
    client.connect = AsyncMock()
    client.subscribe = AsyncMock()
    client.publish = AsyncMock()
    client.close = AsyncMock()
    return client


@pytest.fixture
def mock_mongodb_client():
    """Create a mock MongoDB client."""
    from unittest.mock import MagicMock

    client = MagicMock()
    db = MagicMock()
    collection = MagicMock()

    # Setup standard return values
    collection.find_one.return_value = None
    collection.insert_one.return_value = Mock(inserted_id="test_id")
    collection.find.return_value = []
    collection.count_documents.return_value = 0

    # Mock the dictionary-style access
    db.__getitem__.return_value = collection
    client.__getitem__.return_value = db

    return client


@pytest.fixture
def mock_mysql_connection():
    """Create a mock MySQL connection."""
    from unittest.mock import MagicMock

    connection = MagicMock()
    cursor = MagicMock()

    cursor.execute = MagicMock()
    cursor.fetchall.return_value = []
    cursor.fetchone.return_value = None

    # Support context manager
    connection.cursor.return_value.__enter__.return_value = cursor
    return connection


@pytest.fixture
def test_streams() -> list[str]:
    """Test stream list."""
    return ["btcusdt@trade", "ethusdt@ticker"]


@pytest.fixture
def sample_metrics_data():
    """Sample business metrics data."""
    return {
        "service": "ta-bot",
        "symbol": "BTCUSDT",
        "strategy": "momentum_breakout",
        "metrics": {
            "win_rate": 0.65,
            "profit_factor": 1.8,
            "avg_trade_duration": 3600,
            "volatility_of_volatility": 0.01,
            "metadata": {
                "computed_at": datetime(2024, 1, 1, 0, 0, 0),
            },
        },
    }


@pytest.fixture
def sample_klines_data():
    """Sample klines data for database tests."""
    return [
        {
            "symbol": "BTCUSDT",
            "timestamp": datetime(2024, 1, 1, 0, 0, 0),
            "open": 50000.0,
            "high": 51000.0,
            "low": 49000.0,
            "close": 50500.0,
            "volume": 100.0,
        },
        {
            "symbol": "BTCUSDT",
            "timestamp": datetime(2024, 1, 1, 1, 0, 0),
            "open": 50500.0,
            "high": 52000.0,
            "low": 50000.0,
            "close": 51500.0,
            "volume": 150.0,
        },
    ]


@pytest.fixture
def mock_db_manager(mock_mongodb_client, mock_mysql_connection):
    """Create a mock database manager."""
    manager = Mock()
    manager.mongodb = mock_mongodb_client
    manager.mysql = mock_mysql_connection
    manager.initialize = AsyncMock()
    manager.shutdown = AsyncMock()
    manager.is_healthy = Mock(return_value=True)
    manager.mongo_healthy = Mock(return_value=True)
    manager.health_check = Mock(
        return_value={
            "mysql": {"connected": True, "latency_ms": 1.5},
            "mongodb": {"connected": True, "latency_ms": 2.1},
        }
    )

    # Mock adapters
    manager.mongodb_adapter = Mock()
    manager.mongodb_adapter.query_range = AsyncMock(return_value=[])
    manager.mongodb_adapter.query_latest = AsyncMock(return_value=[])
    manager.mongodb_adapter.find_paginated = AsyncMock(return_value=([], 0))
    manager.mongodb_adapter.write = AsyncMock()
    manager.mongodb_adapter.get_record_count = AsyncMock(return_value=0)

    manager.mysql_adapter = Mock()
    manager.mysql_adapter.query_range = Mock(return_value=[])
    manager.mysql_adapter.query_latest = Mock(return_value={})
    manager.mysql_adapter.find_paginated = Mock(return_value=([], 0))
    manager.mysql_adapter.write = Mock()
    manager.mysql_adapter.get_record_count = Mock(return_value=0)

    # Mock configuration repository
    manager.configuration = AsyncMock()

    return manager


@pytest.fixture(autouse=True)
def reset_live_closed_last_good(monkeypatch):
    """The rounds overlay keeps the last live closed ids in process (#955); no test may see another's."""
    from data_manager.api.routes import analysis

    # TTL 0 keeps every test on the read path; the #999 tests set their own TTL.
    monkeypatch.setattr(analysis, "_LIVE_CLOSED_IDS_CACHE_TTL_SECONDS", 0.0)
    analysis._live_closed_last_good = None
    analysis._live_closed_in_flight = None
    yield
    analysis._live_closed_last_good = None
    analysis._live_closed_in_flight = None
