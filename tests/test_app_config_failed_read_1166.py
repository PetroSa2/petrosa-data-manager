"""A failed application-config read is never taken as an empty store (petrosa-data-manager#1166).

The real repository runs behind the real routes; only the MongoDB collections are fakes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import data_manager.api.app as api_module
import data_manager.api.routes.config as config_module
from data_manager.db.repositories.configuration_repository import (
    ConfigurationRepository,
)
from data_manager.services import strategy_stats_source as src

NOW = datetime(2026, 12, 31, tzinfo=UTC)
APPLICATION = "/api/v1/config/application"
STATS_SOURCE = "/api/v1/config/strategy-stats-source"
ROLLBACK = "/api/v1/config/rollback/application"
STORED = {
    "parameters": {
        "enabled_strategies": ["ema_slope_reversal_sell"],
        "symbols": ["BTCUSDT"],
        "candle_periods": ["15m"],
        src.CONFIG_KEY: src.GROUND_TRUTH,
    },
    "version": 7,
    "created_at": NOW,
    "updated_at": NOW,
}
UPDATE = {
    "enabled_strategies": ["rsi_extreme_reversal"],
    "symbols": ["ETHUSDT"],
    "candle_periods": ["5m"],
    "changed_by": "tester",
}
WRITES = [
    pytest.param(
        "PUT",
        STATS_SOURCE,
        {"source": "netting", "changed_by": "tester", "decision_ref": "link"},
        503,
        id="stats-source-switch",
    ),
    pytest.param("POST", APPLICATION, UPDATE, 503, id="update"),
    pytest.param(
        "POST",
        ROLLBACK,
        {"changed_by": "tester", "target_version": 6},
        503,
        id="rollback",
    ),
]


@pytest.fixture
def mongo():
    mongodb = MagicMock()
    mongodb.is_connected = True
    mongodb.db.app_config.find_one = AsyncMock(
        side_effect=lambda *_: {**STORED, "_id": "1"}
    )
    mongodb.db.app_config.replace_one = AsyncMock()
    mongodb.db.app_config_audit.find_one = AsyncMock(
        return_value={"version": 6, "new_parameters": {"symbols": ["BNBUSDT"]}}
    )
    mongodb.db.app_config_audit.insert_one = AsyncMock()
    mongodb.db.__getitem__.side_effect = lambda name: getattr(mongodb.db, name)
    return mongodb


@pytest.fixture
def db(mongo):
    manager = MagicMock()
    manager.configuration = ConfigurationRepository(
        mysql_adapter=None, mongodb_adapter=mongo
    )
    return manager


@pytest.fixture
def http(db):
    app = api_module.create_app()
    api_module.db_manager = db
    config_module.db_manager = db
    src.reset_state()
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        api_module.db_manager = None
        config_module.db_manager = None
        src.reset_state()


def _fail_read(mongo):
    mongo.db.app_config.find_one = AsyncMock(side_effect=TimeoutError("host-a:27017"))


def _disconnect(mongo):
    mongo.is_connected = False


FAILURES = [
    pytest.param(_fail_read, id="find_one-raises"),
    pytest.param(_disconnect, id="not-connected"),
]


@pytest.mark.parametrize(("method", "url", "body", "status"), WRITES)
def test_a_write_after_a_failed_read_changes_nothing(
    http, mongo, method, url, body, status
):
    _fail_read(mongo)
    response = http.request(method, url, json=body)
    mongo.db.app_config.find_one.assert_awaited()
    mongo.db.app_config.replace_one.assert_not_awaited()
    mongo.db.app_config_audit.insert_one.assert_not_awaited()
    assert response.status_code == status


@pytest.mark.parametrize("fail", FAILURES)
@pytest.mark.parametrize("url", [APPLICATION, STATS_SOURCE])
def test_get_answers_503_when_the_config_cannot_be_read(http, mongo, fail, url):
    fail(mongo)
    response = http.get(url)
    assert response.status_code == 503
    assert "host-a" not in response.text


def test_get_answers_version_0_for_an_empty_store(http, mongo):
    mongo.db.app_config.find_one = AsyncMock(return_value=None)
    response = http.get(APPLICATION)
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["version"], data["enabled_strategies"]) == (0, [])


def test_the_first_write_to_an_empty_store_creates_version_1(http, mongo):
    mongo.db.app_config.find_one = AsyncMock(return_value=None)
    response = http.post(APPLICATION, json=UPDATE)
    assert response.status_code == 200
    assert response.json()["data"]["version"] == 1
    mongo.db.app_config.replace_one.assert_awaited_once()
    audit = mongo.db.app_config_audit.insert_one.await_args.args[0]
    assert (audit["action"], audit["version"]) == ("CREATE", 1)
    assert audit["old_parameters"] is None


def test_an_update_after_a_good_read_keeps_the_stats_source(http, mongo):
    response = http.post(APPLICATION, json=UPDATE)
    assert response.status_code == 200
    written = mongo.db.app_config.replace_one.await_args.args[1]
    assert written["version"] == 8
    assert written["parameters"][src.CONFIG_KEY] == src.GROUND_TRUTH


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", FAILURES)
async def test_get_source_keeps_the_last_read_value_after_a_failed_read(
    db, mongo, fail
):
    src.reset_state()
    try:
        assert await src.get_source(db) == src.GROUND_TRUTH
        fail(mongo)
        src.reset_cache()
        assert await src.get_source(db) == src.GROUND_TRUTH
    finally:
        src.reset_state()
