import asyncio
import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from time import perf_counter
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import data_manager.api.routes.analysis as analysis
from data_manager.api.routes import leases
from data_manager.db.repositories.lease_repository import LeaseRepository


class FakeRepository:
    async def acquire(self, name, owner, ttl):
        return {
            "acquired": True,
            "name": name,
            "owner": owner,
            "expires_at": datetime.now(UTC) + timedelta(seconds=ttl),
            "fencing_token": 1,
        }

    async def renew(self, name, owner, ttl, fencing_token=None):
        return None

    async def release(self, name, owner):
        return True

    async def get(self, name):
        return None


@pytest.fixture(autouse=True)
def fake_repo(monkeypatch):
    monkeypatch.setattr(leases, "_repo", lambda: FakeRepository())


def test_lease_repository_prefers_isolated_database():
    isolated = {"service_leases": object()}
    shared = {"service_leases": object()}
    repository = LeaseRepository(SimpleNamespace(lease_db=isolated, db=shared))

    assert repository._collection() is isolated["service_leases"]


@pytest.mark.asyncio
async def test_acquire_returns_fencing_token():
    result = await leases.acquire(
        "leader:data-manager", leases.LeaseRequest(owner="pod-a", ttl_seconds=30)
    )
    assert result["acquired"] is True
    assert result["fencing_token"] == 1


@pytest.mark.asyncio
async def test_bad_name_and_renew_loss_are_rejected():
    with pytest.raises(HTTPException) as bad_name:
        await leases.acquire(
            "bad/name", leases.LeaseRequest(owner="pod-a", ttl_seconds=30)
        )
    assert bad_name.value.status_code == 422
    with pytest.raises(HTTPException) as lost:
        await leases.renew(
            "leader:data-manager",
            leases.LeaseRequest(owner="pod-b", ttl_seconds=30, fencing_token=1),
        )
    assert lost.value.status_code == 409
    assert any(
        record["lease_error_class"] == "renew_failed"
        for record in leases._lease_diagnostics
    )


@pytest.mark.asyncio
async def test_release_and_unknown_get():
    assert await leases.release(
        "leader:data-manager", leases.ReleaseRequest(owner="pod-a")
    ) == {"released": True}
    with pytest.raises(HTTPException) as missing:
        await leases.get("leader:data-manager")
    assert missing.value.status_code == 404


@pytest.mark.asyncio
async def test_lease_timing_logs_queue_wait_and_handler_time(caplog):
    request = SimpleNamespace(state=SimpleNamespace(received_at=perf_counter() - 0.01))
    with caplog.at_level(logging.INFO, logger=leases.__name__):

        async def action():
            return "lease"

        result = await leases._run(request, "get", action)

    assert result == "lease"
    timing = json.loads(
        next(
            record.message
            for record in caplog.records
            if record.name == leases.__name__ and "event" in record.message
        )
    )
    assert timing["event"] == "lease_timing"
    assert timing["lease_op"] == "get"
    assert timing["lease_queue_wait_ms"] >= 5
    assert timing["lease_handler_ms"] >= 0
    assert timing["lease_mongo_wait_ms"] >= 0
    assert timing["lease_outcome"] == "success"
    assert timing["lease_error_class"] == "success"
    assert "lease_mongo_readiness" in timing
    assert "lease_mysql_backend" in timing
    assert "lease_event_loop_state" in timing


@pytest.mark.asyncio
async def test_timed_out_lease_logs_bounded_backend_diagnostics(caplog):
    request = SimpleNamespace(state=SimpleNamespace(received_at=perf_counter()))

    async def action():
        raise TimeoutError("backend timeout")

    with (
        caplog.at_level(logging.INFO, logger=leases.__name__),
        pytest.raises(HTTPException),
    ):
        await leases._run(request, "renew", action)

    timing = json.loads(
        next(
            record.message
            for record in caplog.records
            if record.name == leases.__name__ and "event" in record.message
        )
    )
    assert timing["lease_op"] == "renew"
    assert timing["lease_queue_wait_ms"] >= 0
    assert timing["lease_handler_ms"] >= 0
    assert timing["lease_mongo_wait_ms"] >= 0
    assert timing["lease_outcome"] == "error"
    assert timing["lease_error_category"] == "timeout"
    assert timing["lease_error_class"] == "TimeoutError"
    assert timing["lease_mongo_readiness"] == "failed"


