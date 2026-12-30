"""#1143: completeness counts closed candles only; one missing candle is backfilled."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from data_manager.auditor.gap_detector import GapDetector
from data_manager.auditor.health_scorer import (
    MONGO_CANDLES_COMPLETENESS,
    HealthScorer,
)
from data_manager.maintenance.klines_completeness import update_completeness
from data_manager.models.events import BackfillRequest
from data_manager.models.health import GapInfo
from data_manager.services import backfill_queue
from data_manager.utils.time_utils import closed_window_end

NOW = datetime(2026, 12, 30, 11, 52, tzinfo=UTC)


def test_closed_window_end_is_open_time_of_forming_candle():
    assert closed_window_end(NOW, "1h") == datetime(2026, 12, 30, 11, tzinfo=UTC)
    assert closed_window_end(NOW, "1d") == datetime(2026, 12, 30, tzinfo=UTC)
    assert closed_window_end(NOW, "5m") == datetime(2026, 12, 30, 11, 50, tzinfo=UTC)


def test_mysql_ratio_is_one_when_all_closed_days_present():
    mysql = MagicMock()
    mysql.get_record_count.return_value = 30
    ratio = update_completeness(mysql, "BTCUSDT", "1d", NOW - timedelta(days=30), NOW)
    assert ratio == 1.0
    _, start, end, _ = mysql.get_record_count.call_args.args
    assert end == datetime(2026, 12, 30, tzinfo=UTC)
    assert start == datetime(2026, 11, 30, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("timeframe,expected", [("1h", 24), ("15m", 96), ("1d", 1)])
async def test_mongo_ratio_is_one_when_all_closed_candles_present(timeframe, expected):
    scorer = HealthScorer(MagicMock())
    scorer.candle_repo.count = AsyncMock(return_value=expected)
    scorer.candle_repo.get_latest = AsyncMock(return_value=[])
    with patch("data_manager.auditor.health_scorer.datetime") as dt:
        dt.now.return_value = NOW
        await scorer.calculate_health("BTCUSDT", timeframe, lookback_hours=24)
    _, _, start, end = scorer.candle_repo.count.call_args.args
    assert end == closed_window_end(NOW, timeframe)
    assert end <= NOW
    assert end - start == timedelta(hours=24)
    assert (
        MONGO_CANDLES_COMPLETENESS.labels(
            symbol="BTCUSDT", timeframe=timeframe
        )._value.get()
        == 1.0
    )


@pytest.mark.asyncio
async def test_single_missing_5m_candle_triggers_backfill():
    detector = GapDetector(MagicMock())
    detector.backfill_orchestrator = MagicMock()
    detector.backfill_orchestrator.create_backfill_job = AsyncMock(
        return_value=MagicMock(job_id="j1")
    )
    start = NOW.replace(minute=0)
    gap = GapInfo(
        start_time=start,
        end_time=start + timedelta(minutes=5),
        duration_seconds=300,
        expected_records=1,
    )
    with patch("constants.MIN_AUTO_BACKFILL_GAP", 3600):
        await detector._trigger_backfill("BTCUSDT", "5m", gap, "medium")
    detector.backfill_orchestrator.create_backfill_job.assert_awaited_once()


def _gap(minutes=5):
    start = NOW.replace(minute=0)
    return GapInfo(
        start_time=start,
        end_time=start + timedelta(minutes=minutes),
        duration_seconds=minutes * 60,
        expected_records=1,
    )


def _detector():
    detector = GapDetector(MagicMock())
    detector.backfill_orchestrator = MagicMock()
    detector.backfill_orchestrator.create_backfill_job = AsyncMock(
        return_value=MagicMock(job_id="j1")
    )
    detector.backfill_queue = MagicMock()
    detector.backfill_queue.add = AsyncMock()
    return detector


@pytest.mark.asyncio
async def test_gap_already_in_flight_is_not_queued_again():
    detector = _detector()
    gap = _gap()
    req = BackfillRequest(
        symbol="BTCUSDT",
        data_type="candles",
        timeframe="5m",
        start_time=gap.start_time,
        end_time=gap.end_time,
        source="gap_detector",
    )
    backfill_queue._auto_backfill_jobs.clear()
    backfill_queue.register_auto_backfill("running", req)
    try:
        await detector._trigger_backfill("BTCUSDT", "5m", gap, "medium")
    finally:
        backfill_queue._auto_backfill_jobs.clear()
    detector.backfill_orchestrator.create_backfill_job.assert_not_awaited()
    detector.backfill_queue.add.assert_not_awaited()


@pytest.mark.asyncio
async def test_jobs_over_the_cap_are_queued_not_started():
    detector = _detector()
    backfill_queue._auto_backfill_jobs.clear()
    with (
        patch("constants.MAX_AUTO_BACKFILL_JOBS", 2),
        patch.object(
            backfill_queue,
            "_auto_backfill_jobs",
            {"a": MagicMock(), "b": MagicMock()},
        ),
        patch(
            "data_manager.auditor.gap_detector.auto_backfill_range_in_flight",
            return_value=False,
        ),
    ):
        await detector._trigger_backfill("BTCUSDT", "5m", _gap(), "medium")
    detector.backfill_orchestrator.create_backfill_job.assert_not_awaited()
    detector.backfill_queue.add.assert_awaited_once()


@pytest.mark.asyncio
async def test_fetched_but_not_inserted_counts_toward_cooldown():
    from data_manager.backfiller.orchestrator import BackfillOrchestrator

    gap = _gap()
    request = BackfillRequest(
        symbol="BTCUSDT",
        data_type="candles",
        timeframe="5m",
        start_time=gap.start_time,
        end_time=gap.end_time,
        source="gap_detector",
    )
    orch = BackfillOrchestrator.__new__(BackfillOrchestrator)
    orch.backfill_repo = AsyncMock()
    orch.backfill_repo.get_job.return_value = {
        "symbol": "BTCUSDT",
        "data_type": "candles",
        "timeframe": "5m",
        "start_time": gap.start_time,
        "end_time": gap.end_time,
    }
    # Inclusive endTime returns the neighbour candle: fetched 1, inserted 0.
    orch._backfill_candles = AsyncMock(return_value=(1, 0, False))
    backfill_queue._empty_ranges.clear()
    backfill_queue.register_auto_backfill("job-x", request)
    try:
        await orch.execute_backfill("job-x")
        count, _ = backfill_queue._empty_ranges[
            backfill_queue.backfill_range_key(request)
        ]
    finally:
        backfill_queue._empty_ranges.clear()
    assert count == 1


@pytest.mark.asyncio
async def test_freshness_is_measured_from_now_not_forming_candle():
    scorer = HealthScorer(MagicMock())
    scorer.candle_repo.count = AsyncMock(return_value=24)
    scorer.candle_repo.get_latest = AsyncMock(
        return_value=[{"timestamp": NOW - timedelta(seconds=90)}]
    )
    with patch("data_manager.auditor.health_scorer.datetime") as dt:
        dt.now.return_value = NOW
        metrics = await scorer.calculate_health("BTCUSDT", "1h", lookback_hours=24)
    assert metrics.freshness_seconds == 90
