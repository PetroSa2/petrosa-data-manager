from unittest.mock import AsyncMock, MagicMock

import pytest

from data_manager.maintenance.legacy_timestamp_migration import migrate_collection


def _cursor(rows):
    cursor = MagicMock()
    cursor.sort.return_value = cursor
    cursor.limit.return_value = cursor
    cursor.to_list = AsyncMock(side_effect=[rows, []])
    return cursor


@pytest.mark.asyncio
async def test_dry_run_reports_candidates_without_writes():
    collection = MagicMock()
    collection.find.return_value = _cursor(
        [
            {"_id": 1, "timestamp": "2026-10-01T00:00:00Z"},
            {"_id": 2, "timestamp": "not-a-date"},
        ]
    )
    collection.update_one = AsyncMock()

    result = await migrate_collection(
        collection, "klines_5m", batch_size=10, dry_run=True
    )

    assert result.scanned == 2
    assert result.converted == 1
    assert result.invalid == 1
    collection.update_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_converts_valid_rows_in_a_bounded_batch():
    collection = MagicMock()
    collection.find.return_value = _cursor(
        [{"_id": 1, "timestamp": "2026-10-01T00:00:00+02:00"}]
    )
    collection.update_one = AsyncMock()

    result = await migrate_collection(
        collection, "trades_BTCUSDT", batch_size=1, dry_run=False, max_batches=1
    )

    assert result.complete is True
    update = collection.update_one.await_args
    assert update.args[0] == {"_id": 1, "timestamp": "2026-10-01T00:00:00+02:00"}
    converted = update.args[1]["$set"]["timestamp"]
    assert converted.isoformat() == "2026-09-30T22:00:00+00:00"


def test_select_collections_includes_funding_rates():
    from data_manager.maintenance.legacy_timestamp_migration import select_collections

    names = ["funding_rates", "funding_rates_BTCUSDT", "klines_1h", "trades", "other"]
    assert select_collections(names) == ["funding_rates", "klines_1h", "trades"]


@pytest.mark.asyncio
async def test_funding_rates_plus_zero_z_string_becomes_same_instant_date():
    from datetime import UTC, datetime

    collection = MagicMock()
    collection.find.return_value = _cursor(
        [{"_id": 7, "timestamp": "2026-10-01T08:00:00+00:00Z"}]
    )
    collection.update_one = AsyncMock()

    result = await migrate_collection(
        collection, "funding_rates", batch_size=10, dry_run=False
    )

    assert result.converted == 1 and result.invalid == 0
    call = collection.update_one.await_args
    assert call is not None
    converted = call.args[1]["$set"]["timestamp"]
    assert converted == datetime(2026, 10, 1, 8, tzinfo=UTC)


@pytest.mark.asyncio
async def test_funding_rates_dry_run_writes_nothing():
    collection = MagicMock()
    collection.find.return_value = _cursor(
        [{"_id": 7, "timestamp": "2026-10-01T08:00:00+00:00Z"}]
    )
    collection.update_one = AsyncMock()

    result = await migrate_collection(collection, "funding_rates", batch_size=10)

    assert result.dry_run is True and result.converted == 1
    collection.update_one.assert_not_awaited()


def _fake_adapter(names):
    adapter = MagicMock()
    adapter.list_collections = AsyncMock(return_value=names)
    return adapter


@pytest.mark.asyncio
async def test_cli_selects_funding_rates_as_a_dry_run():
    from unittest.mock import patch

    from data_manager.maintenance import legacy_timestamp_migration as mod

    adapter = _fake_adapter(["funding_rates", "signals"])
    with (
        patch.object(mod, "MongoDBAdapter", return_value=adapter),
        patch.object(mod, "migrate_collections", AsyncMock(return_value=[])) as run,
    ):
        await mod._run_cli(apply=False, batch_size=10)

    assert run.await_args is not None
    assert run.await_args.args[1] == ["funding_rates"]
    assert run.await_args.kwargs["dry_run"] is True
    adapter.disconnect.assert_called_once()


@pytest.mark.asyncio
async def test_cli_refuses_when_no_migratable_collection_exists():
    from unittest.mock import patch

    from data_manager.maintenance import legacy_timestamp_migration as mod

    adapter = _fake_adapter(["signals"])
    with (
        patch.object(mod, "MongoDBAdapter", return_value=adapter),
        pytest.raises(RuntimeError, match="funding"),
    ):
        await mod._run_cli(apply=False, batch_size=10)
    adapter.disconnect.assert_called_once()
