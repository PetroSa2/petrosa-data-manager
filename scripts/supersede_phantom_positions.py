#!/usr/bin/env python3
"""Supersede pre-store phantom open positions through the audited ledger API (petrosa-data-manager#885).

The MySQL ``positions`` history still reads hundreds of July–September rows as ``open``. They predate
the Mongo trading-state store, so nothing ever closed them. A row is superseded only when both hold:

- it was created before ``--cutoff`` (default 2026-10-01, before the trading-state store), and
- the exchange holds **no** position on its symbol and side (``GET /api/v1/ledger/positions-tieout``
  reports ``exchange_quantity == 0`` for that pair), **or** the pair's post-cutoff rows, every one
  ``open``, created before the snapshot and open in the live trading-state store, add up exactly to
  the exchange quantity.

Every other open row is kept and listed with the reason. Nothing is written without ``--apply``. With
``--apply``, each superseded row gets a ``dry_run`` adjustment (``POST /api/v1/ledger/adjustments``)
followed by ``POST /api/v1/ledger/positions/supersede`` referencing it, so the hash-chained
``ledger_adjustments`` table holds an audit pair per row. No SQL, no P&L rewrite.

Usage (from a host that reaches data-manager, e.g. a port-forward)::

    python scripts/supersede_phantom_positions.py --dm-url http://127.0.0.1:18081 --out plan.json
    python scripts/supersede_phantom_positions.py --dm-url ... --apply --plan plan.json --approved-by <who>

``--apply`` re-plans and applies only if the fresh plan supersedes exactly the rows of the reviewed
``--plan``; it stops at the first failure. ``DM_SERVICE_NAME``/``DM_SERVICE_TOKEN`` are sent as the gateway identity when both are set.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

# The repository's own audit "before" fields (ledger_adjustments_repository.MONEY_COLUMNS).
MONEY_COLUMNS = (
    "pnl",
    "pnl_pct",
    "pnl_after_fees",
    "commission_total",
    "final_commission",
    "entry_price",
    "exit_price",
    "quantity",
)
OPEN_STATUSES = ("open", "partially_closed")
REASON_CODE = "phantom_superseded"
DEFAULT_CUTOFF = "2026-10-01"


@dataclass
class Decision:
    id: int
    position_id: str
    symbol: str
    position_side: str
    status: str
    created_at: str
    quantity: str
    entry_order_id: str | None
    action: str  # "supersede" or "keep"
    reason: str
    evidence: str


def _decimal_text(value: Any) -> str:
    """The repository's form of a stored decimal: ``format(Decimal, "f")``."""
    try:
        return format(Decimal(str(value)), "f")
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"not a decimal: {value!r}") from exc


def _exchange_quantities(tieout: dict[str, Any]) -> dict[tuple[str, str], Decimal]:
    """Exchange quantity per (symbol, side) for every pair the tie-out compared."""
    quantities: dict[tuple[str, str], Decimal] = {}
    for item in tieout.get("quantity_mismatches") or []:
        quantities[(item["symbol"], item["position_side"])] = Decimal(
            str(item["exchange_quantity"])
        )
    for item in tieout.get("phantom_rows") or []:
        quantities.setdefault((item["symbol"], item["position_side"]), Decimal("0"))
    return quantities


def _created_ms(row: dict[str, Any]) -> int | None:
    created = str(row.get("created_at") or "")
    try:
        when = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)  # noqa: UP017 (ops box runs Python 3.9)
    return int(when.timestamp() * 1000)


