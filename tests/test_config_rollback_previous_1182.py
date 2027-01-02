"""A rollback without a version goes back to the newest record older than the stored config (petrosa-data-manager#1182).

A save writes the config first and its audit record after it, so the newest record can belong to an older version.
The real repository runs over an in-memory store.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from mongomock_motor import AsyncMongoMockClient

from data_manager.db.repositories.configuration_repository import (
    ConfigConflictError,
    ConfigReadError,
    ConfigurationRepository,
)

pytestmark = pytest.mark.asyncio

START = datetime(2026, 12, 1, tzinfo=UTC)
STRATEGY_SCOPES: dict[str, dict[str, Any]] = {
    "global": {"strategy_id": "rsi"},
    "symbol": {"strategy_id": "rsi", "symbol": "BTCUSDT"},
    "side": {"strategy_id": "rsi", "symbol": "BTCUSDT", "side": "LONG"},
}
SCOPES: dict[str, dict[str, Any]] = {"application": {}, **STRATEGY_SCOPES}


class Store:
    """One scope of the config store; every save is an hour after the one before."""

    def __init__(self, scope: str):
        self.db: Any = AsyncMongoMockClient().d1182
        self.repository = ConfigurationRepository(
            mysql_adapter=None, mongodb_adapter=MagicMock(is_connected=True, db=self.db)
        )
        self.keys = SCOPES[scope]
        self.kind = "application" if scope == "application" else "strategy"
        self.audit = self.db[
            "app_config_audit" if scope == "application" else "strategy_config_audit"
        ]
        self.configs = self.db[
            "app_config"
            if scope == "application"
            else f"strategy_configs_{'symbol' if 'symbol' in self.keys else 'global'}"
        ]
        self.hours = 0

    async def _age(self, record_id: Any) -> datetime:
        """Give the newest save its own time, so the order never hangs on the clock of the test."""
        self.hours += 1
        at = START + timedelta(hours=self.hours)
        await self.configs.update_one({}, {"$set": {"updated_at": at}})
        await self.audit.update_one({"_id": record_id}, {"$set": {"changed_at": at}})
        return at

    async def _newest(self, version: int) -> Any:
        records = await self.audit.find({"version": version}).to_list(None)
        return records[-1]["_id"]

    async def save(self, value: str) -> None:
        save = (
            self.repository.upsert_app_config
            if self.kind == "application"
            else self.repository.upsert_strategy_config
        )
        saved = await save(parameters={"p": value}, changed_by="t", **self.keys)
        assert saved is not None
        await self._age(await self._newest(saved["version"]))

    async def save_from_realtime(self, value: str) -> None:
        """As petrosa-realtime-strategies saves: version inside the values, time as text."""
        config = await self.configs.find_one({})
        version = (config or {}).get("version", 0) + 1
        await self.configs.update_one(
            self.keys,
            {"$set": {"parameters": {"p": value}, "version": version}},
            upsert=True,
        )
        at = await self._age(None)
        await self.audit.insert_one(
            {
                "symbol": None,
                "side": None,
                **self.keys,
                "action": "UPDATE",
                "new_parameters": {"p": value, "version": version},
                # its own clock, after the config write
                "changed_at": (at + timedelta(seconds=2)).isoformat(),
            }
        )

    async def lose_record(self, value: str) -> None:
        gone = await self.audit.delete_one({"new_parameters.p": value})
        assert gone.deleted_count == 1

    async def rollback(self) -> str | None:
        """Roll back to the previous config and return the value stored then."""
        done, error, config = await self.repository.rollback(
            config_type=self.kind, changed_by="t", **self.keys
        )
        stored = await self.configs.find_one({})
        if not done:
            return error
        assert config is not None and config["parameters"] == stored["parameters"]
        await self._age(await self._newest(config["version"]))
        value: str = stored["parameters"]["p"]
        return value


@pytest.fixture(params=SCOPES)
def store(request: pytest.FixtureRequest) -> Store:
    return Store(request.param)


@pytest.fixture(params=STRATEGY_SCOPES)
def strategy(request: pytest.FixtureRequest) -> Store:
    return Store(request.param)


async def _save_all(store: Store, values: str) -> None:
    for value in values:
        await store.save(value)


async def test_goes_back_one_version_when_the_newest_record_is_missing(
    store: Store,
) -> None:
    await _save_all(store, "abcd")
    await store.lose_record("d")
    assert await store.rollback() == "c"


async def test_goes_back_to_the_newest_record_left_when_two_are_missing(
    store: Store,
) -> None:
    await _save_all(store, "abcd")
    await store.lose_record("d")
    await store.lose_record("c")
    assert await store.rollback() == "b"


async def test_complete_history_goes_back_one_version(store: Store) -> None:
    await _save_all(store, "abcd")
    assert await store.rollback() == "c"


async def test_same_values_in_two_versions_are_two_versions(store: Store) -> None:
    await _save_all(store, "abb")
    assert await store.rollback() == "b"
    records = await store.audit.find({"version": 4}).to_list(None)
    assert records[0]["reason"] == "Rollback to version 2"


async def test_same_values_with_the_newest_record_missing(store: Store) -> None:
    await _save_all(store, "abb")
    gone = await store.audit.delete_one({"version": 3})
    assert gone.deleted_count == 1
    assert await store.rollback() == "b"


async def test_same_values_with_the_newest_record_missing_from_realtime(
    strategy: Store,
) -> None:
    for value in "abb":
        await strategy.save_from_realtime(value)
    gone = await strategy.audit.delete_one({"new_parameters.version": 3})
    assert gone.deleted_count == 1
    assert await strategy.rollback() == "b"


async def test_two_rollbacks_in_a_row_return_to_the_start(store: Store) -> None:
    await _save_all(store, "abcd")
    assert await store.rollback() == "c"
    assert await store.rollback() == "d"


async def test_only_version_has_nothing_before_it(store: Store) -> None:
    await store.save("a")
    assert await store.rollback() == "No previous version found to rollback to"
    assert (await store.configs.find_one({}))["version"] == 1


async def test_no_record_at_all_writes_nothing(store: Store) -> None:
    await store.save("a")
    await store.lose_record("a")
    assert await store.rollback() == "No previous version found to rollback to"
    assert (await store.configs.find_one({}))["version"] == 1


@pytest.mark.parametrize(
    ("writers", "lost", "expected"),
    [
        ("RRRR", "", "c"),
        ("RRRR", "d", "c"),
        ("DDDR", "", "c"),
        ("DDDR", "d", "c"),
        ("DDRD", "", "c"),
        ("DDRD", "d", "c"),
        ("RRDD", "d", "c"),
        ("RRRD", "", "c"),
        ("DRRR", "d", "c"),
    ],
)
async def test_records_without_a_top_level_version(
    strategy: Store, writers: str, lost: str, expected: str
) -> None:
    """R: saved by petrosa-realtime-strategies, D: saved here."""
    for writer, value in zip(writers, "abcd", strict=True):
        await (strategy.save_from_realtime if writer == "R" else strategy.save)(value)
    if lost:
        await strategy.lose_record(lost)
    assert await strategy.rollback() == expected


async def test_two_rollbacks_over_records_without_a_top_level_version(
    strategy: Store,
) -> None:
    for value in "abcd":
        await strategy.save_from_realtime(value)
    assert await strategy.rollback() == "c"
    assert await strategy.rollback() == "d"


async def test_stored_config_without_a_version(store: Store) -> None:
    await _save_all(store, "ab")
    await store.configs.update_one({}, {"$unset": {"version": ""}})
    assert await store.rollback() == "a"


async def test_values_with_a_version_from_an_earlier_rollback(strategy: Store) -> None:
    """A rollback to a petrosa-realtime-strategies record stores its inner version among the values."""
    for value in "abc":
        await strategy.save_from_realtime(value)
    assert await strategy.rollback() == "b"
    assert await strategy.rollback() == "c"
    assert await strategy.rollback() == "b"


async def test_new_config_with_the_version_number_of_a_deleted_one(
    store: Store,
) -> None:
    """Versions start again after a delete; here the record of the new version 2 is missing too."""
    await _save_all(store, "ab")
    await store.configs.delete_many({})
    await _save_all(store, "cd")
    await store.lose_record("c")
    await store.lose_record("d")
    assert await store.rollback() == "b"


async def test_without_a_stored_config_the_newest_record_is_passed_over(
    store: Store,
) -> None:
    """As before this change: a delete here leaves no record."""
    await _save_all(store, "ab")
    await store.configs.delete_many({})
    assert await store.rollback() == "a"


async def test_record_of_a_delete_is_skipped(strategy: Store) -> None:
    """petrosa-realtime-strategies also records a delete; it holds no values."""
    await _save_all(strategy, "ab")
    await strategy.configs.delete_many({})
    await strategy.audit.insert_one(
        {
            "symbol": None,
            "side": None,
            **strategy.keys,
            "action": "DELETE",
            "new_parameters": None,
            "changed_at": (START + timedelta(hours=9)).isoformat(),
        }
    )
    assert await strategy.rollback() == "b"


async def test_save_of_another_pod_during_the_rollback_is_a_conflict(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest record is then newer than the config the rollback has read."""
    await _save_all(store, "abc")
    name = "get_app_config" if store.kind == "application" else "get_strategy_config"
    read = getattr(store.repository, name)

    async def read_then_other_save(*args: Any) -> Any:
        config = await read(*args)
        await store.save("d")
        return config

    monkeypatch.setattr(store.repository, name, read_then_other_save)
    with pytest.raises(ConfigConflictError):
        await store.rollback()
    assert (await store.configs.find_one({}))["parameters"] == {"p": "d"}


async def test_unreadable_time_writes_nothing(strategy: Store) -> None:
    await _save_all(strategy, "ab")
    await strategy.audit.update_one(
        {"version": 1}, {"$set": {"changed_at": "yesterday"}}
    )
    with pytest.raises(ConfigReadError):
        await strategy.rollback()
    assert (await strategy.configs.find_one({}))["version"] == 2
