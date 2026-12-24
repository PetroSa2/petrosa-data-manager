"""Generic gateway collection policy tests."""

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from data_manager.api import gateway_auth, gateway_policy
from data_manager.api.app import create_app
from data_manager.api.gateway_policy import (
    DENY_BY_DESIGN,
    authorize_generic,
    check_generic,
)
from data_manager.persistence_registry import REGISTRY


def test_collection_policy_examples():
    assert check_generic("mongodb", "klines_15m", "insert") is True
    assert check_generic("mongodb", "tradeengine_boot_probes", "read") is True
    assert check_generic("mongodb", "tradeengine_boot_probes", "insert") is True
    assert check_generic("mongodb", "tradeengine_boot_probes", "delete") is False
    assert check_generic("mongodb", "app_config", "delete") is False
    assert check_generic("mysql", "klines_m15", "read") is True
    assert check_generic("mysql", "signals", "insert") is False


def test_every_registry_entry_has_policy_decision():
    from data_manager.api.gateway_policy import GENERIC_POLICY

    for collection in REGISTRY:
        assert collection in GENERIC_POLICY["mongodb"] or collection in DENY_BY_DESIGN


def test_the_equity_peak_collection_is_readable_and_upsertable_but_not_deletable():
    assert check_generic("mongodb", "risk_equity_peak", "read") is True
    assert check_generic("mongodb", "risk_equity_peak", "upsert") is True
    assert check_generic("mongodb", "risk_equity_peak", "delete") is False
    assert REGISTRY["risk_equity_peak"].classification == "operational"


def test_strategy_lifecycle_states_preserves_live_evidence_access():
    assert check_generic("mongodb", "strategy_lifecycle_states", "read") is True
    assert check_generic("mongodb", "strategy_lifecycle_states", "upsert") is True
    assert check_generic("mongodb", "strategy_lifecycle_states", "update") is True
    assert check_generic("mongodb", "strategy_lifecycle_states", "insert") is False
    assert check_generic("mongodb", "strategy_lifecycle_states", "delete") is False
    assert REGISTRY["strategy_lifecycle_states"].classification == "transient_only"


def test_cio_gate_decisions_is_denied_to_the_generic_gateway():
    from data_manager.api.gateway_policy import GENERIC_POLICY

    assert "cio_gate_decisions" in REGISTRY
    assert "cio_gate_decisions" not in GENERIC_POLICY["mongodb"]
    assert "cio_gate_decisions" in DENY_BY_DESIGN
    for op in ("read", "insert", "upsert", "update", "delete"):
        assert check_generic("mongodb", "cio_gate_decisions", op) is False


TRADEENGINE_WRITES = [
    ("positions", "insert"),
    ("positions", "update"),
    ("positions", "upsert"),
    ("strategy_positions", "insert"),
    ("strategy_positions", "update"),
    ("exchange_positions", "insert"),
    ("exchange_positions", "update"),
    ("position_contributions", "insert"),
    ("position_contributions", "update"),
]


TRADEENGINE_READS = [
    ("positions", "read"),
    ("strategy_positions", "read"),
    ("position_contributions", "read"),
]


@pytest.fixture(autouse=True)
def _reset_gateway_settings():
    from data_manager.api import gateway_auth

    gateway_auth._settings.cache_clear()
    yield
    gateway_auth._settings.cache_clear()


def _enforce(monkeypatch):
    from types import SimpleNamespace

    from data_manager.api import gateway_auth

    monkeypatch.setenv("DM_AUTH_MODE", "enforce")
    monkeypatch.setenv(
        "DM_SERVICE_TOKENS", '{"tradeengine":"t","tradeengine-qa":"q","cio":"c"}'
    )
    gateway_auth._settings.cache_clear()
    return lambda service: SimpleNamespace(
        state=SimpleNamespace(gateway_service=service, gateway_auth_verified=True)
    )


