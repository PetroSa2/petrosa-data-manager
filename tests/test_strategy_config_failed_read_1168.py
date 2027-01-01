"""A failed strategy-config read is never taken as nothing stored (petrosa-data-manager#1168).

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
CONFIG = "/api/v1/config/strategies/s1"
ROLLBACK = "/api/v1/config/rollback/strategies/s1"
STATS_SOURCE = "/api/v1/config/strategy-stats-source"
STORED = {"parameters": {"a": 1}, "version": 7, "created_at": NOW, "updated_at": NOW}
UPDATE = {"parameters": {"a": 2}, "changed_by": "tester"}
COLLECTIONS = (
    "app_config",
    "app_config_audit",
    "strategy_configs",
    "strategy_configs_global",
    "strategy_configs_symbol",
    "strategy_config_audit",
)
SCOPES = [
    pytest.param("", "strategy_configs_global", id="global"),
    pytest.param("?symbol=BTCUSDT", "strategy_configs_symbol", id="symbol"),
    pytest.param(
        "?symbol=BTCUSDT&side=LONG", "strategy_configs_symbol", id="symbol-and-side"
    ),
]


@pytest.fixture
def mongo():
    mongodb = MagicMock()
    mongodb.is_connected = True
    for name in COLLECTIONS:
        collection = getattr(mongodb.db, name)
        collection.find_one = AsyncMock(return_value=None)
        collection.replace_one = AsyncMock()
        collection.insert_one = AsyncMock()
    mongodb.db.strategy_config_audit.find_one.return_value = {
        "version": 6,
        "new_parameters": {"a": 0},
    }
    mongodb.db.__getitem__.side_effect = lambda name: getattr(mongodb.db, name)
    return mongodb


@pytest.fixture
def http(mongo):
    manager = MagicMock()
    manager.configuration = ConfigurationRepository(
        mysql_adapter=None, mongodb_adapter=mongo
    )
    app = api_module.create_app()
    api_module.db_manager = manager
    config_module.db_manager = manager
    src.reset_state()
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        api_module.db_manager = None
        config_module.db_manager = None
        src.reset_state()


def _assert_nothing_written(mongo):
    for name in COLLECTIONS:
        getattr(mongo.db, name).replace_one.assert_not_awaited()
        getattr(mongo.db, name).insert_one.assert_not_awaited()


@pytest.mark.parametrize("failing", ["split", "legacy"])
@pytest.mark.parametrize(("query", "collection"), SCOPES)
@pytest.mark.parametrize(
    ("url", "body", "status"),
    [
        pytest.param(CONFIG, UPDATE, 500, id="update"),
        pytest.param(
            ROLLBACK, {"changed_by": "tester", "target_version": 6}, 400, id="rollback"
        ),
    ],
)
def test_a_write_after_a_failed_read_changes_nothing(
    http, mongo, url, body, status, query, collection, failing
):
    name = collection if failing == "split" else "strategy_configs"
    read = getattr(mongo.db, name).find_one
    read.side_effect = TimeoutError("host-a:27017")
    response = http.post(url + query, json=body)
    read.assert_awaited()
    _assert_nothing_written(mongo)
    assert response.status_code == status


@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize(("query", "collection"), SCOPES)
def test_get_answers_503_when_the_config_cannot_be_read(
    http, mongo, query, collection, connected
):
    mongo.is_connected = connected
    getattr(mongo.db, collection).find_one.side_effect = TimeoutError("host-a:27017")
    response = http.get(CONFIG + query)
    assert response.status_code == 503
    assert "host-a" not in response.text


def test_get_answers_version_0_when_nothing_is_stored(http):
    response = http.get(CONFIG)
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["version"], data["parameters"], data["source"]) == (0, {}, "none")


@pytest.mark.parametrize(("query", "collection"), SCOPES)
def test_the_first_write_creates_version_1(http, mongo, query, collection):
    response = http.post(CONFIG + query, json=UPDATE)
    assert response.status_code == 200
    assert response.json()["data"]["version"] == 1
    getattr(mongo.db, collection).replace_one.assert_awaited_once()
    audit = mongo.db.strategy_config_audit.insert_one.await_args.args[0]
    assert (audit["action"], audit["version"]) == ("CREATE", 1)
    assert audit["old_parameters"] is None


@pytest.mark.parametrize(("query", "collection"), SCOPES)
def test_an_update_after_a_good_read_raises_the_version(http, mongo, query, collection):
    getattr(mongo.db, collection).find_one.return_value = dict(STORED)
    response = http.post(CONFIG + query, json=UPDATE)
    assert response.status_code == 200
    assert response.json()["data"]["version"] == 8
    audit = mongo.db.strategy_config_audit.insert_one.await_args.args[0]
    assert (audit["action"], audit["old_parameters"]) == ("UPDATE", {"a": 1})


def test_the_stats_switch_stops_when_only_its_first_read_fails(http, mongo):
    stored = {**STORED, "parameters": {"enabled_strategies": ["s1"]}}
    mongo.db.app_config.find_one.side_effect = [TimeoutError("host-a:27017"), stored]
    response = http.put(
        STATS_SOURCE,
        json={"source": "netting", "changed_by": "tester", "decision_ref": "link"},
    )
    _assert_nothing_written(mongo)
    assert response.status_code == 503
