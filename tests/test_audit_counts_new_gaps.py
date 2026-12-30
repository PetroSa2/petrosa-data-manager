"""The audit gap counter adds a gap once, however many audits find it again."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import constants
from data_manager.auditor.health_scorer import MONGO_CANDLES_COMPLETENESS
from data_manager.auditor.scheduler import AuditScheduler, audit_gaps_detected

pytestmark = pytest.mark.asyncio

STEP = timedelta(minutes=5)
NOW = datetime(2026, 12, 30, 12, 7, tzinfo=UTC)
NOON = datetime(2026, 12, 30, 12, tzinfo=UTC)


class Klines:
    """The MongoDB reads of a 5m collection."""

    def __init__(self) -> None:
        first = NOON - timedelta(hours=30)
        self.docs = {
            first + STEP * i: self.candle(first + STEP * i) for i in range(600)
        }
        self.now = NOW

    @staticmethod
    def candle(opened: datetime, **changed: Any) -> dict[str, Any]:
        prices = dict.fromkeys(
            ("open_price", "high_price", "low_price", "close_price"), "100"
        )
        return {
            "symbol": "BTCUSDT",
            "interval": "5m",
            "timestamp": opened,
            "volume": "1",
            **prices,
            **changed,
        }

    def remove(self, start: datetime, count: int) -> None:
        for i in range(count):
            del self.docs[start + STEP * i]

    def add(self, start: datetime, count: int) -> None:
        for i in range(count):
            self.docs[start + STEP * i] = self.candle(start + STEP * i)

    def _between(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        # A candle is stored once it has closed.
        last = self.now - STEP
        return [
            dict(doc)
            for opened, doc in sorted(self.docs.items())
            if start <= opened < end and opened <= last
        ]

    async def query_range(
        self, _collection: str, start: datetime, end: datetime, *_: Any, **__: Any
    ) -> list[dict[str, Any]]:
        return self._between(start, end)

    async def get_record_count(
        self, _collection: str, start: datetime, end: datetime, *_: Any
    ) -> int:
        return len(self._between(start, end))


class Audits:
    """Runs audits on a clock and reports what each one added to the counter."""

    def __init__(self, klines: Klines) -> None:
        self.klines = klines
        self.new_scheduler()

    def new_scheduler(self) -> None:
        database = MagicMock()
        database.mongodb_adapter = self.klines
        scheduler: Any = AuditScheduler(database)
        scheduler.duplicate_detector.detect_duplicates = AsyncMock(return_value=0)
        scheduler.gap_detector.audit_repo.log_gap = AsyncMock()
        scheduler.health_scorer.candle_repo.get_latest = AsyncMock(return_value=[])
        self.scheduler = scheduler

    async def run(self, count: int = 1) -> list[float]:
        added = []
        counter = audit_gaps_detected.labels(symbol="BTCUSDT", timeframe="5m")
        for _ in range(count):
            before = counter._value.get()
            with (
                patch("data_manager.auditor.scheduler.datetime") as scheduler_clock,
                patch("data_manager.auditor.gap_detector.datetime") as gap_clock,
                patch("data_manager.auditor.health_scorer.datetime") as health_clock,
            ):
                for clock in (scheduler_clock, gap_clock, health_clock):
                    clock.now.return_value = self.klines.now
                await self.scheduler.run_audit_cycle()
            added.append(counter._value.get() - before)
            self.klines.now += STEP
        return added


@pytest.fixture
def audits() -> Iterator[Audits]:
    with (
        patch.object(constants, "SUPPORTED_PAIRS", ["BTCUSDT"]),
        patch.object(constants, "SUPPORTED_INTERVALS", ["5m"]),
        patch.object(constants, "CANDLE_DATABASE_TYPE", "mongodb"),
        patch.object(constants, "ENABLE_AUTO_BACKFILL", False),
    ):
        yield Audits(Klines())


async def test_a_complete_store_has_no_gap_while_a_candle_forms(audits: Audits) -> None:
    assert await audits.run(5) == [0, 0, 0, 0, 0]


async def test_a_gap_that_lasts_is_counted_once(audits: Audits) -> None:
    audits.klines.remove(NOON - timedelta(hours=6), 3)
    assert await audits.run(24) == [1] + [0] * 23


async def test_a_gap_is_not_counted_again_while_it_leaves_the_window(
    audits: Audits,
) -> None:
    audits.klines.remove(NOON - timedelta(hours=23, minutes=30), 12)
    assert await audits.run(24) == [1] + [0] * 23
    assert audits.scheduler._open_gaps[("BTCUSDT", "5m")] == []


async def test_an_outage_that_goes_on_is_one_gap(audits: Audits) -> None:
    audits.klines.remove(NOON - timedelta(minutes=30), 18)  # ends at 13:00
    added = await audits.run(20)
    assert audits.klines.now > NOON + timedelta(hours=1)
    assert added == [1] + [0] * 19


async def test_a_partly_filled_gap_is_not_new(audits: Audits) -> None:
    start = NOON - timedelta(hours=6)
    audits.klines.remove(start, 9)
    assert await audits.run() == [1]
    audits.klines.add(start + STEP * 4, 1)  # leaves a gap on both sides
    assert await audits.run(2) == [0, 0]
    assert len(audits.scheduler._open_gaps[("BTCUSDT", "5m")]) == 2


async def test_every_new_gap_is_counted(audits: Audits) -> None:
    first, second = NOON - timedelta(hours=6), NOON - timedelta(hours=3)
    audits.klines.remove(first, 1)
    assert await audits.run(2) == [1, 0]
    audits.klines.remove(second, 1)
    audits.klines.remove(second + STEP * 2, 1)
    assert await audits.run(2) == [2, 0]
    audits.klines.add(first, 1)
    assert await audits.run() == [0]
    audits.klines.remove(first, 1)  # missing again after it was filled
    assert await audits.run(2) == [1, 0]


async def test_a_new_leader_counts_an_open_gap_once(audits: Audits) -> None:
    audits.klines.remove(NOON - timedelta(hours=6), 1)
    assert await audits.run(2) == [1, 0]
    audits.new_scheduler()
    assert await audits.run(2) == [1, 0]


async def test_an_invalid_stored_candle_is_one_gap_beside_full_completeness(
    audits: Audits,
) -> None:
    """Completeness counts the stored row, the gap check leaves the bad row out."""
    opened = NOON - timedelta(hours=6)
    audits.klines.docs[opened] = Klines.candle(opened, low_price="0")
    assert await audits.run(24) == [1] + [0] * 23
    ratio = MONGO_CANDLES_COMPLETENESS.labels(symbol="BTCUSDT", timeframe="5m")
    assert ratio._value.get() == 1.0


async def test_the_series_exists_before_the_first_gap(audits: Audits) -> None:
    with patch.object(constants, "SUPPORTED_PAIRS", ["NOGAPUSDT"]):
        audits.klines.docs = {}
        audits.scheduler.gap_detector.detect_gaps = AsyncMock(return_value=[])
        await audits.scheduler.run_audit_cycle()
    assert ("NOGAPUSDT", "5m") in audit_gaps_detected._metrics
