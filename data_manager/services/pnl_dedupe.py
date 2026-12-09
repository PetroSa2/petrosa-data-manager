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

    The store flags a row ``legacy_ambiguous`` whenever a row of the other id form shares its decision, kind
    and instant, so in a rollout both rows of a doubled fill carry or face that flag, whichever pod stored
    first. The flag alone therefore proves nothing; this rule decides at read time.

    A legacy row (no ``execution_event_id``) is the same fill as a linked row when, among rows sharing
    (decision_id, pnl_kind, timestamp), exactly one linked row matches it on every ``MATCH_FIELDS`` value.
    That proven legacy row is dropped and the linked row counts, whatever their ``legacy_ambiguous`` flags.
    It stays counted (truly ambiguous) when:

    * its fields match no linked row (a different fill), or
    * two or more linked rows match it (it cannot be told which fill it doubles), or
    * either row is flagged ``legacy_ambiguous_reason: lookup_failed`` (the store check never ran).

    The old id form allows one legacy row per (decision_id, pnl_kind, timestamp), so each pairs at most once.
    """
    candidates: dict[tuple[Any, ...], list[int]] = {}
    for index, row in enumerate(rows):
        payload = _payload(row)
        if payload.get("execution_event_id") and not _lookup_failed(payload):
            key = (*_group_key(row), *_match(row))
            candidates.setdefault(key, []).append(index)
    if not candidates:
        return rows
    paired: set[int] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = _payload(row)
        if not payload.get("execution_event_id") and not _lookup_failed(payload):
            matches = candidates.get((*_group_key(row), *_match(row)), [])
            if len(matches) == 1 and matches[0] not in paired:
                paired.add(matches[0])
                continue
        out.append(row)
    return out


def _lookup_failed(payload: dict[str, Any]) -> bool:
    return payload.get("legacy_ambiguous_reason") == "lookup_failed"
