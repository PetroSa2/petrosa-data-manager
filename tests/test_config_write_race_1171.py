"""Two config writes at the same moment never overwrite each other (petrosa-data-manager#1171).

The real repository runs behind the real routes, over an in-memory store. A test decides what happens between
the read and the write of a request: another pod writes, or a second request waits at the same point.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient

import data_manager.api.app as api_module
import data_manager.api.routes.config as config_module
from data_manager.db.repositories.configuration_repository import (
    ConfigurationRepository,
)
from data_manager.services import strategy_stats_source

START = datetime(2026, 12, 1, tzinfo=UTC)
APPLICATION = "application"
SCOPES = {
    "global": ("", None, None),
    "symbol": ("?symbol=BTCUSDT", "BTCUSDT", None),
    "side": ("?symbol=BTCUSDT&side=LONG", "BTCUSDT", "LONG"),
}
SWITCH = strategy_stats_source.CONFIG_KEY
Hook = Callable[[], Awaitable[Any]]


class Collection:
    """Passes every call on; a hook runs after a ``find_one`` and before a ``replace_one``."""

    def __init__(self, real: Any, name: str, hooks: dict[tuple[str, str], Hook]):
        self._real, self._name, self._hooks = real, name, hooks

    def __getattr__(self, attribute: str) -> Any:
        return getattr(self._real, attribute)

    async def find_one(self, *args: Any, **kwargs: Any) -> Any:
        found = await self._real.find_one(*args, **kwargs)
        if hook := self._hooks.get((self._name, "find_one")):
            await hook()
        return found

    async def replace_one(self, *args: Any, **kwargs: Any) -> Any:
        if hook := self._hooks.get((self._name, "replace_one")):
            await hook()
        return await self._real.replace_one(*args, **kwargs)


class Database:
    def __init__(self, real: Any, hooks: dict[tuple[str, str], Hook]):
        self._real, self._hooks = real, hooks

    def __getitem__(self, name: str) -> Collection:
        return Collection(self._real[name], name, self._hooks)

    __getattr__ = __getitem__


def _repository(db: Any) -> ConfigurationRepository:
    return ConfigurationRepository(
        mysql_adapter=None, mongodb_adapter=MagicMock(is_connected=True, db=db)
    )


@pytest.fixture
def db() -> Any:
    return AsyncMongoMockClient().d1171


@pytest.fixture
def other_pod(db: Any) -> ConfigurationRepository:
    """The same store seen by a second pod: its writes wait for nothing."""
    return _repository(db)


@pytest.fixture
def hooks() -> dict[tuple[str, str], Hook]:
    return {}


@pytest.fixture
def http(db: Any, hooks: dict) -> Iterator[httpx.AsyncClient]:
    manager = MagicMock()
    manager.configuration = _repository(Database(db, hooks))
    app = api_module.create_app()
    api_module.db_manager = manager
    config_module.db_manager = manager
    strategy_stats_source.reset_state()
    try:
        yield httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://dm/api/v1/config/",
        )
    finally:
        api_module.db_manager = None
        config_module.db_manager = None
        strategy_stats_source.reset_state()


def _together() -> Hook:
    """Both requests have read before either writes."""
    return asyncio.Barrier(2).wait


def _once(action: Hook, nth: int = 1) -> Hook:
    """Run ``action`` at the nth call only."""
    calls = 0

    async def hook() -> None:
        nonlocal calls
        calls += 1
        if calls == nth:
            await action()

    return hook


def _update(strategy: str, limit: int = 10) -> dict[str, Any]:
    return {
        "enabled_strategies": [strategy],
        "symbols": ["BTCUSDT"],
        "candle_periods": ["5m"],
        "min_confidence": 0.6,
        "max_confidence": 0.95,
        "max_positions": limit,
        "position_sizes": [100],
        "changed_by": strategy,
    }


async def _store_application(
    db: Any, version: int = 7, **parameters: Any
) -> dict[str, Any]:
    """Version 7 as it is stored today: an ``_id`` the database chose, with the history behind it."""
    doc = {
        "config_type": "application",
        "parameters": parameters or {"enabled_strategies": ["old"]},
        "version": version,
        "created_at": START,
        "updated_at": START,
    }
    await db.app_config.insert_one(dict(doc))
    for number in range(1, version + 1):
        await db.app_config_audit.insert_one(
            {
                "version": number,
                "new_parameters": {"enabled_strategies": [f"v{number}"]},
                "changed_at": START + timedelta(minutes=number),
            }
        )
    return doc


def _strategy_collection(symbol: str | None) -> str:
    return "strategy_configs_symbol" if symbol else "strategy_configs_global"


async def _store_strategy(
    db: Any, symbol: str | None, side: str | None, version: int = 7
) -> None:
    key = {"strategy_id": "s1", "symbol": symbol, "side": side}
    await db[_strategy_collection(symbol)].insert_one(
        {**key, "parameters": {"a": version}, "version": version, "updated_at": START}
    )
    for number in range(1, version + 1):
        await db.strategy_config_audit.insert_one(
            {
                **key,
                "version": number,
                "new_parameters": {"a": number},
                "changed_at": START + timedelta(minutes=number),
            }
        )


async def _all(db: Any, name: str) -> list[dict[str, Any]]:
    return await db[name].find({}).to_list(None)


@pytest.mark.asyncio
async def test_of_two_application_updates_one_is_stored(
    http: Any, db: Any, hooks: dict
) -> None:
    await _store_application(db)
    hooks["app_config", "replace_one"] = _together()

    answers = await asyncio.gather(
        http.post(APPLICATION, json=_update("a")),
        http.post(APPLICATION, json=_update("b")),
    )

    assert sorted(a.status_code for a in answers) == [200, 409]
    winner = next(a for a in answers if a.status_code == 200).json()["data"]
    assert winner["version"] == 8
    (stored,) = await _all(db, "app_config")
    assert stored["version"] == 8
    assert stored["parameters"]["enabled_strategies"] == winner["enabled_strategies"]
    records = (await _all(db, "app_config_audit"))[7:]
    assert [r["new_parameters"] for r in records] == [stored["parameters"]]
    loser = next(a for a in answers if a.status_code == 409)
    assert "nothing was saved" in loser.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("nth", [1, 2], ids=["after-first-read", "after-last-read"])
async def test_an_application_update_keeps_the_switch_it_did_not_see(
    nth: int, http: Any, db: Any, hooks: dict, other_pod: ConfigurationRepository
) -> None:
    await _store_application(db)
    hooks["app_config", "find_one"] = _once(
        lambda: strategy_stats_source.set_source(
            MagicMock(configuration=other_pod),
            "ground_truth",
            changed_by="owner",
            decision_ref="link",
        ),
        nth,
    )

    answer = await http.post(APPLICATION, json=_update("a"))

    assert answer.status_code == 409
    (stored,) = await _all(db, "app_config")
    assert stored["parameters"] == {
        "enabled_strategies": ["old"],
        SWITCH: "ground_truth",
    }
    assert len(await _all(db, "app_config_audit")) == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("nth", [1, 2], ids=["after-first-read", "after-last-read"])
async def test_the_switch_never_undoes_an_update(
    nth: int, http: Any, db: Any, hooks: dict, other_pod: ConfigurationRepository
) -> None:
    await _store_application(db)
    updated = {"enabled_strategies": ["new"], "symbols": ["ETHUSDT"], "max": 3}
    hooks["app_config", "find_one"] = _once(
        lambda: other_pod.upsert_app_config(updated, "tester"), nth
    )

    answer = await http.put(
        "strategy-stats-source",
        json={"source": "ground_truth", "changed_by": "o", "decision_ref": "link"},
    )

    assert answer.status_code == 409
    (stored,) = await _all(db, "app_config")
    assert stored["parameters"] == updated
    assert stored["version"] == 8
    assert len(await _all(db, "app_config_audit")) == 8
    hooks.clear()
    shown = await http.get("strategy-stats-source")
    assert shown.json()["data"]["source"] == "netting"


@pytest.mark.asyncio
async def test_a_write_within_the_same_millisecond_is_not_replaced(
    http: Any, db: Any, hooks: dict
) -> None:
    await _store_application(db)
    newer = {"version": 8, "parameters": {"enabled_strategies": ["new"]}}
    hooks["app_config", "replace_one"] = lambda: db.app_config.update_one(
        {}, {"$set": newer}
    )

    answer = await http.post(APPLICATION, json=_update("a"))

    assert answer.status_code == 409
    (stored,) = await _all(db, "app_config")
    assert {key: stored[key] for key in newer} == newer
    assert stored["updated_at"] == START.replace(tzinfo=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", SCOPES)
async def test_of_two_strategy_writes_one_is_stored(
    scope: str, http: Any, db: Any, hooks: dict
) -> None:
    query, symbol, side = SCOPES[scope]
    name = _strategy_collection(symbol)
    await _store_strategy(db, symbol, side)
    hooks[name, "replace_one"] = _together()

    answers = await asyncio.gather(
        *(
            http.post(
                f"strategies/s1{query}",
                json={"parameters": {"a": value}, "changed_by": "t"},
            )
            for value in (100, 200)
        )
    )

    assert sorted(a.status_code for a in answers) == [200, 409]
    winner = next(a for a in answers if a.status_code == 200).json()["data"]
    (stored,) = await _all(db, name)
    assert (stored["version"], stored["parameters"]) == (8, winner["parameters"])
    records = (await _all(db, "strategy_config_audit"))[7:]
    assert [r["new_parameters"] for r in records] == [winner["parameters"]]


@pytest.mark.asyncio
async def test_two_first_application_writes_leave_one_document(
    http: Any, db: Any, hooks: dict
) -> None:
    hooks["app_config", "replace_one"] = _together()

    answers = await asyncio.gather(
        http.post(APPLICATION, json=_update("a")),
        http.post(APPLICATION, json=_update("b")),
    )

    assert sorted(a.status_code for a in answers) == [200, 409]
    (stored,) = await _all(db, "app_config")
    assert stored["version"] == 1
    assert len(await _all(db, "app_config_audit")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", SCOPES)
async def test_two_first_strategy_writes_leave_one_document(
    scope: str, http: Any, db: Any, hooks: dict
) -> None:
    query, symbol, _ = SCOPES[scope]
    name = _strategy_collection(symbol)
    hooks[name, "replace_one"] = _together()
    body = {"parameters": {"a": 1}, "changed_by": "t"}

    answers = await asyncio.gather(
        http.post(f"strategies/s1{query}", json=body),
        http.post(f"strategies/s1{query}", json=body),
    )

    assert sorted(a.status_code for a in answers) == [200, 409]
    (stored,) = await _all(db, name)
    assert stored["version"] == 1
    assert len(await _all(db, "strategy_config_audit")) == 1


@pytest.mark.asyncio
async def test_first_writes_of_different_scopes_do_not_meet(http: Any, db: Any) -> None:
    body = {"parameters": {"a": 1}, "changed_by": "t"}
    paths = [f"strategies/{s}{q}" for s in ("s1", "s2") for q, _, _ in SCOPES.values()]

    answers = [await http.post(path, json=body) for path in paths]

    assert [a.status_code for a in answers] == [200] * 6
    assert len(await _all(db, "strategy_configs_global")) == 2
    assert len(await _all(db, "strategy_configs_symbol")) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_first", [True, False], ids=["stored", "empty"])
async def test_writes_one_after_another_all_land(
    stored_first: bool, http: Any, db: Any
) -> None:
    start = 7 if stored_first else 0
    if stored_first:
        await _store_application(db)

    answers = [
        await http.post(APPLICATION, json=_update(name)) for name in ("a", "b", "c")
    ]

    assert [a.status_code for a in answers] == [200] * 3
    versions = [a.json()["data"]["version"] for a in answers]
    assert versions == [start + 1, start + 2, start + 3]
    (stored,) = await _all(db, "app_config")
    assert stored["parameters"]["enabled_strategies"] == ["c"]
    audited = [r["version"] for r in await _all(db, "app_config_audit")]
    assert audited == list(range(1, start + 4))


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [None, 3], ids=["previous", "by-version"])
@pytest.mark.parametrize("nth", [1, 2], ids=["after-first-read", "after-last-read"])
async def test_an_application_rollback_never_undoes_an_update(
    nth: int,
    target: int | None,
    http: Any,
    db: Any,
    hooks: dict,
    other_pod: ConfigurationRepository,
) -> None:
    await _store_application(db)
    hooks["app_config", "find_one"] = _once(
        lambda: other_pod.upsert_app_config({"enabled_strategies": ["new"]}, "t"), nth
    )

    answer = await http.post(
        "rollback/application", json={"changed_by": "t", "target_version": target}
    )

    assert answer.status_code == 409
    (stored,) = await _all(db, "app_config")
    assert stored["parameters"] == {"enabled_strategies": ["new"]}
    assert len(await _all(db, "app_config_audit")) == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("nth", [1, 2], ids=["after-first-read", "after-last-read"])
@pytest.mark.parametrize("scope", SCOPES)
async def test_a_strategy_rollback_never_undoes_an_update(
    scope: str,
    nth: int,
    http: Any,
    db: Any,
    hooks: dict,
    other_pod: ConfigurationRepository,
) -> None:
    query, symbol, side = SCOPES[scope]
    name = _strategy_collection(symbol)
    await _store_strategy(db, symbol, side)
    hooks[name, "find_one"] = _once(
        lambda: other_pod.upsert_strategy_config("s1", {"a": 99}, "t", symbol, side),
        nth,
    )

    answer = await http.post(
        f"rollback/strategies/s1{query}", json={"changed_by": "t", "target_version": 3}
    )

    assert answer.status_code == 409
    (stored,) = await _all(db, name)
    assert (stored["version"], stored["parameters"]) == (8, {"a": 99})
    assert len(await _all(db, "strategy_config_audit")) == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("created_again", [False, True])
async def test_a_write_does_not_bring_back_a_deleted_config(
    created_again: bool,
    http: Any,
    db: Any,
    hooks: dict,
    other_pod: ConfigurationRepository,
) -> None:
    await other_pod.upsert_strategy_config("s1", {"a": 1}, "t")

    async def delete() -> None:
        await db.strategy_configs_global.delete_one({"strategy_id": "s1"})
        if created_again:
            await asyncio.sleep(0.005)
            await other_pod.upsert_strategy_config("s1", {"a": 2}, "t")

    hooks["strategy_configs_global", "replace_one"] = _once(delete)

    answer = await http.post(
        "strategies/s1", json={"parameters": {"a": 3}, "changed_by": "t"}
    )

    assert answer.status_code == 409
    left = [d["parameters"] for d in await _all(db, "strategy_configs_global")]
    assert left == ([{"a": 2}] if created_again else [])


@pytest.mark.asyncio
async def test_a_config_of_the_retired_collection_moves_on_its_first_write(
    http: Any, db: Any
) -> None:
    await db.strategy_configs.insert_one(
        {
            "strategy_id": "s1",
            "symbol": None,
            "side": None,
            "parameters": {"a": 1},
            "version": 4,
        }
    )

    answers = [
        await http.post(
            "strategies/s1", json={"parameters": {"a": value}, "changed_by": "t"}
        )
        for value in (2, 3)
    ]

    assert [a.json()["data"]["version"] for a in answers] == [5, 6]
    (stored,) = await _all(db, "strategy_configs_global")
    assert stored["parameters"] == {"a": 3}


@pytest.mark.asyncio
async def test_a_stored_config_without_version_or_time_can_be_updated(
    http: Any, db: Any
) -> None:
    await db.app_config.insert_one({"parameters": {SWITCH: "ground_truth"}})

    answer = await http.post(APPLICATION, json=_update("a"))

    assert answer.status_code == 200
    (stored,) = await _all(db, "app_config")
    assert (stored["version"], stored["parameters"][SWITCH]) == (1, "ground_truth")
