"""Count a pnl event once when a rollout stored it in both id forms (#1034).

During a data-manager rollout old pods store a fill's pnl event under ``decision:kind:timestamp_micros`` (no
``payload.execution_event_id``) and new pods under that key plus a source digest. Both rows can then be in
``pnl_events``, and a reader that sums ``realized_pnl_usd`` would count the fill twice.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

#: Fields that must match exactly for a legacy row and a source-linked row to be one event.
MATCH_FIELDS = (
    "strategy_id",
    "order_id",
    "position_id",
    "realized_pnl_usd",
    "unrealized_pnl_usd",
)


def _payload(row: dict[str, Any]) -> dict[str, Any]:
    payload = row.get("payload")
    return payload if isinstance(payload, dict) else {}


def _instant(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _group_key(row: dict[str, Any]) -> tuple[Any, Any, Any]:
    return (row.get("decision_id"), row.get("pnl_kind"), _instant(row.get("timestamp")))


def _match(row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(row.get(field) for field in MATCH_FIELDS)


def drop_rollout_duplicates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop a legacy pnl row that a source-linked row of the same event already counts; keep the row order.

    Among rows sharing (decision_id, pnl_kind, timestamp), a row without ``execution_event_id`` is dropped when
    an unpaired row with one matches it on every ``MATCH_FIELDS`` value (one legacy row per linked row). Rows
    whose fields differ are different fills and are all kept. A linked row flagged ``legacy_ambiguous_reason:
    lookup_failed`` never pairs: its store-time check did not run. An unlinked row flagged ``legacy_ambiguous``
    (any reason) is never dropped: it was stored on purpose next to a possible twin, so it is kept as written.
    """
    linked: dict[tuple[Any, ...], int] = {}
    for row in rows:
        payload = _payload(row)
        if payload.get("execution_event_id") and (
            payload.get("legacy_ambiguous_reason") != "lookup_failed"
        ):
            key = (*_group_key(row), *_match(row))
            linked[key] = linked.get(key, 0) + 1
    if not linked:
        return rows
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = _payload(row)
        if not payload.get("execution_event_id") and not payload.get(
            "legacy_ambiguous"
        ):
            key = (*_group_key(row), *_match(row))
            if linked.get(key, 0) > 0:
                linked[key] -= 1
                continue
        out.append(row)
    return out