@pytest.mark.parametrize("service", ["tradeengine", "tradeengine-qa"])
@pytest.mark.parametrize(("collection", "op"), TRADEENGINE_WRITES + TRADEENGINE_READS)
def test_tradeengine_position_writes_pass_under_enforce(
    monkeypatch, service, collection, op
):
    from data_manager.api.gateway_policy import authorize_generic

    request = _enforce(monkeypatch)(service)
    assert authorize_generic(request, "mongodb", collection, op) is None


@pytest.mark.parametrize(("collection", "op"), TRADEENGINE_WRITES + TRADEENGINE_READS)
def test_other_service_position_writes_stay_denied_under_enforce(
    monkeypatch, collection, op
):
    from data_manager.api.gateway_policy import authorize_generic

    request = _enforce(monkeypatch)("cio")
    with pytest.raises(HTTPException) as exc:
        authorize_generic(request, "mongodb", collection, op)
    assert exc.value.status_code == 403


@pytest.mark.parametrize(
    ("collection", "op"),
    [
        ("positions", "delete"),
        ("strategy_positions", "upsert"),
        ("exchange_positions", "delete"),
        ("position_contributions", "upsert"),
        ("exchange_positions", "read"),
        ("leverage_status", "read"),
        ("leverage_status", "upsert"),
        ("daily_pnl", "update"),
        ("cio_gate_decisions", "insert"),
    ],
)
def test_unlisted_tradeengine_writes_stay_denied_under_enforce(
    monkeypatch, collection, op
):
    from data_manager.api.gateway_policy import authorize_generic

    request = _enforce(monkeypatch)("tradeengine")
    with pytest.raises(HTTPException) as exc:
        authorize_generic(request, "mongodb", collection, op)
    assert exc.value.status_code == 403


def test_service_scope_does_not_apply_to_mysql_or_no_service():
    assert check_generic("mysql", "positions", "update", "tradeengine") is False
    assert check_generic("mongodb", "positions", "insert") is False
    assert check_generic("mongodb", "positions", "insert", "tradeengine") is True


_FORGED = "evil\nINFO forged service=cio" + "x" * 500


@pytest.mark.parametrize(
    ("database", "op", "event"),
    [
        ("mongodb", "delete", "gateway_policy_denied"),
        ("mysql", "insert", "generic_mysql_write_rejected"),
    ],
)
def test_denied_lines_escape_and_cut_client_values(
    monkeypatch, caplog, database, op, event
):
    """dm#1117: a newline in a collection name must not start a second log line."""
    monkeypatch.setenv("DM_AUTH_MODE", "enforce")
    monkeypatch.setattr(gateway_policy.constants, "GENERIC_MYSQL_WRITES_ENABLED", False)
    gateway_auth._settings.cache_clear()
    request = Request({"type": "http", "headers": []})
    with caplog.at_level("WARNING", logger="data_manager.api.gateway_policy"):
        with pytest.raises(HTTPException) as denied:
            authorize_generic(request, database, _FORGED, op)
    assert denied.value.status_code == 403
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1
    assert lines[0].startswith(event)
    assert len(lines[0].splitlines()) == 1
    assert r"collection='evil\nINFO forged service=cio" in lines[0]
    assert "x" * gateway_auth.CLIENT_VALUE_LOG_MAX not in lines[0]


def test_an_encoded_newline_in_the_url_stays_on_one_log_line(monkeypatch, caplog):
    monkeypatch.setenv("DM_AUTH_MODE", "enforce")
    monkeypatch.setenv("DM_SERVICE_TOKENS", '{"cio":"secret"}')
    gateway_auth._settings.cache_clear()
    client = TestClient(create_app())
    with caplog.at_level("WARNING", logger="data_manager.api.gateway_policy"):
        response = client.get(
            "/api/v1/mongodb/evil%0AINFO%20forged",
            headers={"X-Petrosa-Service": "cio", "Authorization": "Bearer secret"},
        )
    assert response.status_code == 403
    lines = [
        r.getMessage()
        for r in caplog.records
        if "gateway_policy_denied" in r.getMessage()
    ]
    assert len(lines) == 1
    assert len(lines[0].splitlines()) == 1
