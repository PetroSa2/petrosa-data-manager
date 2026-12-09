"""One booking per fill when an order has both an order-level and per-trade fill rows (#1034).

tradeengine publishes a `filled` for an entry order from the order response (order level, the whole
quantity) and one `filled` per exchange trade from the user-data stream (`reason=user_data_stream_fill`
with a `trade_id`). When both reach the store, readers that sum every row count the order twice.
"""

from __future__ import annotations

from typing import Any

FILL_EVENT_TYPES = frozenset({"filled", "partial_fill"})
STREAM_FILL_REASON = "user_data_stream_fill"


def _field(row: dict[str, Any], key: str) -> Any:
    value = row.get(key)
    if value is None:
        payload = row.get("payload")
        if isinstance(payload, dict):
            value = payload.get(key)
    return value


def trade_id_of(row: dict[str, Any]) -> Any:
    return _field(row, "trade_id")


def _entry_fill(row: dict[str, Any]) -> bool:
    return (
        row.get("event_type") in FILL_EVENT_TYPES
        and bool(row.get("order_id"))
        and not _field(row, "reduce_only")
    )


def is_per_trade_fill(row: dict[str, Any]) -> bool:
    """A stream entry fill keyed by its exchange trade id."""
    return (
        _entry_fill(row)
        and row.get("reason") == STREAM_FILL_REASON
        and trade_id_of(row) not in (None, "")
    )


def is_order_level_fill(row: dict[str, Any]) -> bool:
    """An entry fill for the whole order, not tied to one exchange trade."""
    return _entry_fill(row) and row.get("reason") != STREAM_FILL_REASON


def drop_order_level_fills(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the order-level fill rows of every order that also has per-trade fill rows; keep the order."""
    per_trade_orders = {str(r["order_id"]) for r in rows if is_per_trade_fill(r)}
    if not per_trade_orders:
        return rows
    return [
        r
        for r in rows
        if not (is_order_level_fill(r) and str(r["order_id"]) in per_trade_orders)
    ]
