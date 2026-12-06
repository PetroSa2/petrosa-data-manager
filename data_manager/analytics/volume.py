"""
Volume metrics calculator.
"""

import logging
from datetime import datetime, timedelta, timezone

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017
from decimal import Decimal

import pandas as pd

from data_manager.analytics.base import BaseCalculator
from data_manager.analytics.sanitize import safe_decimal
from data_manager.db.database_manager import DatabaseManager
from data_manager.db.repositories import CandleRepository
from data_manager.models.analytics import MetricMetadata, VolumeMetrics

logger = logging.getLogger(__name__)

# Fewest candles a volume calculation accepts (scheduler window sizing uses it).
MIN_VOLUME_CANDLES = 5


def _required_decimal(value: object, context: str) -> Decimal:
    """safe_decimal wrapper for VolumeMetrics' non-Optional Decimal fields."""
    return safe_decimal(value, default=Decimal("0"), context=context) or Decimal("0")


class VolumeCalculator(BaseCalculator):
    """Calculates volume metrics from candle data."""

    def __init__(self, db_manager: DatabaseManager):
        """
        Initialize volume calculator.

        Args:
            db_manager: Database manager instance
        """
        self.db_manager = db_manager
        self.candle_repo = CandleRepository(
            db_manager.mysql_adapter, db_manager.mongodb_adapter
        )

    async def calculate_volume(
        self,
        symbol: str,
        timeframe: str,
        window_hours: int = 24,
    ) -> VolumeMetrics | None:
        """
        Calculate volume metrics for a symbol.

        Args:
            symbol: Trading pair symbol
            timeframe: Timeframe (e.g., '1h', '1d')
            window_hours: Window size in hours

        Returns:
            VolumeMetrics or None if insufficient data
        """
        try:
            # Fetch candles from MongoDB
            end = datetime.now(UTC)
            start = end - timedelta(hours=window_hours)
            candles = await self.candle_repo.get_range(symbol, timeframe, start, end)

            if len(candles) < MIN_VOLUME_CANDLES:  # Need minimum data points
                await self._insufficient_data(
                    symbol,
                    timeframe,
                    len(candles),
                    MIN_VOLUME_CANDLES,
                    int(window_hours / 24) + 1,
                    calculator_name="volume",
                )
                return None

            # Convert to DataFrame
            df = pd.DataFrame(candles)

            # Convert Decimal to float
            df["volume"] = df["volume"].apply(
                lambda x: float(x) if isinstance(x, Decimal) else float(str(x))
            )

            # Total volume
            total_volume = df["volume"].sum()

            # Volume moving averages
            sma_window = min(20, len(df))
            volume_sma = df["volume"].rolling(window=sma_window).mean().iloc[-1]
            volume_ema = df["volume"].ewm(span=sma_window).mean().iloc[-1]

            # Volume delta (approximation - would need buy/sell data for accuracy)
            volume_delta = 0.0  # TODO: Calculate from trade data

            # Volume spike ratio (current vs baseline)
            current_volume = df["volume"].iloc[-1]
            baseline_volume = df["volume"].median()
            volume_spike_ratio = (
                current_volume / baseline_volume if baseline_volume > 0 else 1.0
            )

            # Create metadata
            metadata = MetricMetadata(
                method="aggregation",
                window=f"{window_hours}h",
                parameters={"sma_window": sma_window},
                completeness=100.0,  # Assume complete for now
                computed_at=datetime.now(UTC),
            )

            # Create metrics object. Rolling/EWM means over a window that
            # contains any NaN volume samples (missing/malformed candles)
            # yield NaN -- sanitize every computed field before it reaches
            # the Pydantic model (#315).
            metrics = VolumeMetrics(
                symbol=symbol,
                timeframe=timeframe,
                total_volume=_required_decimal(
                    total_volume, f"{symbol} {timeframe} total_volume"
                ),
                volume_sma=_required_decimal(
                    volume_sma, f"{symbol} {timeframe} volume_sma"
                ),
                volume_ema=_required_decimal(
                    volume_ema, f"{symbol} {timeframe} volume_ema"
                ),
                volume_delta=_required_decimal(
                    volume_delta, f"{symbol} {timeframe} volume_delta"
                ),
                volume_spike_ratio=_required_decimal(
                    volume_spike_ratio, f"{symbol} {timeframe} volume_spike_ratio"
                ),
                metadata=metadata,
            )

            # Store in MongoDB
            collection = f"analytics_{symbol}_volume"
            await self.db_manager.mongodb_adapter.write([metrics], collection)

            logger.info(
                f"Volume calculated for {symbol} {timeframe}: "
                f"total={total_volume:.2f}, sma={volume_sma:.2f}"
            )

            return metrics

        except Exception as e:
            logger.error(
                f"Error calculating volume for {symbol} {timeframe}: {e}",
                exc_info=True,
            )
            return None
