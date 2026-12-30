"""Weekly candles open on Monday 00:00 UTC, not on the epoch's weekday (Thursday)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from data_manager.auditor.gap_detector import GapDetector
from data_manager.auditor.health_scorer import MONGO_CANDLES_COMPLETENESS, HealthScorer
from data_manager.db.repositories.candle_repository import map_mongo_kline_doc
from data_manager.maintenance.candle_sanity import validate_candle_document
from data_manager.maintenance.klines_completeness import update_completeness
from data_manager.utils.time_utils import closed_window_end, last_closed_candle_open

WEEK = timedelta(weeks=1)
MONDAY = datetime(2026, 12, 28, tzinfo=UTC)  # opens the week that is still forming
LAST_CLOSED = MONDAY - WEEK
NOW = datetime(2027, 1, 1, 6, tzinfo=UTC)  # the Friday of the forming week


@pytest.mark.parametrize(
    "now",
    [
        MONDAY,
        MONDAY + timedelta(seconds=1),
        MONDAY + timedelta(days=1, hours=9),
        MONDAY + timedelta(days=2, hours=12),
        MONDAY + timedelta(days=3) - timedelta(seconds=1),
        MONDAY + timedelta(days=3),  # Thursday 00:00, where epoch weeks start
        MONDAY + timedelta(days=4, hours=6),
        MONDAY + timedelta(days=5, hours=6),
        MONDAY + WEEK - timedelta(microseconds=1),  # the last moment of Sunday
    ],
    ids=lambda now: now.strftime("%a-%H%M%S"),
)
def test_last_closed_week_opens_on_the_previous_monday(now):
    assert last_closed_candle_open(now, "1w") == LAST_CLOSED


def test_the_week_closes_exactly_on_monday_midnight():
    assert last_closed_candle_open(MONDAY - timedelta(seconds=1), "1w") == (
        LAST_CLOSED - WEEK
    )
    assert last_closed_candle_open(MONDAY, "1w") == LAST_CLOSED


@pytest.mark.parametrize(
    "timeframe,expected",
    [
        ("5m", datetime(2026, 12, 30, 11, 45, tzinfo=UTC)),
        ("1h", datetime(2026, 12, 30, 10, tzinfo=UTC)),
        ("4h", datetime(2026, 12, 30, 4, tzinfo=UTC)),
        ("1d", datetime(2026, 12, 29, tzinfo=UTC)),
    ],
)
def test_shorter_timeframes_are_unchanged(timeframe, expected):
    now = datetime(2026, 12, 30, 11, 52, tzinfo=UTC)
    assert last_closed_candle_open(now, timeframe) == expected


def _week(opened):
    return {
        "symbol": "BTCUSDT",
        "interval": "1w",
        "timestamp": opened,
        "open_price": "10",
        "high_price": "12",
        "low_price": "9",
        "close_price": "11",
        "volume": "1",
    }


def test_a_monday_candle_is_aligned_and_readable():
    assert validate_candle_document(_week(LAST_CLOSED)) == []
    assert map_mongo_kline_doc(_week(LAST_CLOSED)) is not None


def test_a_thursday_candle_is_not_a_weekly_open():
    assert validate_candle_document(_week(LAST_CLOSED + timedelta(days=3))) == [
        "unaligned_timestamp"
    ]


async def _gaps(stored, start, end):
    """Look for gaps on Friday 2027-01-01 with the given candles in the store."""
    detector = GapDetector(MagicMock())

    async def get_range(_symbol, _timeframe, start, end):
        return [{"timestamp": t} for t in stored if start <= t <= end]

    with (
        patch.object(detector.candle_repo, "get_range", get_range),
        patch.object(detector.audit_repo, "log_gap", AsyncMock()),
        patch("data_manager.auditor.gap_detector.datetime") as clock,
    ):
        clock.now.return_value = NOW
        gaps = await detector.detect_gaps("BTCUSDT", "1w", start, end)
    return [(gap.start_time, gap.end_time) for gap in gaps]


@pytest.mark.asyncio
async def test_a_gap_ends_at_the_last_closed_week():
    """The two newest closed weeks are missing; the forming one is stored."""
    stored = [MONDAY - 4 * WEEK, MONDAY - 3 * WEEK, MONDAY]
    assert await _gaps(stored, MONDAY - 4 * WEEK, NOW) == [
        (MONDAY - 2 * WEEK, LAST_CLOSED)
    ]


@pytest.mark.asyncio
async def test_a_complete_store_has_no_gap():
    stored = [MONDAY - n * WEEK for n in range(5)]
    assert await _gaps(stored, MONDAY - 4 * WEEK, NOW) == []


@pytest.mark.asyncio
async def test_the_audit_window_contains_the_last_closed_week():
    """The audit looks at the 24 hours up to the open of the last closed candle."""
    end = last_closed_candle_open(NOW, "1w")
    stored = [MONDAY - n * WEEK for n in range(5)]
    assert await _gaps(stored, end - timedelta(hours=24), end) == []


# Closed windows (#1143) on weekly candles.

WEEK_DAYS = [MONDAY + timedelta(days=day, hours=6) for day in range(7)]


def _opens_in(start: datetime, end: datetime) -> int:
    """Candles of a complete store with start <= open time < end."""
    opens = [MONDAY - WEEK * n for n in range(-1, 20)]
    return sum(start <= opened < end for opened in opens)


@pytest.mark.parametrize("now", WEEK_DAYS, ids=lambda now: now.strftime("%a"))
def test_the_closed_window_ends_on_monday(now: datetime) -> None:
    assert closed_window_end(now, "1w") == MONDAY


def test_the_closed_window_moves_on_monday_midnight() -> None:
    assert closed_window_end(MONDAY, "1w") == MONDAY
    assert closed_window_end(MONDAY - timedelta(seconds=1), "1w") == MONDAY - WEEK


@pytest.mark.parametrize("now", WEEK_DAYS, ids=lambda now: now.strftime("%a"))
@pytest.mark.parametrize(("missing", "ratio"), [(0, 1.0), (1, 0.75)])
def test_archive_completeness_counts_closed_weeks(
    now: datetime, missing: int, ratio: float
) -> None:
    mysql = MagicMock()
    mysql.get_record_count.side_effect = lambda table, start, end, symbol: (
        _opens_in(start, end) - missing
    )
    found = update_completeness(mysql, "BTCUSDT", "1w", now - timedelta(days=30), now)
    assert found == ratio
    assert mysql.get_record_count.call_args.args[2] == MONDAY  # not the forming week


@pytest.mark.asyncio
@pytest.mark.parametrize("now", WEEK_DAYS, ids=lambda now: now.strftime("%a"))
async def test_health_completeness_counts_closed_weeks(now: datetime) -> None:
    scorer: Any = HealthScorer(MagicMock())
    scorer.candle_repo.count = AsyncMock(
        side_effect=lambda symbol, timeframe, start, end: _opens_in(start, end) - 1
    )
    scorer.candle_repo.get_latest = AsyncMock(return_value=[])
    with patch("data_manager.auditor.health_scorer.datetime") as clock:
        clock.now.return_value = now
        await scorer.calculate_health("BTCUSDT", "1w", lookback_hours=24 * 28)
    assert scorer.candle_repo.count.call_args.args[3] == MONDAY
    gauge = MONGO_CANDLES_COMPLETENESS.labels(symbol="BTCUSDT", timeframe="1w")
    assert gauge._value.get() == 0.75  # three of the four closed weeks
