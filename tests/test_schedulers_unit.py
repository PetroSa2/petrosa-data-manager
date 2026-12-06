"""
Unit tests for AuditScheduler and AnalyticsScheduler.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from data_manager.analytics.scheduler import AnalyticsScheduler
from data_manager.auditor.scheduler import AuditScheduler


class TestAuditScheduler:
    """Tests for AuditScheduler."""

    @pytest.fixture
    def mock_db_manager(self):
        return MagicMock()

    @pytest.fixture
    def mock_nats_client(self):
        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        client.connect = AsyncMock(return_value=True)
        client.subscribe = AsyncMock(return_value=MagicMock())
        return client

    @pytest.fixture
    def scheduler(self, mock_db_manager):
        return AuditScheduler(mock_db_manager)

    @pytest.fixture
    def scheduler_with_nats(self, mock_db_manager, mock_nats_client):
        return AuditScheduler(
            mock_db_manager,
            backfill_orchestrator=MagicMock(),
            nats_client=mock_nats_client,
        )

    @pytest.mark.asyncio
    async def test_run_audit_cycle_success(self, scheduler):
        """Test successful audit cycle with results collection."""
        # Mock gap detector, duplicate detector, and health scorer
        scheduler.gap_detector.detect_gaps = AsyncMock(return_value=[{"id": 1}])
        scheduler.duplicate_detector.detect_duplicates = AsyncMock(return_value=5)
        scheduler.health_scorer.calculate_health = AsyncMock(
            return_value=MagicMock(quality_score=95.0, completeness=100.0)
        )

        with patch("data_manager.auditor.scheduler.constants") as mock_constants:
            mock_constants.SUPPORTED_PAIRS = ["BTCUSDT"]
            mock_constants.SUPPORTED_TIMEFRAMES = ["1h"]
            mock_constants.MAX_CONCURRENT_TASKS = 2

            await scheduler.run_audit_cycle()

            # Verify detectors were called
            scheduler.gap_detector.detect_gaps.assert_called_once()
            scheduler.duplicate_detector.detect_duplicates.assert_called_once()

            # Verify counters were updated (internal state check)
            # Since we sum them up, we can't easily check internal locals,
            # but we can check the log output or just ensure it completes without error.
            assert scheduler.last_audit_time is not None

    @pytest.mark.asyncio
    async def test_run_audit_cycle_handles_errors(self, scheduler):
        """Test audit cycle handles errors in sub-tasks."""
        scheduler.gap_detector.detect_gaps = AsyncMock(
            side_effect=Exception("Audit failed")
        )

        with patch("data_manager.auditor.scheduler.constants") as mock_constants:
            mock_constants.SUPPORTED_PAIRS = ["BTCUSDT"]
            mock_constants.SUPPORTED_TIMEFRAMES = ["1h"]
            mock_constants.MAX_CONCURRENT_TASKS = 2

            await scheduler.run_audit_cycle()
            # Should not raise exception
            assert scheduler.last_audit_time is not None

    @pytest.mark.asyncio
    async def test_waits_for_leadership_then_runs_audit_cycle(self, mock_db_manager):
        election = SimpleNamespace(
            pod_id="test-pod", is_leader=False, heartbeat_interval=0.001
        )
        scheduler = AuditScheduler(mock_db_manager, leader_election=election)
        scheduler.run_audit_cycle = AsyncMock(
            side_effect=lambda: setattr(scheduler, "running", False)
        )

        with patch("data_manager.auditor.scheduler.constants") as mock_constants:
            mock_constants.ENABLE_LEADER_ELECTION = True
            mock_constants.INITIAL_STARTUP_DELAY = 0
            mock_constants.AUDIT_INTERVAL = 0
            mock_constants.ENABLE_STREAMING_GAP_DETECTION = False

            task = asyncio.create_task(scheduler.start())
            await asyncio.sleep(0.002)
            election.is_leader = True
            await asyncio.wait_for(task, timeout=1)

        scheduler.run_audit_cycle.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stop_ends_leadership_wait(self, mock_db_manager):
        election = SimpleNamespace(
            pod_id="test-pod", is_leader=False, heartbeat_interval=60
        )
        scheduler = AuditScheduler(mock_db_manager, leader_election=election)

        with patch("data_manager.auditor.scheduler.constants") as mock_constants:
            mock_constants.ENABLE_LEADER_ELECTION = True
            task = asyncio.create_task(scheduler.start())
            await asyncio.sleep(0)
            await scheduler.stop()
            await asyncio.wait_for(task, timeout=1)

        assert scheduler.running is False

    @pytest.mark.asyncio
    async def test_waits_again_after_losing_leadership(self, mock_db_manager):
        election = SimpleNamespace(
            pod_id="test-pod", is_leader=True, heartbeat_interval=0.001
        )
        scheduler = AuditScheduler(mock_db_manager, leader_election=election)
        cycle_count = 0

        async def run_cycle():
            nonlocal cycle_count
            cycle_count += 1
            if cycle_count == 1:
                election.is_leader = False
            else:
                scheduler.running = False

        scheduler.run_audit_cycle = AsyncMock(side_effect=run_cycle)

        with patch("data_manager.auditor.scheduler.constants") as mock_constants:
            mock_constants.ENABLE_LEADER_ELECTION = True
            mock_constants.INITIAL_STARTUP_DELAY = 0
            mock_constants.AUDIT_INTERVAL = 0
            mock_constants.ENABLE_STREAMING_GAP_DETECTION = False

            task = asyncio.create_task(scheduler.start())
            await asyncio.sleep(0.003)
            election.is_leader = True
            await asyncio.wait_for(task, timeout=1)

        assert cycle_count == 2


class TestAuditSchedulerStreaming:
    """Tests for AuditScheduler streaming gap detector integration."""

    @pytest.fixture
    def mock_db_manager(self):
        return MagicMock()

    @pytest.fixture
    def mock_nats_client(self):
        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        client.connect = AsyncMock(return_value=True)
        client.subscribe = AsyncMock(return_value=MagicMock())
        return client

    @pytest.mark.asyncio
    async def test_streaming_detector_initialized_when_enabled(
        self, mock_db_manager, mock_nats_client
    ):
        """When ENABLE_STREAMING_GAP_DETECTION is true, the scheduler creates a streaming detector."""
        with patch("data_manager.auditor.scheduler.constants") as mock_constants:
            mock_constants.ENABLE_STREAMING_GAP_DETECTION = True
            scheduler = AuditScheduler(mock_db_manager, nats_client=mock_nats_client)
            assert scheduler.streaming_detector is not None

    @pytest.mark.asyncio
    async def test_streaming_detector_not_initialized_when_disabled(
        self, mock_db_manager
    ):
        """When ENABLE_STREAMING_GAP_DETECTION is false, no streaming detector is created."""
        with patch("data_manager.auditor.scheduler.constants") as mock_constants:
            mock_constants.ENABLE_STREAMING_GAP_DETECTION = False
            scheduler = AuditScheduler(mock_db_manager)
            assert scheduler.streaming_detector is None

    @pytest.mark.asyncio
    async def test_get_status_includes_streaming_info(
        self, mock_db_manager, mock_nats_client
    ):
        """get_status includes streaming detector info when available."""
        with patch("data_manager.auditor.scheduler.constants") as mock_constants:
            mock_constants.ENABLE_STREAMING_GAP_DETECTION = True
            scheduler = AuditScheduler(mock_db_manager, nats_client=mock_nats_client)
            status = scheduler.get_status()
            assert "streaming_detector" in status

    @pytest.mark.asyncio
    async def test_get_status_without_streaming(self, mock_db_manager):
        """get_status does not include streaming info when detector is None."""
        with patch("data_manager.auditor.scheduler.constants") as mock_constants:
            mock_constants.ENABLE_STREAMING_GAP_DETECTION = False
            scheduler = AuditScheduler(mock_db_manager)
            status = scheduler.get_status()
            assert "streaming_detector" not in status


class TestAnalyticsScheduler:
    """Tests for AnalyticsScheduler."""

    @pytest.fixture
    def mock_db_manager(self):
        return MagicMock()

    @pytest.fixture
    def scheduler(self, mock_db_manager):
        return AnalyticsScheduler(mock_db_manager)

    @pytest.mark.asyncio
    async def test_run_analytics_cycle_success(self, scheduler):
        """Test successful analytics cycle with results collection."""
        # Mock various calculators
        scheduler.volatility_calc.calculate_volatility = AsyncMock(return_value=0.5)
        scheduler.volume_calc.calculate_volume = AsyncMock(return_value=1000.0)
        scheduler.trend_calc.calculate_trend = AsyncMock(return_value="up")
        scheduler.deviation_calc.calculate_deviation = AsyncMock(return_value=0.1)
        scheduler.seasonality_calc.calculate_seasonality = AsyncMock(return_value={})
        scheduler.regime_classifier.classify_regime = AsyncMock(return_value="bullish")
        scheduler.correlation_calc.calculate_correlation = AsyncMock(
            return_value={"BTC/ETH": 0.8}
        )

        with patch("data_manager.analytics.scheduler.constants") as mock_constants:
            mock_constants.SUPPORTED_PAIRS = ["BTCUSDT"]
            mock_constants.MAX_CONCURRENT_TASKS = 2

            await scheduler.run_analytics_cycle()

            # Verify some calculators were called
            scheduler.volatility_calc.calculate_volatility.assert_called()
            scheduler.regime_classifier.classify_regime.assert_called()
            scheduler.correlation_calc.calculate_correlation.assert_called()
            assert scheduler.volume_calc.calculate_volume.call_args_list == [
                call("BTCUSDT", "1h", window_hours=24),
                call("BTCUSDT", "1d", window_hours=168),
            ]
            assert scheduler.trend_calc.calculate_trend.call_args_list == [
                call("BTCUSDT", "1h", window_days=30),
                call("BTCUSDT", "1d", window_days=52),
            ]

    def test_spread_not_scheduled_without_depth(self, scheduler):
        """Depth is not stored, so the cycle must not run spread (dm#943)."""
        assert not hasattr(scheduler, "spread_calc")

    @pytest.mark.asyncio
    async def test_start_logs_spread_not_scheduled_once(self, scheduler, caplog):
        """start() says once that spread analytics are off (dm#943)."""

        async def stop_after_cycle():
            scheduler.running = False

        scheduler.run_analytics_cycle = AsyncMock(side_effect=stop_after_cycle)
        with (
            patch("data_manager.analytics.scheduler.asyncio.sleep", AsyncMock()),
            caplog.at_level("INFO"),
        ):
            await scheduler.start()
        msgs = [r.getMessage() for r in caplog.records]
        assert sum("Spread analytics not scheduled" in m for m in msgs) == 1


class TestAuditorNatsWiring:
    """Verify the NATS client injection choice in main.py.

    These tests assert the wiring-contract: the auditor must receive the
    wrapper (NATSClient), not the raw nats.aio.client.Client (.nc).
    """

    @pytest.mark.asyncio
    async def test_resolve_injects_wrapper_not_raw_client(self):
        """_resolve_auditor_nats_client must return the wrapper, not .nc.

        This is the only thing the fix changes.  A test that constructs
        AuditScheduler(nats_client=<autospec NATSClient>) directly proves
        nothing — it injects the correct object by hand and therefore
        passes identically before and after the fix.

        We test the selection expression itself via the helper.
        """
        from unittest.mock import create_autospec

        from data_manager.consumer.nats_client import NATSClient
        from data_manager.main import _resolve_auditor_nats_client

        # Build a stub consumer whose nats_client is an autospec NATSClient
        # and which also carries a distinct .nc attribute.
        wrapper = create_autospec(NATSClient, spec_set=True, instance=True)
        raw_client = MagicMock()  # distinct from wrapper
        stub_consumer = MagicMock()
        stub_consumer.nats_client = wrapper
        stub_consumer.nc = raw_client  # .nc is a separate object

        selected = _resolve_auditor_nats_client(stub_consumer)

        # The selected object MUST be the wrapper, NOT .nc
        assert selected is wrapper
        assert selected is not raw_client

    @pytest.mark.asyncio
    async def test_resolve_returns_none_when_no_consumer(self):
        """When consumer is None, resolution returns None."""
        from data_manager.main import _resolve_auditor_nats_client

        assert _resolve_auditor_nats_client(None) is None

    @pytest.mark.asyncio
    async def test_resolve_returns_none_when_no_nats_client_attr(self):
        """When consumer has no nats_client attr, resolution returns None."""
        from data_manager.main import _resolve_auditor_nats_client

        stub_consumer = MagicMock(spec=[])  # no nats_client attribute
        stub_consumer.nats_client = None
        assert _resolve_auditor_nats_client(stub_consumer) is None


class TestAnalyticsScheduler1dWindows:
    """dm#959: the 1d windows must cover the calculators' minimum candles."""

    @pytest.mark.asyncio
    async def test_minimum_closed_1d_candles_yield_volume_and_trend(self):
        from datetime import UTC, datetime, timedelta
        from decimal import Decimal

        from data_manager.analytics.scheduler import AnalyticsScheduler
        from data_manager.analytics.trend import MIN_TREND_CANDLES
        from data_manager.analytics.volume import MIN_VOLUME_CANDLES

        midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

        def make_repo(count):
            # Newest stored 1d candle is the day before yesterday, the shape seen
            # in production (a 6 day window returned 4 candles, 51 returned 49).
            rows = [
                {
                    "symbol": "BTCUSDT",
                    "timestamp": midnight - timedelta(days=2 + i),
                    "open": Decimal("100"),
                    "high": Decimal("110"),
                    "low": Decimal("90"),
                    "close": Decimal(100 + (i % 7)),
                    "volume": Decimal(1000 + i),
                }
                for i in range(count)
            ]

            async def get_range(symbol, timeframe, start, end, **kw):
                return [r for r in rows if start <= r["timestamp"] <= end]

            return get_range

        scheduler = AnalyticsScheduler(MagicMock())
        scheduler.volume_calc.candle_repo.get_range = make_repo(MIN_VOLUME_CANDLES)
        scheduler.trend_calc.candle_repo.get_range = make_repo(MIN_TREND_CANDLES)
        scheduler.volume_calc._insufficient_data = AsyncMock()
        scheduler.trend_calc._insufficient_data = AsyncMock()
        for name in ("volume_calc", "trend_calc"):
            getattr(scheduler, name).db_manager.mongodb_adapter.write = AsyncMock()
        for name in (
            "volatility_calc",
            "deviation_calc",
            "seasonality_calc",
            "regime_classifier",
            "correlation_calc",
        ):
            for attr in dir(getattr(scheduler, name)):
                if attr.startswith("calculate_") or attr == "classify_regime":
                    setattr(
                        getattr(scheduler, name), attr, AsyncMock(return_value=None)
                    )

        with patch("data_manager.analytics.scheduler.constants") as mock_constants:
            mock_constants.SUPPORTED_PAIRS = ["BTCUSDT"]
            mock_constants.MAX_CONCURRENT_TASKS = 2
            await scheduler.run_analytics_cycle()

        # 1h has no candles in this fixture; only 1d must not report a shortfall.
        for calc in (scheduler.volume_calc, scheduler.trend_calc):
            assert [
                c for c in calc._insufficient_data.call_args_list if c.args[1] == "1d"
            ] == []
        writes = scheduler.volume_calc.db_manager.mongodb_adapter.write.call_args_list
        assert sorted(w.args[1] for w in writes) == [
            "analytics_BTCUSDT_trend",
            "analytics_BTCUSDT_volume",
        ]