def _accounted_pairs(
    open_rows: list[dict[str, Any]],
    cutoff: str,
    as_of: Any,
    live_ids: set[str] | None,
) -> dict[tuple[str, str], Decimal]:
    """Per held pair, the quantity of its post-cutoff rows, only where that sum is trustworthy.

    A pair is left out when any post-cutoff row was created after the snapshot (the snapshot
    could not include it), is ``partially_closed`` (its ``quantity`` may be the original size),
    or is not open in the live trading-state store (``live_ids``): a stale-open recent row could
    stand in for a truly open old row of the same size (review of #930).
    """
    sums: dict[tuple[str, str], Decimal] = {}
    refused: set[tuple[str, str]] = set()
    for row in open_rows:
        created = str(row.get("created_at") or "")
        if (
            row.get("status") not in OPEN_STATUSES
            or not created
            or created[:10] < cutoff
        ):
            continue
        key = (row["symbol"], row["position_side"])
        created_ms = _created_ms(row)
        if (
            row.get("status") != "open"
            or created_ms is None
            or not isinstance(as_of, int)
            or created_ms > as_of
            or live_ids is None
            or not row.get("position_id")
            or str(row.get("position_id")) not in live_ids
        ):
            refused.add(key)
            continue
        sums[key] = sums.get(key, Decimal("0")) + Decimal(str(row.get("quantity")))
    return {key: total for key, total in sums.items() if key not in refused}


def plan_supersessions(
    open_rows: list[dict[str, Any]],
    tieout: dict[str, Any],
    cutoff: str = DEFAULT_CUTOFF,
    live_ids: set[str] | None = None,
) -> list[Decision]:
    """Decide every open ledger row; supersede only pre-cutoff rows the exchange evidence rules out.

    A pre-cutoff row is superseded when the exchange holds nothing on its pair, or when the pair's
    post-cutoff open rows add up **exactly** to the exchange quantity, so the live position is
    fully accounted for without it (#885 follow-up). Any other held pair keeps all its rows.
    """
    if tieout.get("incomplete") is not False:
        raise ValueError("positions tie-out is incomplete; refusing to decide anything")
    as_of = tieout.get("as_of_ms")
    quantities = _exchange_quantities(tieout)
    recent = _accounted_pairs(open_rows, cutoff, as_of, live_ids)
    decisions: list[Decision] = []
    for row in sorted(open_rows, key=lambda r: (str(r.get("created_at")), r["id"])):
        if row.get("status") not in OPEN_STATUSES:
            continue
        key = (row["symbol"], row["position_side"])
        created = str(row.get("created_at") or "")
        exchange = quantities.get(key)
        if exchange is None:
            action, reason = "keep", "pair_not_in_tieout"
            evidence = f"positions-tieout as_of_ms={as_of} has no entry for {key}"
        elif not created or created[:10] >= cutoff:
            action, reason = "keep", "created_after_cutoff"
            evidence = f"created_at={created or '<unknown>'} cutoff={cutoff}"
        elif exchange != 0 and key in recent and recent[key] == abs(exchange):
            action, reason = "supersede", REASON_CODE
            evidence = (
                f"positions-tieout as_of_ms={as_of} exchange_quantity={exchange} for "
                f"{key[0]} {key[1]} equals the open rows created since {cutoff} "
                f"({recent[key]}, every one open in the trading-state store and created before "
                f"the snapshot); created_at={created} before the trading-state store; "
                "PetroSa2/petrosa-data-manager#885"
            )
        elif exchange != 0:
            action, reason = "keep", "exchange_holds_position"
            evidence = (
                f"positions-tieout as_of_ms={as_of} exchange_quantity={exchange}; "
                f"open rows since {cutoff}: "
                f"{recent[key] if key in recent else 'not verifiable'}"
            )
        else:
            action, reason = "supersede", REASON_CODE
            evidence = (
                f"positions-tieout as_of_ms={as_of} exchange_quantity=0 for "
                f"{key[0]} {key[1]}; created_at={created} before the trading-state "
                "store; PetroSa2/petrosa-data-manager#885"
            )
        decisions.append(
            Decision(
                id=int(row["id"]),
                position_id=str(row.get("position_id") or ""),
                symbol=row["symbol"],
                position_side=row["position_side"],
                status=row["status"],
                created_at=created,
                quantity=str(row.get("quantity")),
                entry_order_id=row.get("entry_order_id"),
                action=action,
                reason=reason,
                evidence=evidence,
            )
        )
    return decisions


