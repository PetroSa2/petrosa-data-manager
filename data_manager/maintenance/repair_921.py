"""One-shot repair for tradeengine#921 (lost OCO exit of strategy position 607bdd4e).

Dry run is the default; ``--apply`` writes. Direct Mongo, no NATS. Every write is
insert-only or guarded by "field still unset", so a rerun writes 0.

1. decision_id backfill on open ``strategy_positions`` (from ``execution_events``).
2. The missing ``filled`` execution event of the 607bdd4e exit.
3. The ``closed`` pnl event of that exit (needs ``--pnl-usd``: the two candidate values are
   reported, the script does not choose).
4. Close the active contribution 6b54865b of that position.

Events get no ``mysql_copied_at``: the copy and re-copy jobs write them to MySQL keyed by
the Mongo ``_id`` (KeyedExecutionEvent / KeyedPnlEvent).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import constants
from data_manager.services.fill_dedupe import execution_event_id

POSITION_ID = "607bdd4e-cdc6-4ee8-a65d-f2c161dcc558"
CONTRIBUTION_PREFIX = "6b54865b"
EXIT_ORDER_ID = "28720847821"
EXIT_SYMBOL = "BTCUSDT"
EXIT_SIDE = "sell"
EXIT_PRICE = 48493.1
EXIT_QTY = 0.0011
EXIT_TIME = datetime(2026, 12, 9, 8, 55, 54, 709000, tzinfo=UTC)
PNL_FIFO = 1.97472
PNL_TRADEENGINE = 2.087195


def _exit_event_id() -> str:
    """The exit fill's `_id`, built by the consumer's own helper (symbol-scoped, #1034)."""
    event = SimpleNamespace(
        event_type="filled",
        order_id=EXIT_ORDER_ID,
        symbol=EXIT_SYMBOL,
        reason=None,
        payload={},
        strategy_id="",
        timestamp=EXIT_TIME,
    )
    return execution_event_id(event)


class Conflict(RuntimeError):
    """An existing document differs from what the repair would write: abort."""


async def backfill_decision_ids(db: Any, *, apply: bool) -> dict[str, Any]:
    """Set decision_id on open strategy positions and the repaired one, only when one distinct id is found."""
    written = 0
    unresolved: list[dict[str, Any]] = []
    resolved: dict[str, str] = {}
    cursor = db["strategy_positions"].find(
        {
            "$and": [
                {
                    "$or": [
                        {"decision_id": {"$exists": False}},
                        {"decision_id": None},
                        {"decision_id": ""},
                    ]
                },
                # The repaired position is closed, so it is named by id, not by status.
                {"$or": [{"status": "open"}, {"strategy_position_id": POSITION_ID}]},
            ]
        }
    )
    for row in await cursor.to_list(length=None):
        key = row.get("strategy_position_id") or str(row["_id"])
        order_id, symbol = row.get("entry_order_id"), row.get("symbol")
        if not order_id or not symbol:
            unresolved.append({"id": key, "reason": "no_entry_order_or_symbol"})
            continue
        events = (
            await db["execution_events"]
            .find(
                {
                    "order_id": str(order_id),
                    "symbol": symbol,
                    "event_type": {"$in": ["filled", "partial_fill"]},
                }
            )
            .to_list(length=None)
        )
        ids = {e["decision_id"] for e in events if e.get("decision_id")}
        if len(ids) != 1:
            unresolved.append({"id": key, "reason": "ambiguous" if ids else "none"})
            continue
        resolved[key] = next(iter(ids))
        if apply:
            result = await db["strategy_positions"].update_one(
                {
                    "_id": row["_id"],
                    "$or": [
                        {"decision_id": {"$exists": False}},
                        {"decision_id": None},
                        {"decision_id": ""},
                    ],
                },
                {"$set": {"decision_id": resolved[key]}},
            )
            written += result.modified_count
    return {
        "resolved": len(resolved),
        "written": written,
        "unresolved": unresolved,
        "decisions": resolved,
    }


async def _position(db: Any) -> dict[str, Any] | None:
    row: dict[str, Any] | None = await db["strategy_positions"].find_one(
        {"strategy_position_id": POSITION_ID}
    )
    return row


async def add_exit_event(
    db: Any, position: dict[str, Any], decision_id: str | None, *, apply: bool
) -> dict[str, Any]:
    """Insert the missing filled event once; same symbol and decision means skip, else abort."""
    event_id = _exit_event_id()
    existing = await db["execution_events"].find_one(
        {"_id": {"$in": [event_id, f"{EXIT_ORDER_ID}:filled"]}}
    )
    if existing:
        if (
            existing.get("symbol") == EXIT_SYMBOL
            and existing.get("decision_id") == decision_id
        ):
            return {"action": "skip_exists", "written": 0}
        raise Conflict(
            f"execution_events {event_id} exists with another symbol or decision"
        )
    if not decision_id:
        return {"action": "skip_no_decision", "written": 0}
    doc = {
        "_id": event_id,
        "decision_id": decision_id,
        "strategy_id": position.get("strategy_id"),
        "order_id": EXIT_ORDER_ID,
        "event_type": "filled",
        "timestamp": EXIT_TIME,
        "fill_time": EXIT_TIME,
        "symbol": EXIT_SYMBOL,
        "side": EXIT_SIDE,
        "qty": EXIT_QTY,
        "fill_qty": EXIT_QTY,
        "fill_quantity": EXIT_QTY,
        "price": EXIT_PRICE,
        "fill_price": EXIT_PRICE,
        "reason": "protective_leg_triggered_fill",
        "payload": {
            "repair": "tradeengine#921",
            "position_side": position.get("side") or "LONG",
            "reduce_only": True,
            "close_reason": "protective_leg_triggered",
        },
        "received_at": datetime.now(UTC),
    }
    if apply:
        await db["execution_events"].insert_one(doc)
    return {"action": "insert", "written": 1 if apply else 0}


async def add_pnl_event(
    db: Any,
    position: dict[str, Any],
    decision_id: str | None,
    *,
    apply: bool,
    pnl_usd: float | None,
) -> dict[str, Any]:
    """Insert the closed pnl row (insert-only, id as the pnl consumer builds it)."""
    report = {"fifo": PNL_FIFO, "tradeengine": PNL_TRADEENGINE}
    if not decision_id:
        return {"action": "skip_no_decision", "written": 0, **report}
    if pnl_usd is None:
        return {"action": "skip_no_pnl_choice", "written": 0, **report}
    ts_micro = int(EXIT_TIME.timestamp() * 1_000_000)
    source = _exit_event_id()
    digest = hashlib.sha256(source.encode()).hexdigest()[:16]
    pnl_id = f"{decision_id}:closed:{ts_micro}:{digest}"
    legacy_id = f"{decision_id}:closed:{ts_micro}"
    exact = await db["pnl_events"].find_one({"_id": pnl_id})
    if exact is not None:
        # The exact source-digest row is the proof that this fill's P&L exists.
        return {"action": "skip_exists", "written": 0, **report}
    legacy = await db["pnl_events"].find_one({"_id": legacy_id})
    if legacy is not None:
        # Same instant does not mean same fill: only this fill's own source id and order prove it.
        same = (legacy.get("payload") or {}).get("execution_event_id") == source
        if not (same and legacy.get("order_id") == EXIT_ORDER_ID):
            raise Conflict(f"pnl_events {legacy_id} exists for another fill")
        return {"action": "skip_exists", "written": 0, **report}
    doc = {
        "_id": pnl_id,
        "decision_id": decision_id,
        "strategy_id": position.get("strategy_id"),
        "timestamp": EXIT_TIME,
        "pnl_kind": "closed",
        "realized_pnl_usd": pnl_usd,
        "currency": "USD",
        "order_id": EXIT_ORDER_ID,
        "payload": {"execution_event_id": source, "repair": "tradeengine#921"},
        "received_at": datetime.now(UTC),
    }
    if apply:
        await db["pnl_events"].insert_one(doc)
    return {"action": "insert", "written": 1 if apply else 0, **report}


async def close_contribution(db: Any, *, apply: bool) -> dict[str, Any]:
    """Close the one active contribution of the position whose id starts with the prefix."""
    rows = (
        await db["position_contributions"]
        .find(
            {
                "strategy_position_id": POSITION_ID,
                "status": "active",
                "contribution_id": {"$regex": f"^{CONTRIBUTION_PREFIX}"},
            }
        )
        .to_list(length=None)
    )
    if len(rows) != 1:
        return {"matched": len(rows), "written": 0}
    written = 0
    if apply:
        result = await db["position_contributions"].update_one(
            {"_id": rows[0]["_id"], "status": "active"},
            {
                "$set": {
                    "status": "closed",
                    "exit_time": EXIT_TIME,
                    "exit_price": EXIT_PRICE,
                }
            },
        )
        written = result.modified_count
    return {"matched": 1, "written": written}


async def repair(db: Any, *, apply: bool, pnl_usd: float | None) -> dict[str, Any]:
    result: dict[str, Any] = {"apply": apply}
    result["decision_backfill"] = await backfill_decision_ids(db, apply=apply)
    position = await _position(db)
    if position is None:
        result["error"] = "position_not_found"
        return result
    decision_id = position.get("decision_id") or result["decision_backfill"][
        "decisions"
    ].get(POSITION_ID)
    try:
        result["exit_event"] = await add_exit_event(
            db, position, decision_id, apply=apply
        )
    except Conflict as exc:
        result["error"] = str(exc)
        return result
    try:
        result["pnl_event"] = await add_pnl_event(
            db, position, decision_id, apply=apply, pnl_usd=pnl_usd
        )
    except Conflict as exc:
        result["error"] = str(exc)
        return result
    done = ("insert", "skip_exists")
    if result["exit_event"]["action"] in done and result["pnl_event"]["action"] in done:
        result["contribution"] = await close_contribution(db, apply=apply)
    else:
        result["contribution"] = {
            "matched": 0,
            "written": 0,
            "skipped": "exit_or_pnl_missing",
        }
    return result


async def run(*, apply: bool, pnl_usd: float | None) -> dict[str, Any]:
    from data_manager.db.mongodb_adapter import MongoDBAdapter

    mongo = MongoDBAdapter(
        constants.MONGODB_URL, database_name=constants.CANDLE_MONGO_DATABASE
    )
    mongo.connect()
    try:
        return await repair(mongo.db, apply=apply, pnl_usd=pnl_usd)
    finally:
        mongo.disconnect()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--pnl-usd", type=float, default=None)
    args = parser.parse_args(argv)
    print(
        json.dumps(
            asyncio.run(run(apply=args.apply, pnl_usd=args.pnl_usd)), default=str
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
