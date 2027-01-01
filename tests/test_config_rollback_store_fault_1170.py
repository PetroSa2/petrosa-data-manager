"""A rollback tells a fault of the store apart from a bad request (petrosa-data-manager#1170).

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
FAULT = TimeoutError("host-a:27017: timed out")
STORES = ("app_config", "strategy_configs_global", "strategy_configs_symbol")
AUDITS = ("app_config_audit", "strategy_config_audit")
SCOPES = [
    pytest.param("strategies/s1", "strategy_configs_global", id="global"),
    pytest.param(
        "strategies/s1?symbol=BTCUSDT", "strategy_configs_symbol", id="symbol"
    ),
    pytest.param(
        "strategies/s1?symbol=BTCUSDT&side=LONG", "strategy_configs_symbol", id="side"
    ),
]
ROUTES = pytest.mark.parametrize(
    ("path", "store"),
    [pytest.param("application", "app_config", id="application"), *SCOPES],
)
TARGETS = pytest.mark.parametrize("target", [6, None], ids=["by-version", "previous"])


@pytest.fixture
def mongo():
    """Version 7 is stored and version 6 is in the audit trail."""
    mongodb = MagicMock()
    mongodb.is_connected = True
    mongodb.db.__getitem__.side_effect = lambda name: getattr(mongodb.db, name)
    mongodb.db.strategy_configs.find_one = AsyncMock(return_value=None)
    for name in STORES:
        store = getattr(mongodb.db, name)
        stored = {"parameters": {"a": 7}, "version": 7, "created_at": NOW}
        store.find_one = AsyncMock(return_value=stored)
        store.replace_one = AsyncMock()
    for name in AUDITS:
        getattr(mongodb.db, name).insert_one = AsyncMock()
    _set_target(mongodb, {"version": 6, "new_parameters": {"a": 6}})
    return mongodb


def _set_target(mongodb, record=None, error=None):
    for name in AUDITS:
        audit = getattr(mongodb.db, name)
        audit.find_one = AsyncMock(return_value=record, side_effect=error)
        cursor = audit.find.return_value.sort.return_value.skip.return_value
        cursor.limit.return_value.to_list = AsyncMock(
            return_value=[record] if record else [], side_effect=error
        )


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


def _rollback(http, path, target=6):
    return http.post(
        f"/api/v1/config/rollback/{path}",
        json={"changed_by": "tester", "target_version": target},
    )


def _writes(mongo):
    replaced = sum(getattr(mongo.db, name).replace_one.await_count for name in STORES)
    audited = sum(getattr(mongo.db, name).insert_one.await_count for name in AUDITS)
    return replaced, audited


@TARGETS
@ROUTES
def test_a_failed_audit_read_answers_503(http, mongo, caplog, path, store, target):
    _set_target(mongo, error=FAULT)
    response = _rollback(http, path, target)
    assert response.status_code == 503
    assert _writes(mongo) == (0, 0)
    assert "host-a" not in response.text
    assert "host-a" in caplog.text


@ROUTES
def test_no_connection_answers_503(http, mongo, path, store):
    mongo.is_connected = False
    response = _rollback(http, path)
    assert response.status_code == 503
    assert _writes(mongo) == (0, 0)


@ROUTES
def test_a_failed_read_of_the_current_config_answers_503(http, mongo, path, store):
    getattr(mongo.db, store).find_one.side_effect = FAULT
    response = _rollback(http, path)
    assert response.status_code == 503
    assert _writes(mongo) == (0, 0)
    assert "host-a" not in response.text


@ROUTES
def test_a_connection_lost_after_the_audit_read_answers_503(http, mongo, path, store):
    def read_then_drop(*_):
        mongo.is_connected = False
        return {"version": 6, "new_parameters": {"a": 6}}

    for name in AUDITS:
        getattr(mongo.db, name).find_one.side_effect = read_then_drop
    response = _rollback(http, path)
    assert response.status_code == 503
    assert _writes(mongo) == (0, 0)


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(None, id="no-earlier-version"),
        pytest.param({"version": 6, "new_parameters": None}, id="no-parameters"),
        pytest.param({"version": 6, "new_parameters": {}}, id="empty-parameters"),
    ],
)
@TARGETS
@ROUTES
def test_a_rollback_that_cannot_be_met_answers_400(
    http, mongo, path, store, target, record
):
    _set_target(mongo, record)
    response = _rollback(http, path, target)
    assert response.status_code == 400
    assert _writes(mongo) == (0, 0)


@pytest.mark.parametrize("connected", [True, False])
def test_a_side_without_a_symbol_answers_400(http, mongo, connected):
    mongo.is_connected = connected
    response = _rollback(http, "strategies/s1?side=LONG")
    assert response.status_code == 400
    assert _writes(mongo) == (0, 0)


@pytest.mark.parametrize("failing", ["replace_one", "insert_one"])
@ROUTES
def test_a_failed_write_answers_500(http, mongo, caplog, path, store, failing):
    names = STORES if failing == "replace_one" else AUDITS
    for name in names:
        getattr(getattr(mongo.db, name), failing).side_effect = FAULT
    response = _rollback(http, path)
    assert response.status_code == 500
    assert "may have been saved" in response.text
    assert _writes(mongo) == (1, 0 if failing == "replace_one" else 1)
    assert "host-a" not in response.text
    assert "host-a" in caplog.text


@pytest.mark.parametrize("fault", ["read", "connection"])
@pytest.mark.parametrize(("path", "store"), SCOPES)
def test_a_strategy_write_after_a_failed_read_answers_503(
    http, mongo, path, store, fault
):
    if fault == "read":
        getattr(mongo.db, store).find_one.side_effect = FAULT
    else:
        mongo.is_connected = False
    response = http.post(
        f"/api/v1/config/{path}", json={"parameters": {"a": 8}, "changed_by": "tester"}
    )
    assert response.status_code == 503
    assert _writes(mongo) == (0, 0)
    assert "host-a" not in response.text


@pytest.mark.parametrize(("path", "store"), SCOPES)
def test_a_strategy_write_that_fails_answers_500(http, mongo, path, store):
    getattr(mongo.db, store).replace_one.side_effect = FAULT
    response = http.post(
        f"/api/v1/config/{path}", json={"parameters": {"a": 8}, "changed_by": "tester"}
    )
    assert response.status_code == 500
    assert "host-a" not in response.text