def before_after(row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The exact audit before/after ``supersede_position`` builds from the row."""
    before: dict[str, Any] = {
        "status": row.get("status"),
        "close_reason": row.get("close_reason"),
        "pnl_unknown": bool(row.get("pnl_unknown")),
    }
    for column in MONEY_COLUMNS:
        if row.get(column) is not None:
            before[column] = _decimal_text(row[column])
    after = {
        **before,
        "status": "superseded",
        "close_reason": REASON_CODE,
        "pnl_unknown": True,
    }
    return before, after


# A data-manager service identity (DM_SERVICE_NAME + DM_SERVICE_TOKEN), sent when set; gateway_auth
# looks the token up by the X-Petrosa-Service header, and requires it once DM_AUTH_MODE=enforce.
SERVICE = os.environ.get("DM_SERVICE_NAME", "")
TOKEN = os.environ.get("DM_SERVICE_TOKEN", "")
# A snapshot younger than this may still be mid-write (its rows go in separate transactions).
MIN_SNAPSHOT_AGE_MS = 60_000


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if SERVICE and TOKEN:
        headers["X-Petrosa-Service"] = SERVICE
        headers["Authorization"] = f"Bearer {TOKEN}"
    return headers


def _post(url: str, body: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
    request = urllib.request.Request(
        url, data=json.dumps(body, default=str).encode(), headers=_headers()
    )
    # The scheme is checked once in main (http/https only).
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310  # nosec B310
        return json.load(response)


def _get(url: str, timeout: float = 120) -> dict[str, Any]:
    request = urllib.request.Request(url, headers=_headers())
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310  # nosec B310
        return json.load(response)


def stable_tieout(
    first: dict[str, Any], second: dict[str, Any], cutoff: str, now_ms: int
) -> dict[str, Any]:
    """The tie-out, only if two reads agree on a settled snapshot taken after the cutoff."""
    for read in (first, second):
        if read.get("incomplete") is not False:
            raise ValueError("positions tie-out is incomplete")
    keys = ("as_of_ms", "exchange_positions")
    if any(first.get(k) != second.get(k) for k in keys):
        raise ValueError("exchange snapshot changed between two reads; retry later")
    as_of = first.get("as_of_ms")
    if not isinstance(as_of, int):
        raise ValueError("positions tie-out has no snapshot time")
    if now_ms - as_of < MIN_SNAPSHOT_AGE_MS:
        raise ValueError("exchange snapshot is too recent; it may still be mid-write")
    cutoff_ms = int(
        datetime.fromisoformat(cutoff).replace(tzinfo=timezone.utc).timestamp() * 1000  # noqa: UP017
    )
    if as_of <= cutoff_ms:
        raise ValueError("exchange snapshot is older than the cutoff")
    return first


def read_open_rows(dm_url: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for status in OPEN_STATUSES:
        offset = 0
        while True:
            page = _post(
                f"{dm_url}/api/v1/data/query",
                {
                    "database": "mysql",
                    "collection": "positions",
                    "filter": {"status": status},
                    "sort": {"id": 1},  # stable paging
                    "limit": 500,
                    "offset": offset,
                },
            )
            rows.extend(page.get("data") or [])
            if not (page.get("pagination") or {}).get("has_next"):
                break
            offset += 500
    return rows


def read_live_open_position_ids(dm_url: str) -> set[str]:
    """Position ids open in the live trading-state store (Mongo ``positions``)."""
    ids: set[str] = set()
    offset = 0
    while True:
        page = _post(
            f"{dm_url}/api/v1/data/query",
            {
                "database": "mongodb",
                "collection": "positions",
                "filter": {"status": "open"},
                "limit": 500,
                "offset": offset,
            },
        )
        ids.update(
            str(d["position_id"])
            for d in page.get("data") or []
            if d.get("position_id")
        )
        if not (page.get("pagination") or {}).get("has_next"):
            return ids
        offset += 500


def apply_one(
    dm_url: str,
    row: dict[str, Any],
    decision: Decision,
    applied_by: str,
    approved_by: str,
) -> dict[str, Any]:
    """Record the dry_run adjustment, then supersede the row with it as the reference."""
    before, after = before_after(row)
    dry_run = _post(
        f"{dm_url}/api/v1/ledger/adjustments",
        {
            "adjustment_id": str(uuid.uuid4()),
            # timezone.utc, not datetime.UTC: the ops box runs Python 3.9.
            "applied_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
            "applied_by": applied_by,
            "approved_by": approved_by,
            "target_table": "positions",
            "target_key": str(decision.id),
            "before": before,
            "after": after,
            "reason_code": REASON_CODE,
            "evidence_ref": decision.evidence,
            "run_mode": "dry_run",
        },
    )
    return _post(
        f"{dm_url}/api/v1/ledger/positions/supersede",
        {
            "id": decision.id,
            "expected_before": {
                "status": row["status"],
                "position_id": row["position_id"],
            },
            "reason_code": REASON_CODE,
            "evidence_ref": decision.evidence,
            "applied_by": applied_by,
            "approved_by": approved_by,
            "dry_run_adjustment_id": dry_run["adjustment_id"],
        },
    )


def approved_ids(reviewed: list[dict[str, Any]], fresh: list[Decision]) -> list[int]:
    """The reviewed plan's supersede ids, only if a fresh plan supersedes exactly the same rows."""
    reviewed_ids = sorted(int(d["id"]) for d in reviewed if d["action"] == "supersede")
    fresh_ids = sorted(d.id for d in fresh if d.action == "supersede")
    if reviewed_ids != fresh_ids:
        added = sorted(set(fresh_ids) - set(reviewed_ids))
        dropped = sorted(set(reviewed_ids) - set(fresh_ids))
        raise ValueError(
            f"fresh plan differs from the reviewed plan: +{added[:10]} -{dropped[:10]}"
        )
    return reviewed_ids


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dm-url", required=True)
    parser.add_argument("--cutoff", default=DEFAULT_CUTOFF)
    parser.add_argument("--out", help="write the decision table as JSON")
    parser.add_argument(
        "--plan", help="the reviewed plan (--out of the dry run) to apply"
    )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--applied-by", default="operator:supervisor")
    parser.add_argument("--approved-by")
    args = parser.parse_args(argv)
    if urllib.parse.urlparse(args.dm_url).scheme not in ("http", "https"):
        parser.error("--dm-url must be an http(s) URL")
    if args.apply and not (args.approved_by and args.plan):
        parser.error("--apply needs --approved-by and --plan (the reviewed dry run)")

    first = _get(f"{args.dm_url}/api/v1/ledger/positions-tieout")
    rows = read_open_rows(args.dm_url)
    live_ids = read_live_open_position_ids(args.dm_url)
    second = _get(f"{args.dm_url}/api/v1/ledger/positions-tieout")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)  # noqa: UP017
    tieout = stable_tieout(first, second, args.cutoff, now_ms)
    decisions = plan_supersessions(rows, tieout, args.cutoff, live_ids)
    by_id = {int(r["id"]): r for r in rows}
    summary: dict[str, int] = {}
    for decision in decisions:
        key = f"{decision.action}:{decision.reason}"
        summary[key] = summary.get(key, 0) + 1
    print(json.dumps({"as_of_ms": tieout.get("as_of_ms"), "summary": summary}))
    if args.out:
        with open(args.out, "w") as handle:
            json.dump([asdict(d) for d in decisions], handle, indent=1)
    if not args.apply:
        return 0

    with open(args.plan) as handle:
        ids = approved_ids(json.load(handle), decisions)
    plan_by_id = {d.id: d for d in decisions}
    applied = 0
    for position_id in ids:
        try:
            apply_one(
                args.dm_url,
                by_id[position_id],
                plan_by_id[position_id],
                args.applied_by,
                args.approved_by,
            )
        except (
            Exception
        ) as exc:  # stop: a systematic error must not leave 200 dry runs behind
            print(
                f"FAILED id={position_id} after {applied} applied: {exc}",
                file=sys.stderr,
            )
            print(json.dumps({"applied": applied, "failed": 1, "stopped": True}))
            return 1
        applied += 1
    print(json.dumps({"applied": applied, "failed": 0}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
