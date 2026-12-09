"""One booking per fill when an order has both an order-level and per-trade fill rows (#1034).

tradeengine publishes a `filled` for an entry order from the order response (order level, the whole
quantity) and one `filled` per exchange trade from the user-data stream (`reason=user_data_stream_fill`
with a `trade_id`). When both reach the store, readers that sum every row count the order twice.
"""

from __future__ import annotations

from typing import Any

FILL_EVENT_TYPES = frozenset({"filled", "partial_fill"})
STREAM_FILL_REASON = "user_data_stream_fill"
# Float noise allowed when per-trade quantities are summed against the order quantity.
QTY_TOLERANCE = 1e-9


def _field(row: dict[str, Any], key: str) -> Any:
    value = row.get(key)
    if value is None:
        payload = row.get("payload")
        if isinstance(payload, dict):
            value = payload.get(key)
    return value


def trade_id_of(row: dict[str, Any]) -> Any:
    return _field(row, "trade_id")


def order_key(row: dict[str, Any]) -> tuple[str, str]:
    """An exchange order: Binance Futures order ids are unique per symbol only, so the symbol is part of it."""
    return (str(row.get("symbol") or ""), str(row["order_id"]))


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


def fill_qty(row: dict[str, Any]) -> float:
    for key in ("fill_qty", "fill_quantity", "qty"):
        value = row.get(key)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def order_level_remainder(
    row: dict[str, Any], per_trade_qty: float
) -> dict[str, Any] | None:
    """The part of an order-level fill not already booked by ``per_trade_qty`` of per-trade fills.

    None when the per-trade fills cover it; the row itself when none were booked; otherwise a copy with the
    quantity (and any pnl and fee, pro rata) cut to the remainder, at the order's average price.
    """
    qty = fill_qty(row)
    if per_trade_qty <= 0:
        return row
    remainder = qty - per_trade_qty
    if remainder <= QTY_TOLERANCE * max(1.0, qty):
        return None
    share = remainder / qty
    out = dict(row)
    for key in ("fill_qty", "fill_quantity", "qty"):
        if out.get(key) is not None:
            out[key] = remainder
    for key in ("pnl", "fee"):
        try:
            if out.get(key) is not None:
                out[key] = float(out[key]) * share
        except (TypeError, ValueError):
            pass
    return out


def drop_order_level_fills(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Book each fill once when an order has an order-level row and per-trade rows; keep the row order.

    Per-trade rows of the same exchange trade are kept once.
    Per order, an order-level row is dropped when its per-trade rows add up to its quantity, and cut to the
    remainder when they do not (a stream gap), so the order's quantity is booked once either way.
    """
    # One row per exchange trade: a trade stored under its pre-#1034 id and again under its trade key (the
    # legacy lookup failed at insert, ``payload.legacy_check_failed``) is booked once.
    seen_trades: set[tuple[str, str, str, str]] = set()
    unique: list[dict[str, Any]] = []
    for r in rows:
        if is_per_trade_fill(r):
            trade = (*order_key(r), str(trade_id_of(r)), str(r["event_type"]))
            if trade in seen_trades:
                continue
            seen_trades.add(trade)
        unique.append(r)
    rows = unique
    per_trade_qty: dict[tuple[str, str], float] = {}
    for r in rows:
        if is_per_trade_fill(r):
            key = order_key(r)
            per_trade_qty[key] = per_trade_qty.get(key, 0.0) + fill_qty(r)
    if not per_trade_qty:
        return rows
    out: list[dict[str, Any]] = []
    for r in rows:
        if is_order_level_fill(r) and order_key(r) in per_trade_qty:
            kept = order_level_remainder(r, per_trade_qty[order_key(r)])
            if kept is not None:
                out.append(kept)
        else:
            out.append(r)
    return out


def execution_event_id(event: Any) -> str:
    """The `execution_events` _id of an event: one per exchange trade for stream entry fills (#1034).

    A stream fill is ``symbol:order_id:trade_id:event_type`` (order ids repeat across symbols). Order-level and
    protective-exit fills (OCO and stream, same order id, different trade ids) keep the order key
    so the two publishers collapse to one doc. A replay of the same event gives the same id.
    """
    event_key = event.order_id or event.payload.get("idempotency_key")
    if not event_key:
        event_key = ":".join(
            (
                event.strategy_id,
                event.event_type,
                event.timestamp.isoformat(),
                event.reason or "",
            )
        )
    row = {
        "event_type": event.event_type,
        "order_id": event.order_id,
        "symbol": event.symbol,
        "reason": event.reason,
        "payload": event.payload,
    }
    trade_keyed = per_trade_fill_id(row)
    if trade_keyed is not None:
        return trade_keyed
    return f"{event_key}:{event.event_type}"


def per_trade_fill_id(row: dict[str, Any]) -> str | None:
    """The trade-keyed `_id` a stream entry fill row has, or would have, since #1034; None for other rows."""
    if not is_per_trade_fill(row):
        return None
    symbol, order_id = order_key(row)
    return f"{symbol}:{order_id}:{trade_id_of(row)}:{row['event_type']}"


def legacy_fill_id(row: dict[str, Any]) -> str | None:
    """The `_id` a stream entry fill row had before #1034 (``order_id:event_type``); None for other rows."""
    if not is_per_trade_fill(row):
        return None
    return f"{row['order_id']}:{row['event_type']}"
