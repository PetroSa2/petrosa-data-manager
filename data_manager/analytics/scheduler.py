"""
Analytics scheduler for periodic metric computation.
"""

import asyncio
import logging

import constants
from data_manager.analytics.correlation import CorrelationCalculator
from data_manager.analytics.deviation import DeviationCalculator
from data_manager.analytics.regime import RegimeClassifier
from data_manager.analytics.seasonality import SeasonalityCalculator
from data_manager.analytics.trend import MIN_TREND_CANDLES, TrendCalculator
from data_manager.analytics.volatility import VolatilityCalculator
from data_manager.analytics.volume import MIN_VOLUME_CANDLES, VolumeCalculator
from data_manager.db.database_manager import DatabaseManager

logger = logging.getLogger(__name__)

DAILY_WINDOW_MARGIN_DAYS = 2


class AnalyticsScheduler:
    """
    Schedules and orchestrates periodic analytics computation.

    Runs metric calculators for all symbols and timeframes.
    """

    def __init__(self, db_manager: DatabaseManager, backfill_trigger=None):
        """
        Initialize analytics scheduler.

        Args:
            db_manager: Database manager instance
            backfill_trigger: Optional BackfillTrigger to wire into calculators
        """
        self.db_manager = db_manager
        self.backfill_trigger = backfill_trigger
        self.volatility_calc = VolatilityCalculator(db_manager)
        self.volume_calc = VolumeCalculator(db_manager)
        self.trend_calc = TrendCalculator(db_manager)
        self.deviation_calc = DeviationCalculator(db_manager)
        self.seasonality_calc = SeasonalityCalculator(db_manager)
        self.correlation_calc = CorrelationCalculator(db_manager)
        self.regime_classifier = RegimeClassifier(db_manager)
        self.running = False

        # Wire backfill trigger to all calculators that inherit from BaseCalculator
        for calc in (
            self.volatility_calc,
            self.volume_calc,
            self.trend_calc,
            self.deviation_calc,
            self.seasonality_calc,
        ):
            calc.backfill_trigger = backfill_trigger

    async def start(self) -> None:
        """Start the analytics scheduler."""
        self.running = True
        logger.info(
            f"Analytics scheduler starting (delaying {constants.INITIAL_STARTUP_DELAY}s)"
        )

        # Give the service time to stabilize and pass health checks before starting cycles
        await asyncio.sleep(constants.INITIAL_STARTUP_DELAY)

        logger.info("Analytics scheduler active")
        # Depth snapshots are not persisted (message_handler._handle_depth), so
        # spread analytics have no input and are not scheduled.
        logger.info("Spread analytics not scheduled: depth snapshots are not stored")

        while self.running:
            try:
                await self.run_analytics_cycle()
                await asyncio.sleep(constants.ANALYTICS_INTERVAL)
            except Exception as e:
                logger.warning(
                    f"Analytics cycle failed: {e}. Will retry in {constants.ANALYTICS_INTERVAL}s"
                )
                await asyncio.sleep(30)  # Short backoff on error

        logger.info("Analytics scheduler stopped")

    async def stop(self) -> None:
        """Stop the analytics scheduler."""
        self.running = False

    async def run_analytics_cycle(self) -> None:
        """Run a single analytics cycle for all symbols and timeframes."""
        logger.info("Starting analytics cycle")

        semaphore = asyncio.Semaphore(constants.MAX_CONCURRENT_TASKS)

        async def calculate_symbol_metrics(symbol):
            async with semaphore:
                count = 0
                # Focus on higher timeframes for analytics (1h, 1d)
                for timeframe in ["1h", "1d"]:
                    try:
                        # 1d: the window returns two candles fewer than its days
                        # (the open current day and the partial oldest day), so
                        # add DAILY_WINDOW_MARGIN_DAYS to the calculator minimum.
                        volume_window_hours = (
                            24 * (MIN_VOLUME_CANDLES + DAILY_WINDOW_MARGIN_DAYS)
                            if timeframe == "1d"
                            else 24
                        )
                        trend_window_days = (
                            MIN_TREND_CANDLES + DAILY_WINDOW_MARGIN_DAYS
                            if timeframe == "1d"
                            else 30
                        )

                        # Calculate volatility
                        volatility = await self.volatility_calc.calculate_volatility(
                            symbol, timeframe, window_days=30
                        )
                        if volatility:
                            count += 1

                        # Calculate volume
                        volume = await self.volume_calc.calculate_volume(
                            symbol, timeframe, window_hours=volume_window_hours
                        )
                        if volume:
                            count += 1

                        # Calculate trend
                        trend = await self.trend_calc.calculate_trend(
                            symbol, timeframe, window_days=trend_window_days
                        )
                        if trend:
                            count += 1

                        # Calculate deviation
                        deviation = await self.deviation_calc.calculate_deviation(
                            symbol, timeframe, window_days=30
                        )
                        if deviation:
                            count += 1

                        # Calculate seasonality (only for 1h timeframe to avoid overload)
                        if timeframe == "1h":
                            seasonality = (
                                await self.seasonality_calc.calculate_seasonality(
                                    symbol, timeframe, window_days=90
                                )
                            )
                            if seasonality:
                                count += 1

                    except Exception as e:
                        logger.warning(
                            f"Error calculating analytics for {symbol} {timeframe}: {e}"
                        )

                # Classify market regime (uses computed metrics)
                try:
                    regime = await self.regime_classifier.classify_regime(symbol, "1h")
                    if regime:
                        count += 1
                except Exception as e:
                    logger.warning(f"Error classifying regime for {symbol}: {e}")

                return count

        # Calculate analytics for each supported symbol in parallel
        tasks = [
            calculate_symbol_metrics(symbol) for symbol in constants.SUPPORTED_PAIRS
        ]
        results = await asyncio.gather(*tasks)
        metrics_calculated = sum(results)

        # Calculate cross-market correlation (all pairs together, 1h timeframe)
        try:
            correlations = await self.correlation_calc.calculate_correlation(
                constants.SUPPORTED_PAIRS, "1h", window_days=30
            )
            if correlations:
                metrics_calculated += len(correlations)
        except Exception as e:
            logger.warning(f"Error calculating correlations: {e}")

        logger.info(
            f"Analytics cycle complete: calculated {metrics_calculated} metrics"
        )
