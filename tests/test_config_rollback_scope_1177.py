"""A strategy rollback picks only a record of the scope it rolls back (petrosa-data-manager#1177).

The real repository runs behind the real routes, over an in-memory store that evaluates the queries.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import bson
import mongomock
import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import data_manager.api.app as api_module
import data_manager.api.routes.config as config_module
from data_manager.db.repositories.configuration_repository import (
    ConfigurationRepository,
)

START = datetime(2026, 12, 1, tzinfo=UTC)
MISSING = object()
GLOBAL = "strategies/s1"
SYMBOL = "strategies/s1?symbol=BTCUSDT"
LONG = "strategies/s1?symbol=BTCUSDT&side=LONG"
SHORT = "strategies/s1?symbol=BTCUSDT&side=SHORT"
TOO_LARGE = 2**63


@pytest.fixture
def db(monkeypatch):
    """The in-memory store takes any integer; the driver cannot encode one above 64 bits."""
    find = mongomock.Collection.find

    def encoded(self, query=None, *args, **kwargs):
        bson.encode(query or {})
        return find(self, query, *args, **kwargs)

    monkeypatch.setattr(mongomock.Collection, "find", encoded)
    return mongomock.MongoClient().d1177


@pytest.fixture
def http(db):
    database = AsyncMongoMockClient(mock_mongo_client=db.client).d1177
    manager = MagicMock()
    manager.configuration = ConfigurationRepository(
        mysql_adapter=None, mongodb_adapter=MagicMock(is_connected=True, db=database)
    )
    app = api_module.create_app()
    api_module.db_manager = manager
    config_module.db_manager = manager
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        api_module.db_manager = None
        config_module.db_manager = None


def _audit(
    db,
    value,
    version,
    symbol=None,
    side=None,
    strategy="s1",
    name="strategy_config_audit",
):
    """Add one record, each a minute newer than the one before. MISSING leaves the field out."""
    record = {
        "strategy_id": strategy,
        "symbol": symbol,
        "side": side,
        "version": version,
        "new_parameters": {"a": value},
        "changed_at": START + timedelta(minutes=db[name].count_documents({})),
    }
    db[name].insert_one({k: v for k, v in record.items() if v is not MISSING})


def _save(http, path, value):
    response = http.post(
        f"/api/v1/config/{path}",
        json={"parameters": {"a": value}, "changed_by": "tester"},
    )
    assert response.status_code == 200, response.text


def _rollback(http, path, target=None):
    return http.post(
        f"/api/v1/config/rollback/{path}",
        json={"changed_by": "tester", "target_version": target},
    )


def _stored(db):
    return {name: list(db[name].find()) for name in db.list_collection_names()}


def _saved(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]["parameters"]


def _refused(http, db, path, target=None):
    """Return the status of a rollback that must write nothing."""
    before = _stored(db)
    response = _rollback(http, path, target)
    assert _stored(db) == before, response.text
    return response.status_code


@pytest.mark.parametrize("position", [0, 1, 2], ids=["before", "between", "after"])
def test_a_global_rollback_skips_a_symbol_record(http, db, position):
    records = [("v1", 1, None), ("v2", 2, None)]
    records.insert(position, ("btc", 1, "BTCUSDT"))
    for value, version, symbol in records:
        _audit(db, value, version, symbol)
    assert _saved(_rollback(http, GLOBAL)) == {"a": "v1"}


def test_a_global_rollback_by_version_skips_a_symbol_record_stored_first(http, db):
    _audit(db, "btc", 1, "BTCUSDT")
    _audit(db, "v1", 1)
    _audit(db, "v2", 2)
    assert _saved(_rollback(http, GLOBAL, 1)) == {"a": "v1"}


@pytest.mark.parametrize("target", [1, None], ids=["by-version", "previous"])
@pytest.mark.parametrize(
    ("path", "expected"),
    [(GLOBAL, "global-1"), (SYMBOL, "btc-1"), (LONG, "long-1"), (SHORT, "short-1")],
    ids=["global", "symbol", "long", "short"],
)
def test_each_scope_gets_its_own_record_back(http, db, path, expected, target):
    """Saved through the routes, so what an update stores is what a rollback finds."""
    for version in (1, 2):
        _save(http, SHORT, f"short-{version}")
        _save(http, LONG, f"long-{version}")
        _save(http, SYMBOL, f"btc-{version}")
        _save(http, GLOBAL, f"global-{version}")
    assert _saved(_rollback(http, path, target)) == {"a": expected}


@pytest.mark.parametrize("target", [1, None], ids=["by-version", "previous"])
@pytest.mark.parametrize(
    "path", [GLOBAL, SYMBOL, LONG, f"{SYMBOL}&side=", "strategies/s1?symbol="]
)
def test_a_scope_without_a_record_answers_400(http, db, path, target):
    scopes = {
        GLOBAL: (None, None),
        SYMBOL: ("BTCUSDT", None),
        LONG: ("BTCUSDT", "LONG"),
        SHORT: ("BTCUSDT", "SHORT"),
        "other symbol": ("ETHUSDT", None),
    }
    scopes.pop(path, None)
    for version in (1, 2):
        for name, (symbol, side) in scopes.items():
            _audit(db, name, version, symbol, side)
    assert _refused(http, db, path, target) == 400


@pytest.mark.parametrize("path", [GLOBAL, SYMBOL, LONG])
def test_a_scope_with_only_its_current_record_answers_400(http, db, path):
    symbol = None if path == GLOBAL else "BTCUSDT"
    _audit(db, "only", 1, symbol, "LONG" if path == LONG else None)
    _audit(db, "other", 1, "ETHUSDT")
    assert _refused(http, db, path) == 400


@pytest.mark.parametrize("target", [1, None], ids=["by-version", "previous"])
@pytest.mark.parametrize("absent", [None, MISSING], ids=["null", "missing"])
def test_global_records_are_found_with_null_or_missing_fields(http, db, absent, target):
    _audit(db, "v1", 1, absent, absent)
    _audit(db, "v2", 2, absent, absent)
    assert _saved(_rollback(http, GLOBAL, target)) == {"a": "v1"}


@pytest.mark.parametrize("target", [1, None], ids=["by-version", "previous"])
@pytest.mark.parametrize("path", [SYMBOL, LONG])
def test_a_symbol_record_of_unknown_side_is_not_used(http, db, path, target):
    _audit(db, "unknown-1", 1, "BTCUSDT", MISSING)
    _audit(db, "unknown-2", 2, "BTCUSDT", MISSING)
    assert _refused(http, db, path, target) == 400


def test_another_strategy_is_not_used(http, db):
    _audit(db, "other", 1, strategy="s2")
    _audit(db, "other", 2, strategy="s2")
    assert _refused(http, db, GLOBAL) == 400


@pytest.mark.parametrize("target", [1, 0, None])
def test_the_application_rollback_picks_the_same_record_as_before(http, db, target):
    for version in (1, 2):
        _audit(db, version, version, name="app_config_audit")
        db.app_config_audit.update_one(
            {"version": version}, {"$set": {"new_parameters.max_positions": version}}
        )
    response = _rollback(http, "application", target)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["max_positions"] == 1


@pytest.mark.parametrize("target", [TOO_LARGE, -TOO_LARGE - 1])
@pytest.mark.parametrize("path", ["application", GLOBAL, SYMBOL, LONG])
def test_a_version_the_store_cannot_hold_is_a_bad_request(http, db, path, target):
    _audit(db, "v1", 1)
    assert _refused(http, db, path, target) in (400, 422)


def test_the_largest_version_the_store_can_hold_is_looked_up(http, db):
    _audit(db, "v1", TOO_LARGE - 1)
    assert _saved(_rollback(http, GLOBAL, TOO_LARGE - 1)) == {"a": "v1"}


@pytest.mark.parametrize(
    ("path", "override"), [(GLOBAL, False), (SYMBOL, True), (LONG, True)]
)
def test_the_strategy_answers_carry_time_and_override(http, db, path, override):
    _save(http, path, 1)
    _save(http, path, 2)
    answers = [http.get(f"/api/v1/config/{path}"), _rollback(http, path)]
    for response in answers:
        data = response.json()["data"]
        assert data["is_override"] is override
        assert datetime.fromisoformat(data["updated_at"])
        assert datetime.fromisoformat(data["created_at"])


def test_the_application_answers_carry_the_time(http, db):
    for version in (1, 2):
        _audit(db, version, version, name="app_config_audit")
    for response in (
        _rollback(http, "application"),
        http.get("/api/v1/config/application"),
    ):
        data = response.json()["data"]
        assert data["source"] == "mongodb"
        assert datetime.fromisoformat(data["updated_at"])
