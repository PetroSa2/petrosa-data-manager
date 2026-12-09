"""petrosa-data-manager#1006: one analytics worker by default, configurable."""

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
