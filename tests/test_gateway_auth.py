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
async def test_first_unverified_request_is_logged_right_after_a_boot(
    monkeypatch, caplog
):
    """The monotonic clock starts near zero on a fresh machine."""
    monkeypatch.setenv("DM_AUTH_MODE", "audit")
    monkeypatch.setattr(gateway_auth, "time", SimpleNamespace(monotonic=lambda: 1.0))
    with caplog.at_level("INFO", logger="data_manager.api.gateway_auth"):
        for _ in range(2):
            await gateway_auth.require_service(_request("/orders/1", "/orders/{id}"))

    assert (
        sum("gateway_auth_unverified" in record.message for record in caplog.records)
        == 1
    )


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


async def _audit_lines(monkeypatch, caplog, headers, client=("10.1.2.3", 40000)):
    monkeypatch.setenv("DM_AUTH_MODE", "audit")
    monkeypatch.setenv("DM_SERVICE_TOKENS", '{"cio":"expected-token"}')
    request = _request("/orders/1", "/orders/{id}")
    request.scope["headers"] = headers
    request.scope["client"] = client
    with caplog.at_level("DEBUG"):
        await gateway_auth.require_service(request)
    return [
        r.getMessage()
        for r in caplog.records
        if "gateway_auth_unverified" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_unverified_audit_line_names_caller_ip_and_user_agent(
    monkeypatch, caplog
):
    lines = await _audit_lines(
        monkeypatch, caplog, [(b"user-agent", b"python-httpx/0.29.0")]
    )
    assert lines == [
        "gateway_auth_unverified service='none' path='/orders/{id}' "
        "client_ip=10.1.2.3 user_agent='python-httpx/0.29.0'"
    ]


@pytest.mark.asyncio
async def test_unverified_audit_line_never_logs_credentials(monkeypatch, caplog):
    lines = await _audit_lines(
        monkeypatch,
        caplog,
        [
            (b"x-petrosa-service", b"cio"),
            (b"authorization", b"Bearer presented-token"),
            (b"x-other", b"other-header-value"),
            (b"user-agent", b"probe/1"),
        ],
    )
    assert len(lines) == 1
    assert "client_ip=10.1.2.3 user_agent='probe/1'" in lines[0]
    for secret in ("presented-token", "expected-token", "Bearer", "other-header-value"):
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_unverified_audit_line_without_client_or_user_agent(monkeypatch, caplog):
    lines = await _audit_lines(monkeypatch, caplog, [], client=None)
    assert len(lines) == 1
    assert lines[0].endswith("client_ip=None user_agent=''")


@pytest.mark.asyncio
async def test_unverified_audit_line_escapes_and_cuts_the_user_agent(
    monkeypatch, caplog
):
    agent = b"a\ngateway_auth_unverified service=forged " + b"x" * 500
    lines = await _audit_lines(monkeypatch, caplog, [(b"user-agent", agent)])
    assert len(lines) == 1
    assert "\n" not in lines[0]
    logged = lines[0].split("user_agent=", 1)[1]
    assert len(logged) <= gateway_auth._USER_AGENT_LOG_MAX + 3


FORGED = "evil\nINFO forged service=cio"


@pytest.mark.asyncio
async def test_unverified_audit_line_escapes_and_cuts_the_service(monkeypatch, caplog):
    """dm#1117: a newline in the service header must not start a second log line."""
    header = (FORGED + "x" * 500).encode()
    lines = await _audit_lines(monkeypatch, caplog, [(b"x-petrosa-service", header)])
    assert len(lines) == 1
    assert len(lines[0].splitlines()) == 1
    assert r"service='evil\nINFO forged service=cio" in lines[0]
    logged = lines[0].split("service=", 1)[1].split(" path=", 1)[0]
    # The two quotes and the escaped newline add three characters.
    assert len(logged) == gateway_auth.CLIENT_VALUE_LOG_MAX + 3


@pytest.mark.asyncio
async def test_unverified_audit_line_escapes_and_cuts_a_raw_path(monkeypatch, caplog):
    """dm#1117: without a route template the logged path is the caller's own text.

    The URL parser drops CR and LF; other line separators reach the log.
    """
    monkeypatch.setenv("DM_AUTH_MODE", "audit")
    with caplog.at_level("DEBUG", logger="data_manager.api.gateway_auth"):
        await gateway_auth.require_service(
            _request("/evil\u2028INFO forged" + "x" * 500)
        )
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1
    assert len(lines[0].splitlines()) == 1
    assert r"path='/evil\u2028INFO forged" in lines[0]
    assert "x" * gateway_auth._PATH_LOG_MAX not in lines[0]