@pytest.mark.asyncio
async def test_unready_backend_logs_readiness_stall(caplog):
    request = SimpleNamespace(state=SimpleNamespace(received_at=perf_counter()))

    async def action():
        raise RuntimeError("MongoDB unavailable")

    with (
        caplog.at_level(logging.INFO, logger=leases.__name__),
        pytest.raises(HTTPException),
    ):
        await leases._run(request, "get", action)

    timing = json.loads(
        next(
            record.message
            for record in caplog.records
            if record.name == leases.__name__ and "event" in record.message
        )
    )
    assert timing["lease_outcome"] == "error"
    assert timing["lease_error_category"] == "readiness_failure"
    assert timing["lease_error_class"] == "RuntimeError"
    assert timing["lease_mongo_readiness"] == "failed"


@pytest.mark.asyncio
async def test_backend_failure_is_queryable(caplog):
    request = SimpleNamespace(state=SimpleNamespace(received_at=perf_counter()))

    async def action():
        raise ValueError("backend rejected request")

    with (
        caplog.at_level(logging.INFO, logger=leases.__name__),
        pytest.raises(HTTPException),
    ):
        await leases._run(request, "release", action)

    timing = json.loads(
        next(
            record.message
            for record in caplog.records
            if record.name == leases.__name__ and "event" in record.message
        )
    )
    assert timing["lease_error_category"] == "backend_failure"
    assert timing["lease_error_class"] == "ValueError"
    assert timing["lease_error_message"] == "backend rejected request"
    assert "ValueError: backend rejected request" in timing["lease_error_traceback"]
    assert timing["lease_collection"] == "service_leases"
    assert timing["lease_database"] == "unknown"
    assert timing["lease_mysql_backend"] in {"unknown", "healthy", "unavailable"}


@pytest.mark.asyncio
async def test_backend_failure_logs_exception_context(caplog, monkeypatch):
    request = SimpleNamespace(state=SimpleNamespace(received_at=perf_counter()))
    monkeypatch.setattr(
        leases.api_module,
        "db_manager",
        SimpleNamespace(
            mongodb_adapter=SimpleNamespace(db_name="petrosa_data_manager")
        ),
    )

    async def action():
        raise ValueError("invalid lease write")

    with (
        caplog.at_level(logging.ERROR, logger=leases.__name__),
        pytest.raises(HTTPException) as raised,
    ):
        await leases._run(request, "acquire", action)

    assert raised.value.status_code == 503
    failure = next(
        record for record in caplog.records if record.levelno == logging.ERROR
    )
    assert failure.exc_info[0] is ValueError
    assert failure.lease_collection == "service_leases"
    assert failure.lease_database == "petrosa_data_manager"


@pytest.mark.asyncio
async def test_lease_diagnostics_query_returns_bounded_summary(caplog):
    leases._lease_diagnostics.clear()
    request = SimpleNamespace(state=SimpleNamespace(received_at=perf_counter()))

    async def action():
        return "lease"

    with caplog.at_level(logging.INFO, logger=leases.__name__):
        await leases._run(request, "get", action)
    result = await leases.diagnostics(operation="get", outcome="success")

    assert result["count"] == 1
    summary = next(iter(result["summary"].values()))
    assert summary["queue_wait_ms"]["count"] == 1
    assert summary["handler_ms"]["p95"] >= 0

    with pytest.raises(HTTPException) as invalid:
        await leases.diagnostics(
            since=datetime.now(UTC), until=datetime.now(UTC) - timedelta(seconds=1)
        )
    assert invalid.value.status_code == 422


