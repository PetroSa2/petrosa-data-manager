"""A saved config rollback answers success with the version it stored (petrosa-data-manager#1169).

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

NOW = datetime(2026, 12, 31, tzinfo=UTC)
OLD = {
    "application": {"symbols": ["BNBUSDT"], "max_positions": 3},
    "strategy": {"stop_loss_pct": 2.5},
}
CURRENT = {
    "application": {"symbols": ["BTCUSDT"], "max_positions": 9},
    "strategy": {"stop_loss_pct": 4.0},
}
APPLICATION = pytest.param(
    "application", "application", "", "app_config", id="application"
)
STRATEGY = [
    pytest.param("strategy", "strategies/s1", query, collection, id=f"strategy-{name}")
    for name, query, collection in (
        ("global", "", "strategy_configs_global"),
        ("symbol", "?symbol=BTCUSDT", "strategy_configs_symbol"),
        ("side", "?symbol=BTCUSDT&side=LONG", "strategy_configs_symbol"),
    )
]
ROUTES = pytest.mark.parametrize(
    ("kind", "path", "query", "collection"), [APPLICATION, *STRATEGY]
)
TARGETS = pytest.mark.parametrize("target", [6, None], ids=["by-version", "previous"])


@pytest.fixture
def mongo():
    """Version 7 is stored, version 6 is in the audit trail, and a write is read back."""
    mongodb = MagicMock()
    mongodb.is_connected = True
    mongodb.db.__getitem__.side_effect = lambda name: getattr(mongodb.db, name)
    mongodb.db.strategy_configs.find_one = AsyncMock(return_value=None)
    for kind, name, audit_name in (
        ("application", "app_config", "app_config_audit"),
        ("strategy", "strategy_configs_global", "strategy_config_audit"),
        ("strategy", "strategy_configs_symbol", "strategy_config_audit"),
    ):
        _add_store(getattr(mongodb.db, name), CURRENT[kind])
        audit = getattr(mongodb.db, audit_name)
        record = {"version": 6, "new_parameters": OLD[kind]}
        audit.find_one = AsyncMock(return_value=record)
        cursor = audit.find.return_value.sort.return_value.skip.return_value
        cursor.limit.return_value.to_list = AsyncMock(return_value=[record])
        audit.insert_one = AsyncMock()
    return mongodb


def _add_store(collection, parameters):
    stored = {
        "_id": "1",
        "parameters": parameters,
        "version": 7,
        "created_at": NOW,
        "updated_at": NOW,
    }

    async def replace(_query, document, upsert):
        stored.clear()
        stored.update(document)
        return MagicMock(matched_count=1)

    collection.find_one = AsyncMock(side_effect=lambda *_: dict(stored))
    collection.replace_one = AsyncMock(side_effect=replace)


@pytest.fixture
def http(mongo):
    manager = MagicMock()
    manager.configuration = ConfigurationRepository(
        mysql_adapter=None, mongodb_adapter=mongo
    )
    app = api_module.create_app()
    api_module.db_manager = manager
    config_module.db_manager = manager
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        api_module.db_manager = None
        config_module.db_manager = None


def _rollback(http, path, query, target=6):
    return http.post(
        f"/api/v1/config/rollback/{path}{query}",
        json={"changed_by": "tester", "target_version": target},
    )


def _audit(mongo, kind):
    return (
        mongo.db.app_config_audit
        if kind == "application"
        else mongo.db.strategy_config_audit
    )


@TARGETS
@ROUTES
def test_a_saved_rollback_answers_the_stored_version_once(
    http, mongo, kind, path, query, collection, target
):
    response = _rollback(http, path, query, target)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"success", "data"}
    assert body["success"] is True
    assert body["data"]["version"] == 8
    assert body["data"]["source"] == "mongodb"
    shown = body["data"] if kind == "application" else body["data"]["parameters"]
    assert OLD[kind].items() <= shown.items()

    getattr(mongo.db, collection).replace_one.assert_awaited_once()
    written = getattr(mongo.db, collection).replace_one.await_args.args[1]
    assert (written["version"], written["parameters"]) == (8, OLD[kind])
    _audit(mongo, kind).insert_one.assert_awaited_once()


@ROUTES
def test_the_answer_is_what_the_get_route_then_shows(
    http, kind, path, query, collection
):
    rolled_back = _rollback(http, path, query)
    assert rolled_back.status_code == 200
    shown = http.get(f"/api/v1/config/{path}{query}")
    assert rolled_back.json() == shown.json()


@pytest.mark.parametrize("later", ["read-fails", "another-version"])
@ROUTES
def test_what_happens_after_the_save_does_not_change_the_answer(
    http, mongo, kind, path, query, collection, later
):
    store = getattr(mongo.db, collection)
    before = {"parameters": CURRENT[kind], "version": 7, "created_at": NOW}
    after = (
        TimeoutError("host-a:27017")
        if later == "read-fails"
        else {"parameters": CURRENT[kind], "version": 9, "created_at": NOW}
    )
    store.find_one = AsyncMock(side_effect=[before, before, after])

    response = _rollback(http, path, query)

    store.replace_one.assert_awaited_once()
    assert response.status_code == 200
    assert response.json()["data"]["version"] == 8


@TARGETS
@ROUTES
def test_a_rollback_without_an_earlier_version_answers_400_and_writes_nothing(
    http, mongo, kind, path, query, collection, target
):
    audit = _audit(mongo, kind)
    audit.find_one.return_value = None
    cursor = audit.find.return_value.sort.return_value.skip.return_value
    cursor.limit.return_value.to_list.return_value = []

    response = _rollback(http, path, query, target)

    assert response.status_code == 400
    getattr(mongo.db, collection).replace_one.assert_not_awaited()
    audit.insert_one.assert_not_awaited()


def test_a_side_without_a_symbol_answers_400_and_writes_nothing(http, mongo):
    response = _rollback(http, "strategies/s1", "?side=LONG")
    assert response.status_code == 400
    mongo.db.strategy_configs_global.replace_one.assert_not_awaited()
    mongo.db.strategy_configs_symbol.replace_one.assert_not_awaited()
