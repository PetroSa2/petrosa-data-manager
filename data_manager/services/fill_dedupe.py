"""One booking per fill when an order has both an order-level and per-trade fill rows (#1034).

tradeengine publishes a `filled` for an entry order from the order response (order level, the whole
quantity) and one `filled` per exchange trade from the user-data stream (`reason=user_data_stream_fill`
with a `trade_id`). When both reach the store, readers that sum every row count the order twice.
"""

from __future__ import annotations

from typing import Any

FILL_EVENT_TYPES = frozenset({"filled", "partial_fill"})
POSITION_CLOSED = "position_closed"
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
    """The `execution_events` _id of an event (#1034).

    Binance Futures order ids are unique per symbol only, so a fill with an order id and a symbol is scoped by
    symbol: a stream entry fill is ``symbol:order_id:trade_id:event_type`` (one per exchange trade), any other
    fill ``symbol:order_id:event_type`` (OCO and stream exit legs of one order still collapse to one doc).
    A ``position_closed`` of an order is scoped by its position (see ``scoped_close_id``, #1161).
    Other events keep ``order_id:event_type``. A replay of the same event gives the same id.
    """
    row = {
        "event_type": event.event_type,
        "order_id": event.order_id,
        "symbol": event.symbol,
        "reason": event.reason,
        "payload": event.payload,
    }
    scoped = scoped_fill_id(row) or scoped_close_id(row)
    if scoped is not None:
        return scoped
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
    return f"{event_key}:{event.event_type}"


def scoped_fill_id(row: dict[str, Any]) -> str | None:
    """The symbol-scoped `_id` a fill row has, or would have, since #1034; None when it has no such id."""
    if row.get("event_type") not in FILL_EVENT_TYPES or not row.get("order_id"):
        return None
    symbol, order_id = order_key(row)
    if not symbol:
        return None
    if is_per_trade_fill(row):
        return f"{symbol}:{order_id}:{trade_id_of(row)}:{row['event_type']}"
    return f"{symbol}:{order_id}:{row['event_type']}"


def scoped_close_id(row: dict[str, Any]) -> str | None:
    """The `_id` of a ``position_closed`` row since #1161; None for a row that keeps its old id.

    ``symbol:order_id:position:trade_id:position_closed``, without the symbol or the trade id when the event has
    none (tradeengine sends neither today). One exit order can close several positions, so each keeps its event.
    ``position`` is the ``entry_order_id``, else the ``position_id``; with neither the row keeps its old id. Two
    tradeengine modules publish each close. After a restart one of them has no ``position_id``, and their
    ``idempotency_key`` values always differ, but both carry the entry order id of the position.
    shortcut: several closes of one position by one order share an id while the event has no trade id.
    """
    keys = _close_keys(row)
    if not keys:
        return None
    symbol, order_id, trade_id, _, position = keys[0]
    parts = (symbol, order_id, position, trade_id, POSITION_CLOSED)
    return ":".join(part for part in parts if part)


def _close_keys(row: dict[str, Any]) -> list[tuple[str, str, str, str, str]]:
    """What names the position a ``position_closed`` row closed, best first: two rows sharing one are one close."""
    if row.get("event_type") != POSITION_CLOSED or not row.get("order_id"):
        return []
    symbol, order_id = order_key(row)
    trade_id = trade_id_of(row)
    trade = "" if trade_id is None else str(trade_id)
    return [
        (symbol, order_id, trade, name, str(value))
        for name in ("entry_order_id", "position_id")
        if (value := _field(row, name)) not in (None, "")
    ]


def drop_repeated_closes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep each ``position_closed`` once when it is stored under two ids (#1161).

    That happens when the old id could not be looked up at insert (``payload.legacy_check_failed``), when pods of
    the old and the new version store the same event during a rollout, or when only one copy of a close has an
    ``entry_order_id``.
    """
    seen: set[tuple[str, str, str, str, str]] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        keys = _close_keys(row)
        repeated = not seen.isdisjoint(keys)
        seen.update(keys)
        if not repeated:
            out.append(row)
    return out


def close_copy(event: Any) -> dict[str, dict[str, float | None]]:
    """What one copy of a ``position_closed`` says, under the name of the copy (#1165).

    tradeengine publishes each close twice. Only the copy of the positions row (``record_position_close``) has
    ``pnl_from_exchange`` in its body; any other event counts as the copy of the strategy position.
    """
    name = "row" if "pnl_from_exchange" in event.payload else "strategy"
    return {name: {"pnl": event.pnl, "fee": event.fee}}


def close_values(
    copies: dict[str, dict[str, float | None]],
) -> tuple[float | None, float | None]:
    """The ``(pnl, fee)`` of a close from the copies known so far, the same in any order of arrival (#1165).

    The strategy copy's profit is used when it is known, because the row copy's adds up all closes of the row.
    The strategy copy has already taken off a fee it knows; the row copy never has. The result is after the fee.
    shortcut: a fee in another asset than USDT is taken off as if it were USDT, and not by the strategy copy; the
    event does not name the asset until PetroSa2/petrosa-tradeengine#1034.
    """
    strategy = copies.get("strategy") or {}
    row = copies.get("row") or {}
    pnl, fee = strategy.get("pnl"), strategy.get("fee")
    after_fee = pnl is not None and fee is not None
    if pnl is None and row.get("pnl") is not None:
        pnl, fee = row["pnl"], row.get("fee") if row.get("fee") is not None else fee
    elif fee is None:
        fee = row.get("fee")
    if pnl is not None and fee is not None and not after_fee:
        pnl = round(pnl - fee, 8)  # the scale of the MySQL column
    return pnl, fee


def legacy_event_id(row: dict[str, Any]) -> str | None:
    """The `_id` a scoped row had before #1034 (fills) or #1161 (closes): ``order_id:event_type``.

    None for a row whose id did not change.
    """
    if scoped_fill_id(row) is None and scoped_close_id(row) is None:
        return None
    return f"{row['order_id']}:{row['event_type']}"


def same_legacy_event(legacy: Any, row: dict[str, Any]) -> bool:
    """True when ``legacy`` (stored under the old id) is the same event as ``row``.

    A close: the same symbol, trade, and entry order or position; the old id kept only the first position an
    order closed.
    A fill: same symbol and same kind; for stream fills also the same trade. A legacy row of another trade, or of
    the other kind (the old key kept only one of them), is not, so the fill the old key dropped is stored now.
    """
    if not isinstance(legacy, dict):
        return False
    close_keys = _close_keys(row)
    if close_keys:
        return not set(close_keys).isdisjoint(_close_keys(legacy))
    if str(legacy.get("symbol") or "") != str(row.get("symbol") or ""):
        return False
    if is_per_trade_fill(legacy) != is_per_trade_fill(row):
        return False
    return not is_per_trade_fill(row) or str(trade_id_of(legacy)) == str(
        trade_id_of(row)
    )
