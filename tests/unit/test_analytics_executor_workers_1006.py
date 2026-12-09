"""petrosa-data-manager#1006: one analytics worker by default, configurable."""

import asyncio
import threading

import pytest

from data_manager.api.routes import analysis


def test_default_is_one_worker(monkeypatch):
    monkeypatch.delenv("ANALYTICS_EXECUTOR_WORKERS", raising=False)
    assert analysis._analytics_workers() == 1


def test_env_override(monkeypatch):
    monkeypatch.setenv("ANALYTICS_EXECUTOR_WORKERS", "3")
    assert analysis._analytics_workers() == 3


def test_zero_clamps_to_one(monkeypatch):
    monkeypatch.setenv("ANALYTICS_EXECUTOR_WORKERS", "0")
    assert analysis._analytics_workers() == 1


def test_executor_created_with_configured_size():
    assert (
        analysis._ANALYTICS_EXECUTOR._max_workers
        == analysis._ANALYTICS_EXECUTOR_WORKERS
    )


def test_bad_value_falls_back_to_one(monkeypatch, caplog):
    for bad in ("abc", ""):
        monkeypatch.setenv("ANALYTICS_EXECUTOR_WORKERS", bad)
        assert analysis._analytics_workers() == 1
    assert "not an integer" in caplog.text


@pytest.mark.asyncio
async def test_mysql_read_overlaps_a_running_build_and_shaping_uses_the_worker(
    monkeypatch,
):
    """The raw read runs off the analytics worker, so it finishes while a CPU job holds that worker."""
    names = {}
    release = threading.Event()
    started = threading.Event()

    def build():
        started.set()
        release.wait(timeout=5)

    def read(*a, **k):
        names["read"] = threading.current_thread().name
        return ["raw"]

    def shape(rows):
        names["shape"] = threading.current_thread().name
        return rows

    monkeypatch.setattr(analysis, "_read_round_fills_mysql", read)
    monkeypatch.setattr(analysis, "_shape_round_fills", shape)
    build_task = asyncio.create_task(analysis._run_heavy(build))
    await asyncio.to_thread(started.wait, 2)
    raw = await asyncio.wait_for(asyncio.to_thread(analysis._read_round_fills_mysql), 2)
    assert raw == ["raw"]
    assert not names["read"].startswith("data-manager-analytics")
    release.set()
    await build_task
    await analysis._run_heavy(analysis._shape_round_fills, raw)
    assert names["shape"].startswith("data-manager-analytics")
