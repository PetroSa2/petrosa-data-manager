"""Gateway authentication and CORS contract tests."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import data_manager.api.app as api_module
import data_manager.api.gateway_auth as gateway_auth
from data_manager.api.gateway_auth import _settings


def _request(path: str, route_template: str | None = None) -> Request:
    scope = {
        "type": "http",
        "path": path,
        "headers": [(b"x-petrosa-service", b"unverified")],
        "query_string": b"",
        "server": ("testserver", 80),
        "scheme": "http",
        "client": ("testclient", 123),
        "root_path": "",
    }
    if route_template is not None:
        scope["route"] = SimpleNamespace(path=route_template)
    return Request(scope)


@pytest.fixture(autouse=True)
def clear_gateway_auth_state():
    gateway_auth._settings.cache_clear()
    gateway_auth._AUDIT_LOGGED.clear()
    yield
    gateway_auth._settings.cache_clear()
    gateway_auth._AUDIT_LOGGED.clear()


def test_enforce_requires_and_accepts_service_token(monkeypatch):
    monkeypatch.setenv("DM_AUTH_MODE", "enforce")
    monkeypatch.setenv("DM_SERVICE_TOKENS", '{"test-service":"secret"}')
    _settings.cache_clear()
    client = TestClient(api_module.create_app())

    assert client.get("/").status_code == 401
    assert (
        client.get(
            "/",
            headers={
                "X-Petrosa-Service": "test-service",
                "Authorization": "Bearer wrong",
            },
        ).status_code
        == 401
    )
    response = client.get(
        "/",
        headers={
            "X-Petrosa-Service": "test-service",
            "Authorization": "Bearer secret",
        },
    )
    assert response.status_code == 200
    assert client.get("/health/liveness").status_code == 200


def test_cors_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("DM_CORS_ORIGINS", raising=False)
    monkeypatch.setenv("DM_AUTH_MODE", "off")
    _settings.cache_clear()
    response = TestClient(api_module.create_app()).get(
        "/", headers={"Origin": "http://x"}
    )

    assert "access-control-allow-origin" not in response.headers


@pytest.mark.asyncio
async def test_unverified_requests_dedupe_by_route_template(monkeypatch, caplog):
    monkeypatch.setenv("DM_AUTH_MODE", "audit")
    with caplog.at_level("DEBUG", logger="data_manager.api.gateway_auth"):
        for index in range(100):
            await gateway_auth.require_service(
                _request(f"/positions/{index}", "/positions/{position_id}")
            )

    assert (
        sum("gateway_auth_unverified" in record.message for record in caplog.records)
        == 1
    )


@pytest.mark.asyncio
async def test_unverified_requests_log_different_route_templates_separately(
    monkeypatch, caplog
):
    monkeypatch.setenv("DM_AUTH_MODE", "audit")
    with caplog.at_level("DEBUG", logger="data_manager.api.gateway_auth"):
        await gateway_auth.require_service(_request("/positions/1", "/positions/{id}"))
        await gateway_auth.require_service(_request("/orders/1", "/orders/{id}"))

    assert (
        sum("gateway_auth_unverified" in record.message for record in caplog.records)
        == 2
    )


@pytest.mark.asyncio
async def test_unmatched_route_audit_cache_is_bounded(monkeypatch):
    monkeypatch.setenv("DM_AUTH_MODE", "audit")
    for index in range(gateway_auth._AUDIT_LOGGED_MAX + 100):
        await gateway_auth.require_service(_request(f"/unmatched/{index}"))

    assert len(gateway_auth._AUDIT_LOGGED) == gateway_auth._AUDIT_LOGGED_MAX


def _auth_count(service: str, result: str) -> float:
    return gateway_auth.GATEWAY_AUTH_REQUESTS.labels(service, result)._value.get()


def _auth_client(monkeypatch, mode: str) -> TestClient:
    monkeypatch.setenv("DM_AUTH_MODE", mode)
    monkeypatch.setenv("DM_SERVICE_TOKENS", '{"cio":"secret"}')
    _settings.cache_clear()
    return TestClient(api_module.create_app())


@pytest.mark.parametrize("mode", ["audit", "enforce"])
def test_auth_counter_counts_once_per_typed_request(monkeypatch, mode):
    client = _auth_client(monkeypatch, mode)
    good = {"X-Petrosa-Service": "cio", "Authorization": "Bearer secret"}
    bad = {"X-Petrosa-Service": "cio", "Authorization": "Bearer nope"}
    v0, u0 = _auth_count("cio", "verified"), _auth_count("cio", "unverified")

    client.get("/", headers=good)
    assert _auth_count("cio", "verified") == v0 + 1
    assert _auth_count("cio", "unverified") == u0
    client.get("/", headers=bad)
    assert _auth_count("cio", "verified") == v0 + 1
    assert _auth_count("cio", "unverified") == u0 + 1


def test_auth_counter_skips_health_and_auth_off(monkeypatch):
    client = _auth_client(monkeypatch, "enforce")
    before = (_auth_count("none", "unverified"), _auth_count("none", "verified"))
    client.get("/health/liveness")
    assert (
        _auth_count("none", "unverified"),
        _auth_count("none", "verified"),
    ) == before
    client = _auth_client(monkeypatch, "off")
    client.get("/")
    assert (
        _auth_count("none", "unverified"),
        _auth_count("none", "verified"),
    ) == before


def test_auth_counter_label_is_bounded(monkeypatch):
    client = _auth_client(monkeypatch, "audit")
    u0 = _auth_count("unknown", "unverified")
    a0 = _auth_count("cio", "unverified")
    client.get("/", headers={"X-Petrosa-Service": "evil-random-name"})
    client.get("/", headers={"X-Petrosa-Service": "petrosa-cio"})
    assert _auth_count("unknown", "unverified") == u0 + 1
    assert _auth_count("cio", "unverified") == a0 + 1


@pytest.mark.asyncio
async def test_unverified_audit_line_is_visible_at_info(monkeypatch, caplog):
    monkeypatch.setenv("DM_AUTH_MODE", "audit")
    with caplog.at_level("INFO", logger="data_manager.api.gateway_auth"):
        await gateway_auth.require_service(_request("/orders/1", "/orders/{id}"))

    assert any("gateway_auth_unverified" in r.message for r in caplog.records)
