"""Insert-only MySQL repository for exchange ledger snapshots."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import monotonic
from typing import Any

from pymongo.errors import OperationFailure
from sqlalchemy import text

from data_manager.db.repositories.base_repository import BaseRepository
from data_manager.services.ledger_tolerance import (
    FALLBACK_CUMULATIVE,
    ExchangeInfoCache,
    calculate_tolerance,
    fallback_limits,
)
from data_manager.services.report_precompute import record_report_stage

logger = logging.getLogger(__name__)
_exchange_info = ExchangeInfoCache()

#: A full exchange-history re-read at least this often, even when the incremental checkpoint still validates.
_EXCHANGE_HISTORY_FULL_REFRESH_SECONDS = 6 * 3600
#: A snapshot still short of its ``position_count`` this long after a newer snapshot is taken as a dead write: it
#: stops pinning the incremental read to its time, and stays as stored until the next full read.
_EXCHANGE_HISTORY_INCOMPLETE_GRACE_MS = 10 * 60 * 1000
_EXCHANGE_HISTORY_COLUMNS = (
    "{kind} AS row_kind, as_of_ms, {count} AS position_count, {symbol} AS symbol, "
    "{side} AS position_side, {quantity} AS quantity, {mark} AS mark_price"
)
_EXCHANGE_SNAPSHOT_SELECT = (
    "SELECT "
    + _EXCHANGE_HISTORY_COLUMNS.format(
        kind="'snapshot'",
        count="position_count",
        symbol="NULL",
        side="NULL",
        quantity="NULL",
        mark="NULL",
    )
    + " FROM ledger_exchange_positions_snapshot"
)
_EXCHANGE_POSITION_SELECT = (
    "SELECT "
    + _EXCHANGE_HISTORY_COLUMNS.format(
        kind="'position'",
        count="NULL",
        symbol="symbol",
        side="position_side",
        quantity="quantity",
        mark="mark_price",
    )
    + " FROM ledger_exchange_positions"
)


@dataclass
class _HistoryCheckpoint:
    """The exchange snapshot series already read, so a cache miss reads only what is new (petrosa-data-manager#1006).

    shortcut: snapshot and position rows are insert-only, so only a count and a minimum are re-checked on each
    increment (a snapshot added, removed or backfilled below the newest one forces a full read). An in-place
    edit of an old position row would not be seen until the periodic full refresh.
    """

    mysql: Any
    full_at: float
    keys: list[int] = field(default_factory=list)
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    incomplete: set[int] = field(default_factory=set)


_EXCHANGE_HISTORY_CHECKPOINTS: dict[int, _HistoryCheckpoint] = {}
_EXCHANGE_HISTORY_LOCK = threading.Lock()


def _fold_exchange_history_rows(
    rows: Any,
) -> tuple[dict[int, dict[str, Any]], dict[int, int], set[int]]:
    """Group snapshot and position rows by ``as_of_ms`` in one pass.

    Returns the snapshots by time, the expected position count of each snapshot row, and the times that
    carried a snapshot row.
    """
    snapshots: dict[int, dict[str, Any]] = {}
    expected: dict[int, int] = {}
    snapshot_times: set[int] = set()
    for row in rows:
        as_of_ms = int(row["as_of_ms"])
        snapshot = snapshots.get(as_of_ms)
        if snapshot is None:
            snapshot = snapshots[as_of_ms] = {"as_of_ms": as_of_ms, "rows": []}
        if row["row_kind"] == "snapshot":
            snapshot_times.add(as_of_ms)
            count = row.get("position_count")
            expected[as_of_ms] = int(count) if count is not None else 0
        else:
            snapshot["rows"].append(
                {
                    "symbol": row["symbol"],
                    "position_side": row["position_side"],
                    "quantity": row["quantity"],
                    "mark_price": row["mark_price"],
                }
            )
    return snapshots, expected, snapshot_times


def _as_day(value: Any) -> date:
    """Normalize driver-native and ISO-8601 database dates for tie-out keys."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


#: Position statuses that mean the entry order is closed (MySQL and Mongo position tables alike). The frozen MySQL
#: ``positions`` table records both real strategy exits and the older reconciler's closures as ``closed``, so it keeps
#: reading all three.
CLOSED_POSITION_STATUSES = ("closed", "closed_externally", "reconciled_to_exchange")
#: Live closes that carry NO strategy exit, which the round book must treat as ledger-closed because no exit fill
#: will consume the lot: a ghost/external close or an open-row reconciler close. A plain ``closed`` row is a real
#: strategy exit (its exit fill already consumed the lot), so counting it here again would hide a lot that FIFO left
#: open when the fill and the stored ``position_id`` disagree (petrosa-data-manager#603 F1 follow-up).
EXTERNAL_CLOSE_POSITION_STATUSES = ("closed_externally", "reconciled_to_exchange")
# Bound the live overlay read and leave one sentinel row to detect truncation.
LIVE_CLOSED_ENTRY_ORDER_IDS_LIMIT = 100_000
# Ids per text chunk of the live read: joining all of them in one $reduce copies quadratically on the server.
LIVE_CLOSED_ENTRY_ORDER_IDS_CHUNK_SIZE = 500
#: Open row quantity and exchange quantity are tied within this difference.
QUANTITY_TOLERANCE = Decimal("0.000000001")


def _naive_utc(value: datetime | str) -> datetime:
    """Naive UTC for DATETIME binds, which MySQL strict mode requires.

    An ISO string ('Z' or an offset) is parsed first, keeping the UTC instant.
    """
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _live_closed_ids_pipeline(status: str, limit: int) -> list[dict[str, Any]]:
    """Count and ids of one status, the ids newline-terminated and joined into text chunks.

    The transfer dominates this read, not the query (#1159), so the ids travel in as few bytes as possible.
    shortcut: the time grows with the stored closes; replace it with an incremental read near 9,000 ids (about 2 s).
    """
    chunk_size = LIVE_CLOSED_ENTRY_ORDER_IDS_CHUNK_SIZE
    chunk = {
        "$reduce": {
            "input": {"$slice": ["$ids", "$$start", chunk_size]},
            "initialValue": "",
            "in": {"$concat": ["$$value", "$$this", "\n"]},
        }
    }
    return [
        # One flat equality (a prefix of the (status, entry_order_id) index, so the read is covered by the index),
        # not a $in: a $in over an unindexed field scanned the whole collection (#955).
        {"$match": {"status": status, "entry_order_id": {"$ne": None}}},
        {"$limit": limit},
        {"$group": {"_id": None, "ids": {"$push": {"$toString": "$entry_order_id"}}}},
        {
            "$project": {
                "_id": 0,
                "count": {"$size": "$ids"},
                "chunks": {
                    "$map": {
                        "input": {"$range": [0, {"$size": "$ids"}, chunk_size]},
                        "as": "start",
                        "in": chunk,
                    }
                },
            }
        },
    ]


class LedgerRepository(BaseRepository):
    """Persist ledger revisions without update or delete methods."""

    def _run(self, statement: str, params: dict[str, Any] | None = None):
        if self.mysql is None:
            raise RuntimeError("MySQL is not available")
        engine = self.mysql._ensure_connected()
        with engine.begin() as connection:
            return connection.execute(text(statement), params or {})

    @staticmethod
    def economic_hash(payload: dict[str, Any]) -> str:
        economic = {
            "rows": payload["rows"],
            "row_count": payload["row_count"],
            "last_income_time_ms": payload.get("last_income_time_ms"),
            "is_final": payload["is_final"],
        }
        encoded = json.dumps(economic, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()

    def latest_day(self, day: str) -> dict[str, Any] | None:
        result = (
            self._run(
                "SELECT * FROM ledger_exchange_day_revision "
                "WHERE day=:day ORDER BY revision DESC LIMIT 1",
                {"day": day},
            )
            .mappings()
            .first()
        )
        return dict(result) if result else None

    def next_revision(self, day: str) -> int:
        result = self._run(
            "SELECT COALESCE(MAX(revision), 0) + 1 AS revision "
            "FROM ledger_exchange_day_revision WHERE day=:day",
            {"day": day},
        ).scalar_one()
        return int(result)

    def insert_day(
        self, payload: dict[str, Any], received_at: datetime | str
    ) -> dict[str, Any]:
        day = payload["day"]
        payload_hash = self.economic_hash(payload)
        latest = self.latest_day(day)
        if latest and latest["payload_hash"] == payload_hash:
            return {
                "day": day,
                "revision": int(latest["revision"]),
                "created": False,
                "restated": False,
            }
        revision = self.next_revision(day)
        self._run(
            "INSERT INTO ledger_exchange_day_revision "
            "(day, revision, wallet_balance, balance_as_of_ms, income_after_day_end, "
            "is_final, row_count, first_income_time_ms, last_income_time_ms, payload_hash, "
            "source_run_id, received_at) VALUES "
            "(:day,:revision,:wallet_balance,:balance_as_of_ms,:income_after_day_end,"
            ":is_final,:row_count,:first_income_time_ms,:last_income_time_ms,:payload_hash,"
            ":source_run_id,:received_at)",
            {
                "day": day,
                "revision": revision,
                "wallet_balance": Decimal(payload["wallet_balance"]),
                "balance_as_of_ms": payload.get("balance_as_of_ms"),
                "income_after_day_end": json.dumps(
                    payload.get("income_after_day_end", {}), sort_keys=True
                ),
                "is_final": payload["is_final"],
                "row_count": payload["row_count"],
                "first_income_time_ms": payload.get("first_income_time_ms"),
                "last_income_time_ms": payload.get("last_income_time_ms"),
                "payload_hash": payload_hash,
                "source_run_id": payload["source_run_id"],
                "received_at": _naive_utc(received_at),
            },
        )
        columns = (
            "realized_pnl",
            "commission",
            "funding_fee",
            "transfer",
            "commission_rebate",
            "api_rebate",
            "insurance_clear",
            "auto_exchange",
            "other_unnamed",
        )
        for row in payload["rows"]:
            values = {name: Decimal("0") for name in columns}
            for income_type, amount in row["income_by_type"].items():
                values[
                    {
                        "REALIZED_PNL": "realized_pnl",
                        "COMMISSION": "commission",
                        "FUNDING_FEE": "funding_fee",
                        "TRANSFER": "transfer",
                        "COMMISSION_REBATE": "commission_rebate",
                        "API_REBATE": "api_rebate",
                        "INSURANCE_CLEAR": "insurance_clear",
                        "AUTO_EXCHANGE": "auto_exchange",
                    }.get(income_type, "other_unnamed")
                ] += Decimal(amount)
            self._run(
                "INSERT INTO ledger_exchange_daily "
                "(day,revision,symbol,asset,realized_pnl,commission,funding_fee,transfer,"
                "commission_rebate,api_rebate,insurance_clear,auto_exchange,other_unnamed,"
                "income_by_type) VALUES (:day,:revision,:symbol,:asset,:realized_pnl,:commission,"
                ":funding_fee,:transfer,:commission_rebate,:api_rebate,:insurance_clear,"
                ":auto_exchange,:other_unnamed,:income_by_type)",
                {
                    "day": day,
                    "revision": revision,
                    "symbol": row.get("symbol") or "",
                    "asset": row["asset"],
                    **values,
                    "income_by_type": json.dumps(row["income_by_type"], sort_keys=True),
                },
            )
        if latest and latest["is_final"]:
            self._run(
                "INSERT INTO ledger_exchange_metrics (metric, value) VALUES "
                "('ledger_final_day_restated_total', 1) ON DUPLICATE KEY UPDATE value=value+1"
            )
        return {
            "day": day,
            "revision": revision,
            "created": True,
            "restated": bool(latest and latest["is_final"]),
        }

    def put_positions(
        self, payload: dict[str, Any], received_at: datetime | str
    ) -> dict[str, Any]:
        content = {"rows": payload["rows"]}
        digest = hashlib.sha256(
            json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        heartbeat = int(os.getenv("LEDGER_POSITIONS_HEARTBEAT_SECONDS", "60"))
        if self.mysql is None:
            raise RuntimeError("MySQL is not available")
        as_of_ms = int(payload["as_of_ms"])
        started = monotonic()
        engine = self.mysql._ensure_connected()
        stage_at = monotonic()
        record_report_stage("ledger_positions_put", "ping", stage_at - started)
        # One transaction, one batched row insert (#1079) and one dedupe-and-insert statement (#1079):
        # the snapshot is inserted only when the latest one does not carry the same hash inside the
        # heartbeat window, and the row count says which happened. MAX() in the subquery, not ORDER BY
        # and LIMIT, keeps it valid on MySQL 5.7.
        with engine.begin() as connection:
            created = (
                connection.execute(
                    text(
                        "INSERT INTO ledger_exchange_positions_snapshot "
                        "(as_of_ms,position_count,source_run_id,payload_hash,received_at) "
                        "SELECT :as_of_ms,:position_count,:source_run_id,:payload_hash,:received_at "
                        "FROM DUAL WHERE NOT EXISTS ("
                        "SELECT 1 FROM ledger_exchange_positions_snapshot s "
                        "WHERE s.as_of_ms = (SELECT MAX(as_of_ms) "
                        "FROM ledger_exchange_positions_snapshot) "
                        "AND s.payload_hash = :payload_hash "
                        "AND :as_of_ms - s.as_of_ms < :heartbeat_ms)"
                    ),
                    {
                        "as_of_ms": as_of_ms,
                        "position_count": len(payload["rows"]),
                        "source_run_id": payload["source_run_id"],
                        "payload_hash": digest,
                        "received_at": _naive_utc(received_at),
                        "heartbeat_ms": heartbeat * 1000,
                    },
                ).rowcount
                == 1
            )
            now = monotonic()
            record_report_stage("ledger_positions_put", "dedupe_insert", now - stage_at)
            stage_at = now
            if created and payload["rows"]:
                connection.execute(
                    text(
                        "INSERT INTO ledger_exchange_positions "
                        "(as_of_ms,symbol,position_side,quantity,entry_price,mark_price,unrealized_pnl) "
                        "VALUES (:as_of_ms,:symbol,:position_side,:quantity,:entry_price,:mark_price,:unrealized_pnl)"
                    ),
                    [
                        {
                            "as_of_ms": payload["as_of_ms"],
                            **{
                                k: Decimal(row[k])
                                for k in (
                                    "quantity",
                                    "entry_price",
                                    "mark_price",
                                    "unrealized_pnl",
                                )
                            },
                            "symbol": row["symbol"],
                            "position_side": row["position_side"],
                        }
                        for row in payload["rows"]
                    ],
                )
            now = monotonic()
            record_report_stage("ledger_positions_put", "rows", now - stage_at)
            stage_at = now
        record_report_stage("ledger_positions_put", "commit", monotonic() - stage_at)
        return {"as_of_ms": payload["as_of_ms"], "created": created}

    def wallet_series(self, first: date, last: date) -> list[dict[str, Any]]:
        """The latest revision of each ledger day: wallet balance, the day's transfers and the balance time.

        Read-only. ``transfer`` is the day's deposits and withdrawals, so a consumer can take them out of
        the balance change.
        """
        rows = (
            self._run(
                "SELECT r.day, r.wallet_balance, r.balance_as_of_ms, r.is_final, "
                "COALESCE(SUM(e.transfer), 0) AS transfer "
                "FROM ledger_exchange_day_revision r "
                "JOIN (SELECT day, MAX(revision) AS revision FROM ledger_exchange_day_revision "
                "GROUP BY day) m ON m.day = r.day AND m.revision = r.revision "
                "LEFT JOIN ledger_exchange_daily e ON e.day = r.day AND e.revision = r.revision "
                "WHERE r.day BETWEEN :first AND :last "
                "GROUP BY r.day, r.revision, r.wallet_balance, r.balance_as_of_ms, r.is_final "
                "ORDER BY r.day",
                {"first": first, "last": last},
            )
            .mappings()
            .all()
        )
        return [
            {
                "day": row["day"],
                "wallet_balance": str(row["wallet_balance"]),
                "balance_as_of_ms": row["balance_as_of_ms"],
                "is_final": bool(row["is_final"]),
                "transfer": str(row["transfer"]),
            }
            for row in rows
        ]

    def funding_by_symbol_day(
        self, first: date, last: date
    ) -> tuple[dict[tuple[str, date], Decimal], set[date]]:
        """Return latest-revision exchange funding by symbol and UTC day."""

        params = {"first": first, "last": last}
        present = {
            _as_day(row["day"])
            for row in self._run(
                "SELECT DISTINCT day FROM ledger_exchange_day_revision "
                "WHERE day BETWEEN :first AND :last",
                params,
            )
            .mappings()
            .all()
        }
        rows = (
            self._run(
                "SELECT e.day AS day, e.symbol AS symbol, SUM(e.funding_fee) AS funding_fee "
                "FROM ledger_exchange_daily e JOIN ("
                "SELECT day, MAX(revision) AS revision FROM ledger_exchange_day_revision "
                "WHERE day BETWEEN :first AND :last GROUP BY day) m "
                "ON m.day = e.day AND m.revision = e.revision "
                "GROUP BY e.day, e.symbol",
                params,
            )
            .mappings()
            .all()
        )
        funding = {
            (str(row["symbol"]), _as_day(row["day"])): Decimal(str(row["funding_fee"]))
            for row in rows
            if row["symbol"]
        }
        return funding, present

    def income_by_day(self, first: date, last: date) -> dict[str, dict[str, Any]]:
        """Latest-revision exchange income per UTC day: realized P&L, commission, funding, finality (#967)."""
        rows = (
            self._run(
                "SELECT r.day AS day, r.is_final AS is_final, "
                "COALESCE(SUM(e.realized_pnl),0) AS realized_pnl, "
                "COALESCE(SUM(e.commission),0) AS commission, "
                "COALESCE(SUM(e.funding_fee),0) AS funding_fee "
                "FROM ledger_exchange_day_revision r JOIN (SELECT day, MAX(revision) AS revision "
                "FROM ledger_exchange_day_revision WHERE day BETWEEN :first AND :last GROUP BY day) m "
                "ON m.day = r.day AND m.revision = r.revision "
                "LEFT JOIN ledger_exchange_daily e ON e.day = r.day AND e.revision = r.revision "
                "GROUP BY r.day, r.is_final ORDER BY r.day",
                {"first": first, "last": last},
            )
            .mappings()
            .all()
        )
        return {
            _as_day(row["day"]).isoformat(): {
                "realized_pnl": float(row["realized_pnl"]),
                "commission": float(row["commission"]),
                "funding_fee": float(row["funding_fee"]),
                "is_final": bool(row["is_final"]),
            }
            for row in rows
        }

    def tieout(self, first: date, last: date) -> dict[str, Any]:
        """Build a bounded daily comparison from the latest exchange revisions."""
        days = (
            self._run(
                "SELECT r.*, COALESCE(SUM(e.realized_pnl),0) realized_pnl, COALESCE(SUM(e.commission),0) commission, "
                "COALESCE(SUM(e.funding_fee),0) funding_fee, COALESCE(SUM(e.transfer+e.commission_rebate+e.api_rebate+e.insurance_clear+e.auto_exchange+e.other_unnamed),0) other_income_total "
                "FROM ledger_exchange_day_revision r JOIN (SELECT day, MAX(revision) revision FROM ledger_exchange_day_revision WHERE day BETWEEN :first AND :last GROUP BY day) latest ON latest.day=r.day AND latest.revision=r.revision "
                "LEFT JOIN ledger_exchange_daily e ON e.day=r.day AND e.revision=r.revision GROUP BY r.day,r.revision ORDER BY r.day",
                {"first": first, "last": last},
            )
            .mappings()
            .all()
        )
        pnl = (
            self._run(
                "SELECT date, daily_pnl FROM daily_pnl WHERE date BETWEEN :first AND :last",
                {"first": first, "last": last},
            )
            .mappings()
            .all()
        )
        pnl_by_day = {
            _as_day(row["date"]).isoformat(): Decimal(str(row["daily_pnl"]))
            for row in pnl
        }
        fills_by_day: dict[str, list[dict[str, Any]]] = {}
        try:
            fills = (
                self._run(
                    "SELECT symbol, quantity, commission, commission_asset, trade_time "
                    "FROM trades WHERE trade_time >= :first AND trade_time < :after",
                    {
                        "first": datetime.combine(first, datetime.min.time()),
                        "after": datetime.combine(
                            last + timedelta(days=1), datetime.min.time()
                        ),
                    },
                )
                .mappings()
                .all()
            )
        except IndexError:
            fills_by_day = {}
        else:
            for fill in fills:
                item = dict(fill)
                symbol = item.get("symbol")
                try:
                    filters = _exchange_info.get(symbol) if symbol else None
                except (OSError, ValueError):
                    filters = None
                if filters:
                    item.update(filters)
                fills_by_day.setdefault(
                    _as_day(item["trade_time"]).isoformat(), []
                ).append(item)
        result, cumulative = [], Decimal("0")
        trailing_variances: list[Decimal] = []
        fallback = fallback_limits()
        known = {_as_day(row["day"]).isoformat(): row for row in days}
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            key, row = day.isoformat(), known.get(day.isoformat())
            exchange = (
                Decimal(str(row["realized_pnl"])) + Decimal(str(row["commission"]))
                if row
                else Decimal("0")
            )
            ledger = pnl_by_day.get(key)
            variance = ledger - exchange if ledger is not None else Decimal("0")
            cumulative += variance
            tolerance = calculate_tolerance(
                (row.get("fills", []) if row else []) + fills_by_day.get(key, []),
                trailing_variances,
                fallback=Decimal(fallback["daily"]),
            )
            day_fills = (row.get("fills", []) if row else []) + fills_by_day.get(
                key, []
            )
            fills_by_symbol: dict[str, list[dict[str, Any]]] = {}
            for fill in day_fills:
                symbol = str(fill.get("symbol", "unknown"))
                fills_by_symbol.setdefault(symbol, []).append(fill)
            symbol_exchange = {
                symbol: sum(
                    (
                        Decimal(str(fill.get("realized_pnl", 0)))
                        + Decimal(str(fill.get("commission", 0)))
                    )
                    for fill in symbol_fills
                )
                for symbol, symbol_fills in fills_by_symbol.items()
            }
            symbol_tolerances = {
                symbol: calculate_tolerance(
                    symbol_fills,
                    trailing_variances,
                    fallback=Decimal(fallback["daily"]),
                )
                for symbol, symbol_fills in fills_by_symbol.items()
            }
            cumulative_samples = (trailing_variances + [variance])[-30:]
            cumulative_tolerance = max(
                FALLBACK_CUMULATIVE,
                Decimal(
                    calculate_tolerance(
                        [], cumulative_samples, fallback=FALLBACK_CUMULATIVE
                    )["amount"]
                ),
            )
            status = (
                "incomplete"
                if row is None or ledger is None
                else ("tied" if variance == 0 else "unconfigured")
            )
            is_break = abs(variance) > Decimal(tolerance["amount"])
            if is_break:
                status = "break"
            result.append(
                {
                    "day": key,
                    "realized_and_fees": {
                        "exchange": str(exchange),
                        "ledger": str(ledger) if ledger is not None else None,
                        "variance": str(variance),
                    },
                    "funding": {
                        "exchange": str(row["funding_fee"]) if row else "0",
                        "ledger": None,
                        "status": "unbooked_by_design",
                    },
                    "other_income_total": str(row["other_income_total"])
                    if row
                    else "0",
                    "unexplained": str(variance),
                    "attribution": {
                        "by_symbol": {
                            symbol: {
                                "exchange_realized_and_fees": str(amount),
                                "ledger_realized_and_fees": None,
                                "unexplained": None,
                            }
                            for symbol, amount in symbol_exchange.items()
                        },
                        "method": "exchange fills grouped by symbol; ledger daily P&L is not symbol-labelled",
                    },
                    "cumulative_variance": str(cumulative),
                    "tolerance": {
                        "daily": tolerance,
                        "symbol_days": symbol_tolerances,
                        "cumulative": {
                            "amount": str(cumulative_tolerance),
                            "source": (
                                "source: variance"
                                if len(cumulative_samples) >= 30
                                else "source: fallback"
                            ),
                        },
                        "per_item": {
                            "amount": fallback["per_item"],
                            "source": "source: fallback",
                        },
                    },
                    "break": is_break,
                    "status": status,
                    "roll_forward": {
                        "difference_class": "provisional"
                        if row and not row["is_final"]
                        else "opening_missing"
                    },
                }
            )
            trailing_variances.append(variance)
        return {
            "from": first.isoformat(),
            "to": last.isoformat(),
            "incomplete": (
                not days
                or not pnl
                or any(day["status"] == "incomplete" for day in result)
            ),
            "source_status": {
                "exchange": "available" if days else "empty",
                "ledger": "available" if pnl else "empty",
            },
            "days": result,
            "cumulative_variance": str(cumulative),
        }

    async def live_closed_entry_order_ids_for_tieout(self) -> set[str]:
        """The live closed-entry ids, read on the caller's event loop (the Motor client's loop).

        The same semantics as the old in-thread read: empty when Mongo is absent in historic-only mode, else
        raise when Mongo is unavailable.
        """
        if self.mongodb is None:
            if getattr(self, "historic_only", False):
                return set()
            raise RuntimeError("MongoDB is not available")
        return await self.live_closed_entry_order_ids()

    async def positions_tieout_on_loop(self) -> dict[str, Any]:
        """``positions_tieout`` with its Motor read on the running loop and its MySQL work in a thread.

        Running the Motor read from a worker thread (``asyncio.run`` inside ``to_thread``) failed every
        time with "Future attached to a different loop" (petrosa-data-manager#837).
        """
        if self.mongodb is None:
            external_close_ids: set[str] | None = None
        else:
            external_close_ids = await self.live_closed_entry_order_ids_for_tieout()
        return await asyncio.to_thread(
            self.positions_tieout, external_close_ids=external_close_ids
        )

    def positions_tieout(
        self, *, external_close_ids: set[str] | None = None
    ) -> dict[str, Any]:
        """Compare latest exchange positions with open historic rows.

        ``external_close_ids``: the live closed-entry ids, read beforehand on the event loop
        (``positions_tieout_on_loop``). Without them this method is only valid when Mongo is absent.
        """
        if external_close_ids is None:
            if self.mongodb is not None:
                # Never read Motor from here: this runs in a worker thread (#837).
                raise RuntimeError(
                    "positions_tieout needs external_close_ids read on the event loop; "
                    "use positions_tieout_on_loop()"
                )
            external_close_ids = set()
        snapshot = (
            self._run(
                "SELECT * FROM ledger_exchange_positions_snapshot ORDER BY as_of_ms DESC LIMIT 1"
            )
            .mappings()
            .first()
        )
        if not snapshot:
            return {
                "incomplete": True,
                "source_status": {
                    "exchange": "unavailable",
                    "ledger": "not_read",
                },
                "ledger_open_rows": [],
                "exchange_positions": [],
                "phantom_rows": [],
                "quantity_tieout": [],
                "quantity_mismatches": [],
            }
        exchange = (
            self._run(
                "SELECT symbol, position_side, quantity FROM ledger_exchange_positions WHERE as_of_ms=:as_of_ms",
                {"as_of_ms": snapshot["as_of_ms"]},
            )
            .mappings()
            .all()
        )

        ledger = (
            self._run(
                "SELECT entry_order_id, symbol, position_side, quantity "
                "FROM positions WHERE status IN ('open','partially_closed')"
            )
            .mappings()
            .all()
        )
        exchange_quantities: dict[tuple[str, str], Decimal] = {}
        exchange_rows = []
        for row in exchange:
            side = {"BUY": "LONG", "SELL": "SHORT"}.get(
                str(row["position_side"]).upper(), str(row["position_side"]).upper()
            )
            key = (row["symbol"], side)
            exchange_quantities[key] = exchange_quantities.get(key, Decimal("0")) + abs(
                Decimal(str(row["quantity"] or 0))
            )
            exchange_rows.append(
                {
                    "symbol": row["symbol"],
                    "position_side": side,
                    "exchange_positions": 1,
                    "quantity": str(row["quantity"]),
                }
            )
        grouped: dict[tuple[str, str], int] = {}
        ledger_quantity: dict[tuple[str, str], Decimal] = {}
        for row in ledger:
            if str(row.get("entry_order_id") or "") in external_close_ids:
                continue
            side = {"BUY": "LONG", "SELL": "SHORT"}.get(
                str(row["position_side"]).upper(), str(row["position_side"]).upper()
            )
            grouped[(row["symbol"], side)] = grouped.get((row["symbol"], side), 0) + 1
            ledger_quantity[(row["symbol"], side)] = ledger_quantity.get(
                (row["symbol"], side), Decimal("0")
            ) + Decimal(str(row["quantity"] or 0))
        open_rows = [
            {"symbol": s, "position_side": side, "ledger_open_rows": count}
            for (s, side), count in grouped.items()
        ]
        phantom = [
            row
            for row in open_rows
            if (row["symbol"], row["position_side"]) not in exchange_quantities
        ]
        # Quantities, not only row counts (petrosa-tradeengine#739): tradeengine writes one row per entry
        # while the exchange holds one netted position per (symbol, side), so counts always differ; the
        # open quantity of the rows has to equal the exchange quantity.
        quantity_tieout = []
        for key in sorted(set(ledger_quantity) | set(exchange_quantities)):
            ledger_qty = ledger_quantity.get(key, Decimal("0"))
            exchange_qty = exchange_quantities.get(key, Decimal("0"))
            difference = ledger_qty - exchange_qty
            if abs(difference) <= QUANTITY_TOLERANCE:
                status = "tied"
                explanation = (
                    "Ledger and exchange quantities match within the 0.01 tolerance."
                )
            elif difference > 0:
                status = "ledger_exceeds_exchange"
                explanation = "Ledger open quantity exceeds the exchange quantity."
            else:
                status = "exchange_exceeds_ledger"
                explanation = "Exchange quantity exceeds the ledger open quantity."
            quantity_tieout.append(
                {
                    "symbol": key[0],
                    "position_side": key[1],
                    "ledger_open_rows": grouped.get(key, 0),
                    "ledger_open_quantity": str(ledger_qty),
                    "exchange_quantity": str(exchange_qty),
                    "difference": str(difference),
                    "status": status,
                    "explanation": explanation,
                }
            )
        return {
            "incomplete": not exchange or not ledger,
            "source_status": {
                "exchange": "available" if exchange else "empty",
                "ledger": "available" if ledger else "empty",
            },
            "as_of_ms": snapshot["as_of_ms"],
            "ledger_open_rows": open_rows,
            "exchange_positions": exchange_rows,
            "phantom_rows": phantom,
            "quantity_tieout": quantity_tieout,
            "quantity_mismatches": [
                row for row in quantity_tieout if row["status"] != "tied"
            ],
        }

    def round_overlay_snapshot(self) -> dict[str, Any] | None:
        """Read the latest full exchange position snapshot without changing ledger state."""
        snapshot = (
            self._run(
                "SELECT as_of_ms FROM ledger_exchange_positions_snapshot "
                "ORDER BY as_of_ms DESC LIMIT 1"
            )
            .mappings()
            .first()
        )
        if not snapshot:
            return {"as_of_ms": None, "rows": []}
        as_of_ms = snapshot.get("as_of_ms")
        if as_of_ms is None:
            return {"as_of_ms": None, "rows": []}
        rows = (
            self._run(
                "SELECT symbol, position_side, quantity FROM ledger_exchange_positions "
                "WHERE as_of_ms=:as_of_ms",
                {"as_of_ms": as_of_ms},
            )
            .mappings()
            .all()
        )
        return {
            "as_of_ms": int(as_of_ms),
            "rows": [dict(row) for row in rows],
        }

    def latest_positions_unrealized(self) -> dict[str, Any]:
        """The latest stored exchange positions snapshot with the exchange's unrealized P&L per position (#994)."""
        snapshot = (
            self._run(
                "SELECT as_of_ms FROM ledger_exchange_positions_snapshot "
                "ORDER BY as_of_ms DESC LIMIT 1"
            )
            .mappings()
            .first()
        )
        if not snapshot or snapshot.get("as_of_ms") is None:
            return {"as_of_ms": None, "rows": []}
        rows = (
            self._run(
                "SELECT symbol, position_side, unrealized_pnl FROM ledger_exchange_positions "
                "WHERE as_of_ms=:as_of_ms",
                {"as_of_ms": snapshot["as_of_ms"]},
            )
            .mappings()
            .all()
        )
        return {"as_of_ms": int(snapshot["as_of_ms"]), "rows": [dict(r) for r in rows]}

    def round_exchange_history(self) -> dict[str, Any]:
        """Read the exchange position snapshot series after the cut-over.

        The cut-over is the first stored exchange snapshot: before it there is no exchange history, so a
        synthetic close there is excluded rather than mis-priced. The tagged union keeps the three
        logical reads in one MySQL round trip while preserving the existing response shape.
        """
        _version, history = self.round_exchange_history_with_version()
        return history

    def round_exchange_history_with_version(
        self,
    ) -> tuple[tuple[int | None, int | None, int], dict[str, Any]]:
        """Read exchange history and derive its cache identity.

        The first read, and one every few hours, loads the whole series in one MySQL round trip. Later reads
        load only the snapshots from the newest complete one on and splice them onto the checkpoint, so a
        cache miss no longer pulls and regroups the whole cut-over-to-now series on the GIL (#1006).
        """
        key = id(self.mysql)
        with _EXCHANGE_HISTORY_LOCK:
            checkpoint = _EXCHANGE_HISTORY_CHECKPOINTS.get(key)
            if (
                checkpoint is not None
                and checkpoint.mysql is self.mysql
                and monotonic() - checkpoint.full_at
                < _EXCHANGE_HISTORY_FULL_REFRESH_SECONDS
                and self._extend_history_checkpoint(checkpoint)
            ):
                return self._history_from_checkpoint(checkpoint)
            _EXCHANGE_HISTORY_CHECKPOINTS.pop(key, None)
            checkpoint, snapshot_times = self._full_history_checkpoint()
            if checkpoint is None:
                return (None, None, 0), {"cut_over_ms": None, "snapshots": []}
            if len(snapshot_times) != len(checkpoint.keys):
                # Position rows at a time with no snapshot row: the version counts snapshot rows only, so keep
                # the previous full-read behaviour and do not checkpoint (petrosa-data-manager#1006).
                logger.warning(
                    "exchange history: %d position times have no snapshot row; full read, no checkpoint",
                    len(checkpoint.keys) - len(snapshot_times),
                )
                return (
                    (checkpoint.keys[0], max(snapshot_times), len(snapshot_times)),
                    {
                        "cut_over_ms": checkpoint.keys[0],
                        "snapshots": checkpoint.snapshots,
                    },
                )
            _EXCHANGE_HISTORY_CHECKPOINTS[key] = checkpoint
            return self._history_from_checkpoint(checkpoint)

    @staticmethod
    def _history_from_checkpoint(
        checkpoint: _HistoryCheckpoint,
    ) -> tuple[tuple[int | None, int | None, int], dict[str, Any]]:
        cut_over_ms = checkpoint.keys[0]
        return (
            (cut_over_ms, checkpoint.keys[-1], len(checkpoint.keys)),
            {"cut_over_ms": cut_over_ms, "snapshots": list(checkpoint.snapshots)},
        )

    def _history_rows(self, start: int | None = None) -> Any:
        if start is None:
            statement = (
                f"{_EXCHANGE_SNAPSHOT_SELECT} UNION ALL {_EXCHANGE_POSITION_SELECT} "
                "WHERE as_of_ms >= ("
                "SELECT MIN(as_of_ms) FROM ledger_exchange_positions_snapshot"
                ") ORDER BY as_of_ms"
            )
            return self._run(statement).mappings().all()
        statement = (
            f"{_EXCHANGE_SNAPSHOT_SELECT} WHERE as_of_ms >= :start UNION ALL "
            f"{_EXCHANGE_POSITION_SELECT} WHERE as_of_ms >= :start ORDER BY as_of_ms"
        )
        return self._run(statement, {"start": start}).mappings().all()

    def _full_history_checkpoint(self) -> tuple[_HistoryCheckpoint | None, set[int]]:
        snapshots, expected, snapshot_times = _fold_exchange_history_rows(
            self._history_rows()
        )
        if not snapshot_times:
            return None, snapshot_times
        keys = sorted(snapshots)
        return _HistoryCheckpoint(
            mysql=self.mysql,
            full_at=monotonic(),
            keys=keys,
            snapshots=[snapshots[key] for key in keys],
            incomplete={
                key
                for key, count in expected.items()
                if len(snapshots[key]["rows"]) < count
            },
        ), snapshot_times

    def _extend_history_checkpoint(self, checkpoint: _HistoryCheckpoint) -> bool:
        """Splice the new snapshots onto the checkpoint; False means it no longer matches MySQL."""
        newest = checkpoint.keys[-1]
        dead = {
            key
            for key in checkpoint.incomplete
            if newest - key > _EXCHANGE_HISTORY_INCOMPLETE_GRACE_MS
        }
        if dead:
            logger.warning(
                "exchange history: %d snapshots still short of their position_count after %d s "
                "(oldest as_of_ms=%d); no longer re-read until the next full read",
                len(dead),
                _EXCHANGE_HISTORY_INCOMPLETE_GRACE_MS // 1000,
                min(dead),
            )
            checkpoint.incomplete -= dead
        start = min([newest, *checkpoint.incomplete])
        snapshots, expected, snapshot_times = _fold_exchange_history_rows(
            self._history_rows(start)
        )
        keep = bisect_left(checkpoint.keys, start)
        new_keys = sorted(snapshots)
        # The snapshot rows below ``start`` are untouched; those from ``start`` on are replaced.
        merged_keys = checkpoint.keys[:keep] + new_keys
        if len(snapshot_times) != len(snapshots) or not merged_keys:
            return False
        check = (
            self._run(
                "SELECT MIN(as_of_ms) AS earliest, COUNT(*) AS snapshot_count "
                "FROM ledger_exchange_positions_snapshot WHERE as_of_ms <= :latest",
                {"latest": merged_keys[-1]},
            )
            .mappings()
            .first()
        )
        if (
            not check
            or check["earliest"] is None
            or int(check["earliest"]) != merged_keys[0]
            or int(check["snapshot_count"]) != len(merged_keys)
        ):
            return False
        del checkpoint.keys[keep:]
        del checkpoint.snapshots[keep:]
        checkpoint.keys.extend(new_keys)
        checkpoint.snapshots.extend(snapshots[key] for key in new_keys)
        checkpoint.incomplete = {
            key for key in checkpoint.incomplete if key < start
        } | {
            key
            for key, count in expected.items()
            if len(snapshots[key]["rows"]) < count
        }
        return True

    def round_exchange_history_version(self) -> tuple[int | None, int | None, int]:
        """Return the snapshot identity used to reuse the exchange-history read."""
        row = (
            self._run(
                "SELECT MIN(as_of_ms) AS earliest, MAX(as_of_ms) AS latest, "
                "COUNT(DISTINCT as_of_ms) AS snapshot_count "
                "FROM ledger_exchange_positions_snapshot"
            )
            .mappings()
            .first()
        )
        if not row or row["earliest"] is None:
            return None, None, 0
        return int(row["earliest"]), int(row["latest"]), int(row["snapshot_count"])

    async def _live_closed_ids_of_status(
        self, store: Any, name: str, status: str, limit: int
    ) -> list[str]:
        """The ids of one status, read packed; read one document per id when the packed form cannot carry them."""
        try:
            packed = await store.aggregate(
                _live_closed_ids_pipeline(status, limit)
            ).to_list(length=1)
            if not packed:
                return []  # no matching row means no $group document at all
            ids = [i for chunk in packed[0]["chunks"] for i in chunk.split("\n")[:-1]]
            if len(ids) == packed[0]["count"]:
                return ids
            reason = "an id contains the separator"
        except OperationFailure as exc:
            # The server refused the packed form, such as a result above the 16 MB document limit.
            reason = f"{type(exc).__name__} code {exc.code}"
        logger.warning(
            "live closed entry order ids: packed read of %s.%s not usable (%s), reading one document per id",
            name,
            status,
            reason,
        )
        rows = (
            await store.find(
                {"status": status, "entry_order_id": {"$ne": None}},
                {"entry_order_id": 1, "_id": 0},
            )
            .limit(limit)
            .to_list(length=limit)
        )
        return [str(row["entry_order_id"]) for row in rows]

    async def live_closed_entry_order_ids(self) -> set[str]:
        """Entry order ids closed according to the LIVE position stores (Mongo ``positions`` and ``strategy_positions``).

        The MySQL position tables are a frozen historic copy (``positions`` stops at 2026-09-26, ``strategy_positions``
        is empty), so the closures written since, such as the open-row reconciler's ``reconciled_to_exchange`` (te#747),
        are only here. Only closes with no strategy exit count (``EXTERNAL_CLOSE_POSITION_STATUSES``): a live ``closed``
        row is a real exit whose fill already consumed the lot, so listing it here would hide a real open lot when FIFO
        and the stored ``position_id`` disagree. Raises when Mongo is not available: the caller must not treat that as
        "nothing is closed".
        """
        if self.mongodb is None:
            raise RuntimeError("MongoDB is not available")
        read_limit = LIVE_CLOSED_ENTRY_ORDER_IDS_LIMIT + 1
        started = monotonic()
        reads = [
            (collection, status)
            for collection in ("positions", "strategy_positions")
            for status in EXTERNAL_CLOSE_POSITION_STATUSES
        ]
        # Started together: an empty read still takes a full round trip (#1159). All are awaited before a failure is
        # raised, so none is left running on the shared client.
        results = await asyncio.gather(
            *(
                self._live_closed_ids_of_status(
                    self.mongodb.db[collection], collection, status, read_limit
                )
                for collection, status in reads
            ),
            return_exceptions=True,
        )
        ids: set[str] = set()
        row_counts: dict[str, int] = {}
        for (collection, status), result in zip(reads, results, strict=True):
            if isinstance(result, BaseException):
                raise result
            row_counts[f"{collection}.{status}"] = len(result)
            ids.update(result)
        if sum(row_counts.values()) > LIVE_CLOSED_ENTRY_ORDER_IDS_LIMIT:
            raise RuntimeError(
                f"live closed entry order read exceeded {LIVE_CLOSED_ENTRY_ORDER_IDS_LIMIT} rows"
            )
        # WARNING because production runs at that level: this is the only record of the read's real size and time.
        logger.warning(
            "live closed entry order ids read: %d ids in %.2fs (rows %s)",
            len(ids),
            monotonic() - started,
            row_counts,
        )
        return ids

    def closed_entry_order_ids(self) -> set[str]:
        """Entry order ids closed according to the MySQL position tables (a frozen historic copy; see
        ``live_closed_entry_order_ids`` for the live stores)."""
        rows = (
            self._run(
                "SELECT entry_order_id FROM positions WHERE status IN "
                "('closed','closed_externally','reconciled_to_exchange') "
                "AND entry_order_id IS NOT NULL "
                "UNION SELECT entry_order_id FROM strategy_positions WHERE status IN "
                "('closed','closed_externally','reconciled_to_exchange') "
                "AND entry_order_id IS NOT NULL"
            )
            .scalars()
            .all()
        )
        return {str(value) for value in rows}