@pytest.mark.asyncio
async def test_lease_get_and_renew_are_not_blocked_by_heavy_analytics(monkeypatch):
    lease = {
        "owner": "pod-a",
        "expires_at": datetime.now(UTC) + timedelta(seconds=30),
        "fencing_token": 7,
    }

    class ResponsiveRepository:
        async def get(self, _name):
            return lease

        async def renew(self, _name, _owner, _ttl, _token=None):
            return lease

    monkeypatch.setattr(leases, "_repo", lambda: ResponsiveRepository())
    workers = analysis._ANALYTICS_EXECUTOR_WORKERS
    barrier = threading.Barrier(workers + 1)
    release = threading.Event()
    thread_names = []

    def long_analytics_job():
        thread_names.append(threading.current_thread().name)
        barrier.wait(timeout=2)
        release.wait(timeout=2)

    futures = [
        asyncio.create_task(analysis._run_heavy(long_analytics_job))
        for _ in range(workers)
    ]
    await asyncio.to_thread(barrier.wait, 1)
    try:
        assert all(name.startswith("data-manager-analytics") for name in thread_names)
        started = perf_counter()
        result = await asyncio.gather(
            leases.get("leader:data-manager"),
            leases.renew(
                "leader:data-manager",
                leases.LeaseRequest(owner="pod-a", ttl_seconds=30, fencing_token=1),
            ),
        )
        assert perf_counter() - started < 1
        assert result[0]["owner"] == "pod-a"
        assert result[1]["renewed"] is True
    finally:
        release.set()
        await asyncio.gather(*futures)


@pytest.mark.asyncio
async def test_failed_renew_does_not_issue_compensating_get(monkeypatch):
    calls = {"renew": 0, "get": 0}

    class Repository:
        async def renew(self, *_args):
            calls["renew"] += 1
            return None

        async def get(self, _name):
            calls["get"] += 1
            return {"owner": "other"}

    monkeypatch.setattr(leases, "_repo", lambda: Repository())
    with pytest.raises(HTTPException) as raised:
        await leases.renew(
            "leader:data-manager",
            leases.LeaseRequest(owner="pod-a", ttl_seconds=30, fencing_token=1),
        )

    assert raised.value.status_code == 409
    assert calls == {"renew": 1, "get": 0}


@pytest.mark.asyncio
async def test_concurrent_lease_gets_share_backend_read(monkeypatch):
    calls = 0
    lease = {
        "owner": "pod-a",
        "expires_at": datetime.now(UTC) + timedelta(seconds=30),
        "fencing_token": 8,
    }

    class Repository:
        async def get(self, _name):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            return lease

    leases._lease_get_cache.clear()
    monkeypatch.setattr(leases, "_repo", lambda: Repository())
    results = await asyncio.gather(
        leases.get("leader:data-manager"), leases.get("leader:data-manager")
    )

    assert calls == 1
    assert all(result["owner"] == "pod-a" for result in results)


@pytest.mark.asyncio
async def test_lease_get_cache_expires(monkeypatch):
    calls = 0
    lease = {
        "owner": "pod-a",
        "expires_at": datetime.now(UTC) + timedelta(seconds=30),
        "fencing_token": 9,
    }

    class Repository:
        async def get(self, _name):
            nonlocal calls
            calls += 1
            return lease

    leases._lease_get_cache.clear()
    monkeypatch.setattr(leases, "_repo", lambda: Repository())
    monkeypatch.setattr(leases, "_LEASE_GET_CACHE_SECONDS", 0)
    await leases.get("leader:data-manager")
    await leases.get("leader:data-manager")

    assert calls == 2


class _StallThenFast:
    """First call stalls; later calls answer at once (te#875)."""

    def __init__(self, fail_first=False):
        self.calls = 0
        self.fail_first = fail_first

    async def _answer(self, value):
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(5)
            if self.fail_first:
                raise RuntimeError("stalled connection")
        return value

    async def renew(self, name, owner, ttl, fencing_token=None):
        self.token_seen = fencing_token
        return await self._answer(
            {
                "name": name,
                "owner": owner,
                "expires_at": datetime.now(UTC) + timedelta(seconds=ttl),
                "fencing_token": 7,
            }
        )

    async def get(self, name):
        return await self._answer(
            {
                "name": name,
                "owner": "pod-a",
                "expires_at": datetime.now(UTC) + timedelta(seconds=30),
                "fencing_token": 7,
            }
        )

    async def acquire(self, name, owner, ttl):
        return await self._answer(
            {
                "acquired": True,
                "name": name,
                "owner": owner,
                "expires_at": datetime.now(UTC) + timedelta(seconds=ttl),
                "fencing_token": 1,
            }
        )


@pytest.mark.asyncio
async def test_stalled_get_is_hedged_past_the_shared_read(monkeypatch):
    repo = _StallThenFast()
    monkeypatch.setattr(leases, "_repo", lambda: repo)
    monkeypatch.setattr(leases, "_LEASE_HEDGE_AFTER_SECONDS", 0.05)
    leases._lease_get_cache.clear()
    started = perf_counter()
    result = await leases.get("tradeengine-leader")
    leases._lease_get_cache.clear()
    assert result["owner"] == "pod-a"
    assert repo.calls == 2
    assert perf_counter() - started < 1


@pytest.mark.asyncio
async def test_acquire_is_never_hedged(monkeypatch):
    repo = _StallThenFast()
    repo.calls = 0
    monkeypatch.setattr(leases, "_repo", lambda: repo)
    monkeypatch.setattr(leases, "_LEASE_HEDGE_AFTER_SECONDS", 0.05)
    task = asyncio.ensure_future(
        leases.acquire(
            "tradeengine-leader", leases.LeaseRequest(owner="pod-a", ttl_seconds=30)
        )
    )
    await asyncio.sleep(0.3)
    assert repo.calls == 1
    task.cancel()


@pytest.mark.asyncio
async def test_fast_get_sends_no_hedge(monkeypatch):
    repo = _StallThenFast()
    repo.calls = 1
    monkeypatch.setattr(leases, "_repo", lambda: repo)
    leases._lease_get_cache.clear()
    result = await leases.get("tradeengine-leader")
    leases._lease_get_cache.clear()
    assert result["owner"] == "pod-a"
    assert repo.calls == 2


@pytest.mark.asyncio
async def test_hedge_survives_failed_first_get(monkeypatch):
    repo = _StallThenFast(fail_first=True)
    monkeypatch.setattr(leases, "_repo", lambda: repo)
    monkeypatch.setattr(leases, "_LEASE_HEDGE_AFTER_SECONDS", 0.05)
    leases._lease_get_cache.clear()
    result = await leases.get("tradeengine-leader")
    leases._lease_get_cache.clear()
    assert result["fencing_token"] == 7


@pytest.mark.asyncio
async def test_stalled_renew_is_never_hedged_and_passes_token(monkeypatch):
    repo = _StallThenFast()
    monkeypatch.setattr(leases, "_repo", lambda: repo)
    monkeypatch.setattr(leases, "_LEASE_HEDGE_AFTER_SECONDS", 0.05)
    task = asyncio.ensure_future(
        leases.renew(
            "tradeengine-leader",
            leases.LeaseRequest(owner="pod-a", ttl_seconds=30, fencing_token=7),
        )
    )
    await asyncio.sleep(0.3)
    assert repo.calls == 1
    assert repo.token_seen == 7
    task.cancel()


@pytest.mark.asyncio
async def test_renew_without_token_is_refused_before_touching_the_repo(monkeypatch):
    calls = []

    class Repository:
        async def renew(self, *args):
            calls.append(args)
            return {"expires_at": datetime.now(UTC), "fencing_token": 1}

    monkeypatch.setattr(leases, "_repo", lambda: Repository())
    with pytest.raises(HTTPException) as raised:
        await leases.renew(
            "tradeengine-leader", leases.LeaseRequest(owner="pod-a", ttl_seconds=30)
        )

    assert raised.value.status_code == 422
    assert calls == []


@pytest.mark.asyncio
async def test_renew_stale_token_refused_and_current_token_renews(monkeypatch):
    class Repository:
        async def renew(self, name, owner, ttl, fencing_token):
            if fencing_token != 5:
                return None
            return {
                "expires_at": datetime.now(UTC) + timedelta(seconds=ttl),
                "fencing_token": 5,
            }

    monkeypatch.setattr(leases, "_repo", lambda: Repository())
    with pytest.raises(HTTPException) as stale:
        await leases.renew(
            "tradeengine-leader",
            leases.LeaseRequest(owner="pod-a", ttl_seconds=30, fencing_token=4),
        )
    assert stale.value.status_code == 409
    ok = await leases.renew(
        "tradeengine-leader",
        leases.LeaseRequest(owner="pod-a", ttl_seconds=30, fencing_token=5),
    )
    assert ok["renewed"] is True
    assert ok["fencing_token"] == 5
