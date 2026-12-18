"""Per-strategy stats from the exchange ground truth (petrosa-data-manager#842).

Input: the output of :func:`data_manager.services.exchange_episodes.build_ground_truth_v2`, i.e. the account's
flat-to-flat exchange episodes reconciled to the exchange ledger (petrosa-data-manager#844). Output: per strategy,
the two contracts CIO already reads, so CIO needs no change:

- ``performance``: the ``stats`` of ``/analysis/performance/{strategy}`` (wins, losses, win rate, win-rate delta,
  trailing loss streak, realized P&L, trend);
- ``rounds``: the per-strategy entry of ``/analysis/rounds`` (closed rounds, W/L, rate per day, median holding,
  first fill, last close, open rounds).

**Multi-strategy episodes (rule A, the user's decision on #842).** One exchange position is often opened by several
strategies. Each participant gets the episode's P&L in proportion to its share of the opening quantity, and the
episode's outcome (win or loss) counts fully for every participant. So no strategy ever looks better because its
losses sit in a shared position (attributed-only counting hid iceberg_detector's -347 as -22), and no bystander is
charged a loss it did not carry (full-loss counting charged a 1-4 % participant -370).

Edges: episodes still open at the window end, and episodes whose opening fills are before the window, are left out
of W/L and P&L. An episode with an unknown net (a non-USDT fee) counts in ``net_unknown``, never as a win, a loss
or zero. A strategy with no closed episode gets no win rate (``None``): no data is unknown, never zero.
Pure: no I/O.
"""

from __future__ import annotations

import statistics
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from data_manager.services.scorecard_funding import Exposure, allocate_funding

RULE = "A: quantity-share P&L, shared outcome counts for every participant"
STATS_SOURCE = "exchange_ground_truth"
_EXCLUDED = ("open_at_window_end", "started_before_window")

#: Why a per-strategy value is null on the strategy P&L route (petrosa-data-manager#994). The ground truth holds
#: closed exchange episodes only: it has no mark price for open lots and no per-strategy funding income.
UNREALIZED_UNAVAILABLE = "no_mark_price_in_ground_truth"
FUNDING_UNAVAILABLE = "no_per_strategy_funding_in_ground_truth"
AVAILABLE = "available"
#: Step 2 of #994: the refresh job fills both values from stored data. These say why one could not be filled.
POSITIONS_UNAVAILABLE = "no_fresh_exchange_positions_snapshot"
FUNDING_LEDGER_UNAVAILABLE = "funding_ledger_unreadable"
FUNDING_NO_WHOLE_DAY = "window_has_no_whole_utc_day_with_funding_ledger"
#: Key of the funding / unrealized that no strategy holds (no open round, unmapped share). Never a strategy id.
UNATTRIBUTED = "__unattributed__"
#: An exchange positions snapshot older than this (at compute time) is not used for unrealized P&L.
POSITIONS_MAX_AGE_SECONDS = 600.0


def value_status(value: Any, reason: str) -> str:
    """``available`` when the value is present, else the reason it is not: null never has to be guessed at."""
    return AVAILABLE if value is not None else reason


def _iso(ms: int | float | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(float(ms) / 1000.0, tz=UTC).isoformat()


def _participants(episode: dict[str, Any]) -> dict[str, float]:
    """Each participating strategy and its share of the episode's opening quantity."""
    if episode.get("status") == "attributed" and episode.get("strategy_id"):
        return {str(episode["strategy_id"]): 1.0}
    shares = episode.get("strategy_shares") or {}
    return {str(s): float(w) for s, w in shares.items() if float(w) > 0}


def _risk_at_entry(episode: dict[str, Any], strategy: str) -> float | None:
    """The strategy's risk at entry in this episode: sum over its rows of qty x entry x stop distance.

    Rows are the strategy position rows linked to the episode by their entry order id (entries are reliable;
    petrosa-tradeengine#838 only affects exits, and #837's stale "open" status doesn't change a row's entry stop).
    Unknown (None) when the strategy has no linked row or any of its rows lacks a usable stop, entry or quantity:
    a partial risk would overstate R.
    """
    from data_manager.services.strategy_net_r import stop_fraction_of

    rows = [
        r for r in episode.get("ledger_rows") or [] if r.get("strategy_id") == strategy
    ]
    if not rows:
        return None
    risk = 0.0
    for row in rows:
        fraction = stop_fraction_of(row.get("entry_price"), row.get("stop_loss_price"))
        try:
            quantity = float(row.get("entry_quantity"))
            entry = float(row.get("entry_price"))
        except (TypeError, ValueError):
            return None
        if fraction is None or quantity <= 0 or entry <= 0:
            return None
        risk += quantity * entry * float(fraction)
    return risk if risk > 0 else None


def allocate_strategy_funding(
    ground_truth: dict[str, Any], funding: dict[tuple[str, date], Decimal]
) -> dict[str, dict[str, float]]:
    """Funding income (negative = paid) per UTC day and strategy, from the stored per-symbol-day totals (#994).

    Each episode, closed or open, is an exposure of the existing funding allocator (entry notional x marks held).
    An episode's funding is split by its strategy shares (rule A); the part no strategy holds (unmapped share, an
    episode with no known strategy, a symbol-day no episode was open on) goes to ``UNATTRIBUTED``. So for each day
    the strategies plus ``UNATTRIBUTED`` add up to that day's account funding. Hedged same-symbol legs are only
    approximated, as in the scorecard allocation.
    """
    exposures, shares = [], {}
    for episode in ground_truth.get("episodes") or []:
        key = int(episode["episode"])
        opened = episode.get("open_time_ms")
        if opened is None:
            continue
        closed = episode.get("close_time_ms")
        exposures.append(
            Exposure(
                key=key,
                symbol=str(episode.get("symbol")),
                opened_at=datetime.fromtimestamp(opened / 1000.0, tz=UTC),
                closed_at=None
                if closed is None
                else datetime.fromtimestamp(closed / 1000.0, tz=UTC),
                entry_notional=Decimal(str(episode.get("entry_notional") or 0)),
                position_side=str(episode.get("position_side") or "NET"),
            )
        )
        shares[key] = _participants(episode)
    allocation = allocate_funding(exposures, funding)
    out: dict[str, dict[str, Decimal]] = {}
    for (key, day), value in allocation.by_round_day.items():
        bucket = out.setdefault(day.isoformat(), {})
        held = Decimal("0")
        for strategy, share in shares.get(key, {}).items():
            part = value * Decimal(str(share))
            held += part
            bucket[strategy] = bucket.get(strategy, Decimal("0")) + part
        bucket[UNATTRIBUTED] = bucket.get(UNATTRIBUTED, Decimal("0")) + (value - held)
    for (_symbol, day), value in allocation.unallocated.items():
        bucket = out.setdefault(day.isoformat(), {})
        bucket[UNATTRIBUTED] = bucket.get(UNATTRIBUTED, Decimal("0")) + value
    return {d: {k: float(v) for k, v in b.items()} for d, b in sorted(out.items())}


def allocate_unrealized(
    ground_truth: dict[str, Any], positions: dict[str, Any] | None, *, now_ms: float
) -> dict[str, Any] | None:
    """The exchange's unrealized P&L per open position, split over the strategies that opened it (#994).

    ``positions`` is the latest stored exchange positions snapshot (``as_of_ms`` and rows with ``symbol``,
    ``position_side``, ``unrealized_pnl``, which the exchange computes at its own mark price): no Binance call.
    A position is matched to the open episode of the same symbol and side and split by the episode's strategy
    shares (rule A); the rest, and a position no open episode explains, is ``UNATTRIBUTED``. None when there is
    no snapshot or it is older than ``POSITIONS_MAX_AGE_SECONDS``: unknown is never zero.
    """
    as_of = (positions or {}).get("as_of_ms")
    if as_of is None or now_ms - float(as_of) > POSITIONS_MAX_AGE_SECONDS * 1000.0:
        return None
    open_shares = {
        (str(ep.get("symbol")), str(ep.get("position_side"))): _participants(ep)
        for ep in ground_truth.get("episodes") or []
        if ep.get("close_time_ms") is None
    }
    by_strategy: dict[str, Decimal] = {}
    unattributed = total = Decimal("0")
    for row in positions.get("rows") or []:
        value = Decimal(str(row.get("unrealized_pnl") or 0))
        total += value
        held = Decimal("0")
        for strategy, share in open_shares.get(
            (str(row.get("symbol")), str(row.get("position_side"))), {}
        ).items():
            part = value * Decimal(str(share))
            held += part
            by_strategy[strategy] = by_strategy.get(strategy, Decimal("0")) + part
        unattributed += value - held
    return {
        "as_of_ms": int(as_of),
        "by_strategy": {s: float(v) for s, v in sorted(by_strategy.items())},
        "unattributed_usd": float(unattributed),
        "exchange_total_usd": float(total),
    }


def build_strategy_stats(
    ground_truth: dict[str, Any],
    *,
    window_days: float,
    funding_daily: dict[str, dict[str, float]] | None = None,
    unrealized: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per strategy: ``performance`` and ``rounds`` in CIO's contracts, plus the P&L shares behind them."""
    from data_manager.api.routes.analysis import outcome_stats

    closed: dict[str, list[tuple[int, bool, float, float, dict[str, Any]]]] = {}
    unknown: dict[str, int] = {}
    open_rounds: dict[str, list[int]] = {}
    for episode in ground_truth.get("episodes") or []:
        parts = _participants(episode)
        if not parts:
            continue
        status = episode.get("status")
        if status == "open_at_window_end":
            for strategy in parts:
                open_rounds.setdefault(strategy, []).append(
                    int(episode.get("open_time_ms") or 0)
                )
            continue
        if status in _EXCLUDED or episode.get("close_time_ms") is None:
            continue
        net = episode.get("net_pnl")
        for strategy, share in parts.items():
            if net is None:
                unknown[strategy] = unknown.get(strategy, 0) + 1
                continue
            closed.setdefault(strategy, []).append(
                (
                    int(episode["close_time_ms"]),
                    float(net) > 0,
                    share,
                    float(net),
                    episode,
                )
            )

    stats: dict[str, dict[str, Any]] = {}
    funded = {s for day in (funding_daily or {}).values() for s in day} - {UNATTRIBUTED}
    marked = set((unrealized or {}).get("by_strategy") or ())
    for strategy in sorted(
        set(closed) | set(unknown) | set(open_rounds) | funded | marked
    ):
        rows = sorted(closed.get(strategy, []), key=lambda r: r[0])
        outcome = outcome_stats([won for _, won, _, _, _ in rows])
        realized = sum(
            share * float(ep.get("realized_pnl") or 0.0) for _, _, share, _, ep in rows
        )
        commission = sum(
            share * float(ep.get("commission") or 0.0) for _, _, share, _, ep in rows
        )
        net = sum(share * value for _, _, share, value, _ in rows)
        holdings = [
            (ep["close_time_ms"] - ep["open_time_ms"]) / 1000.0
            for _, _, _, _, ep in rows
            if ep.get("open_time_ms") is not None
        ]
        fills = sum(len(ep.get("fill_ids") or ()) for _, _, _, _, ep in rows)
        opened = [
            ep.get("open_time_ms") for _, _, _, _, ep in rows if ep.get("open_time_ms")
        ]
        open_at = open_rounds.get(strategy, [])
        stats[strategy] = {
            "performance": {
                "win_rate": outcome["win_rate"],
                "win_rate_delta": outcome["win_rate_delta"],
                "win_rate_delta_window": outcome["win_rate_delta_window"],
                "win_rate_delta_se": outcome["win_rate_delta_se"],
                "wins": outcome["wins"],
                "losses": outcome["losses"],
                "consecutive_losses": outcome["consecutive_losses"],
                "recent_pnl_trend": (
                    "positive" if net > 0 else "negative" if net < 0 else "neutral"
                ),
                "realized_pnl": realized if rows else None,
                "unrealized_pnl": None
                if unrealized is None
                else unrealized["by_strategy"].get(strategy, 0.0),
                "net_pnl": net if rows else None,
                "commission": commission if rows else None,
                "funding_pnl": None
                if funding_daily is None
                else sum(day.get(strategy, 0.0) for day in funding_daily.values()),
                "payoff": (
                    abs(sum(share * value for _, won, share, value, _ in rows if won))
                    / abs(
                        sum(
                            share * value for _, won, share, value, _ in rows if not won
                        )
                    )
                    if any(not won for _, won, _, _, _ in rows)
                    and any(won for _, won, _, _, _ in rows)
                    else None
                ),
                "expectancy": net / len(rows) if rows else None,
                "net_unknown": unknown.get(strategy, 0),
            },
            "rounds": {
                "fills": fills,
                "closed_rounds": len(rows),
                "closed_rounds_in_window": len(rows),
                "open_rounds": len(open_at),
                "wins": outcome["wins"],
                "losses": outcome["losses"],
                "n": len(rows),
                "window_days": window_days,
                "closed_round_rate_per_day": (len(rows) / window_days)
                if window_days
                else None,
                "median_holding_seconds": statistics.median(holdings)
                if holdings
                else None,
                "holding_source": "median" if holdings else None,
                "first_fill_at": _iso(min(opened)) if opened else None,
                "last_closed_at": _iso(rows[-1][0]) if rows else None,
                "oldest_open_round_opened_at": _iso(min(open_at)) if open_at else None,
                "realized_pnl_closed_rounds": realized if rows else None,
            },
            "shared_episodes": sum(
                1 for *_, ep in rows if ep.get("status") != "attributed"
            ),
            "net_r": _net_r(strategy, rows),
        }
    return stats


#: Net P&L in USD under which strategy net + unattributed and the ledger net count as equal (float rounding only).
LEDGER_TOLERANCE_USD = 1e-6
#: A request may start this much before the snapshot window (the window slides with every refresh).
WINDOW_START_SLACK = timedelta(hours=1)


class WindowNotServed(ValueError):
    """The requested window cannot be answered from the snapshot (the route answers 422)."""


def compact_episodes(ground_truth: dict[str, Any]) -> list[dict[str, Any]]:
    """The closed episodes reduced to what a windowed P&L read needs, stored in the snapshot (#967)."""
    out = []
    for episode in ground_truth.get("episodes") or []:
        if episode.get("status") in _EXCLUDED or episode.get("close_time_ms") is None:
            continue
        out.append(
            {
                "close_time_ms": int(episode["close_time_ms"]),
                "open_time_ms": episode.get("open_time_ms"),
                "status": episode.get("status"),
                "shares": _participants(episode),
                "net_pnl": episode.get("net_pnl"),
                "realized_pnl": episode.get("realized_pnl"),
                "commission": episode.get("commission"),
            }
        )
    return out


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def serve_window(
    snapshot: dict[str, Any], requested_from: datetime, requested_to: datetime
) -> tuple[datetime, datetime]:
    """The part of the request the snapshot covers; raises :class:`WindowNotServed` when it covers none of it."""
    window = snapshot.get("window") or {}
    start, end = _as_utc(window.get("start")), _as_utc(window.get("end"))
    if start is None or end is None:
        raise WindowNotServed("the snapshot window is unknown")
    req_from = _as_utc(requested_from)
    req_to = _as_utc(requested_to)
    if req_from < start - WINDOW_START_SLACK:
        raise WindowNotServed(
            f"from is before the snapshot window start {start.isoformat()}"
        )
    served_from, served_to = max(req_from, start), min(req_to, end)
    if served_from >= served_to:
        raise WindowNotServed("the requested window is outside the snapshot window")
    return served_from, served_to


def window_funding(
    snapshot: dict[str, Any], served_from: datetime, served_to: datetime
) -> dict[str, Any]:
    """Funding per strategy over the whole UTC days inside the window that the stored ledger has (#994).

    The ledger books funding per UTC day, so a day cut by the window edge is left out; ``days`` names the days
    counted and ``missing_days`` the whole days the ledger has not stored yet. ``ledger_funding_usd`` is the
    account funding of the same days from the income ledger, so ``difference_usd`` is the sum check.
    """
    if "funding_daily" not in snapshot:
        return {"status": FUNDING_UNAVAILABLE}  # a snapshot from before #994 step 2
    daily = snapshot["funding_daily"]
    if daily is None:
        return {"status": FUNDING_LEDGER_UNAVAILABLE}
    first = (
        _as_utc(served_from) + timedelta(days=1) - timedelta(microseconds=1)
    ).date()
    last = _as_utc(served_to).date()  # exclusive: the day cut by the end is not whole
    whole = [
        (first + timedelta(days=i)).isoformat() for i in range((last - first).days)
    ]
    present = set(snapshot.get("funding_days") or ())
    days = [d for d in whole if d in present]
    if not days:
        return {"status": FUNDING_NO_WHOLE_DAY, "missing_days": whole}
    by_strategy: dict[str, float] = {}
    for day in days:
        for strategy, value in (daily.get(day) or {}).items():
            by_strategy[strategy] = by_strategy.get(strategy, 0.0) + value
    unattributed = by_strategy.pop(UNATTRIBUTED, 0.0)
    ledger = sum(
        (snapshot.get("income_daily") or {}).get(d, {}).get("funding_fee", 0.0)
        for d in days
    )
    difference = ledger - (sum(by_strategy.values()) + unattributed)
    return {
        "status": AVAILABLE,
        "days": days,
        "missing_days": [d for d in whole if d not in present],
        "by_strategy": by_strategy,
        "unattributed_usd": unattributed,
        "ledger_funding_usd": ledger,
        "difference_usd": difference,
        "tolerance_usd": LEDGER_TOLERANCE_USD,
        "within_tolerance": abs(difference) <= LEDGER_TOLERANCE_USD,
    }


def windowed_report(
    snapshot: dict[str, Any], served_from: datetime, served_to: datetime
) -> dict[str, Any]:
    """Per-strategy rows, the unattributed row and the ledger check for episodes closed in [from, to)."""
    from data_manager.api.routes.analysis import outcome_stats

    lo, hi = served_from.timestamp() * 1000.0, served_to.timestamp() * 1000.0
    per: dict[str, list[tuple[bool, float, float, float, float]]] = {}
    unknown: dict[str, int] = {}
    # Rounds CIO counts: opened inside the window too, because CIO replays only the fills inside it (#820). P&L,
    # fees and the ledger keep every episode closed in the window, so the income tie-out is unchanged.
    # The route replaces this count with CIO's own windowed round replay when that has run; this episode rule is
    # the fallback until then (it misses a position opened before the window that scales in inside it).
    # shortcut: a snapshot written before open_time_ms was stored counts by close time only until the next refresh.
    counted: dict[str, int] = {}
    ledger_net = ledger_realized = ledger_fees = 0.0
    ledger_episodes = net_unknown_episodes = 0
    unattributed: dict[str, dict[str, float]] = {}

    def add_unattributed(reason: str, net: float) -> None:
        bucket = unattributed.setdefault(reason, {"count": 0, "net_pnl_usd": 0.0})
        bucket["count"] += 1
        bucket["net_pnl_usd"] += net

    for ep in snapshot.get("episodes_compact") or []:
        if not lo <= ep["close_time_ms"] < hi:
            continue
        net = ep.get("net_pnl")
        shares = ep.get("shares") or {}
        for strategy in shares:
            if net is None:
                unknown[strategy] = unknown.get(strategy, 0) + 1
        if net is None:
            net_unknown_episodes += 1
            continue
        ledger_episodes += 1
        ledger_net += net
        ledger_realized += float(ep.get("realized_pnl") or 0.0)
        ledger_fees += float(ep.get("commission") or 0.0)
        opened = ep.get("open_time_ms")
        for strategy, share in shares.items():
            if opened is None or opened >= lo:
                counted[strategy] = counted.get(strategy, 0) + 1
            per.setdefault(strategy, []).append(
                (
                    net > 0,
                    share * net,
                    share * float(ep.get("realized_pnl") or 0.0),
                    share * float(ep.get("commission") or 0.0),
                    ep["close_time_ms"],
                )
            )
        rest = 1.0 - sum(shares.values())
        if not shares:
            add_unattributed(str(ep.get("status")), net)
        elif rest > 1e-9:
            add_unattributed("unmapped_share", rest * net)

    funding = window_funding(snapshot, served_from, served_to)
    unrealized = snapshot.get("unrealized")
    rows = []
    for strategy in sorted(
        set(per)
        | set(unknown)
        | set(funding.get("by_strategy") or ())
        | set((unrealized or {}).get("by_strategy") or ())
    ):
        funding_value = (
            funding["by_strategy"].get(strategy, 0.0)
            if funding["status"] == AVAILABLE
            else None
        )
        unrealized_value = (
            None if unrealized is None else unrealized["by_strategy"].get(strategy, 0.0)
        )
        items = sorted(per.get(strategy, []), key=lambda r: r[4])
        wins = [v for won, v, *_ in items if won]
        losses = [v for won, v, *_ in items if not won]
        total = sum(v for _, v, *_ in items)
        rows.append(
            {
                "strategy_id": strategy,
                "realized_pnl_usd": sum(r for _, _, r, _, _ in items)
                if items
                else None,
                "unrealized_pnl_usd": unrealized_value,
                "unrealized_pnl_usd_status": value_status(
                    unrealized_value,
                    UNREALIZED_UNAVAILABLE
                    if "unrealized" not in snapshot
                    else POSITIONS_UNAVAILABLE,
                ),
                "fees_usd": sum(f for _, _, _, f, _ in items) if items else None,
                "funding_usd": funding_value,
                "funding_usd_status": value_status(funding_value, funding["status"]),
                "net_pnl_usd": total if items else None,
                "trade_count": counted.get(strategy, 0),
                "win_rate": outcome_stats([w for w, *_ in items])["win_rate"],
                "payoff": abs(sum(wins)) / abs(sum(losses))
                if wins and losses
                else None,
                "expectancy_usd": total / len(items) if items else None,
                "open_rounds": (snapshot.get("strategies") or {})
                .get(strategy, {})
                .get("rounds", {})
                .get("open_rounds", 0),
                "net_unknown": unknown.get(strategy, 0),
            }
        )
    strategy_net = sum(r["net_pnl_usd"] or 0.0 for r in rows)
    unattributed_net = sum(b["net_pnl_usd"] for b in unattributed.values())
    difference = ledger_net - (strategy_net + unattributed_net)
    return {
        "strategies": rows,
        "unattributed": {
            "count": sum(int(b["count"]) for b in unattributed.values()),
            "net_pnl_usd": unattributed_net,
            "by_reason": dict(sorted(unattributed.items())),
        },
        "funding": {k: v for k, v in funding.items() if k != "by_strategy"},
        "unrealized": None
        if unrealized is None
        else {
            "as_of_ms": unrealized["as_of_ms"],
            "unattributed_usd": unrealized["unattributed_usd"],
            "exchange_total_usd": unrealized["exchange_total_usd"],
            "difference_usd": unrealized["exchange_total_usd"]
            - sum(unrealized["by_strategy"].values())
            - unrealized["unattributed_usd"],
        },
        "ledger": {
            "source": "exchange_fill_episodes",
            "episodes": ledger_episodes,
            "net_unknown_episodes": net_unknown_episodes,
            "realized_pnl_usd": ledger_realized,
            "fees_usd": ledger_fees,
            "net_pnl_usd": ledger_net,
            "strategy_net_pnl_usd": strategy_net,
            "difference_usd": difference,
            "tolerance_usd": LEDGER_TOLERANCE_USD,
            "within_tolerance": abs(difference) <= LEDGER_TOLERANCE_USD,
        },
    }


#: Net P&L in USD per whole UTC day under which the episode net and the exchange income net count as equal.
#: Episodes are cut by close time and income by fill time, so an entry fee can sit a day apart (the ledger
#: tie-out's daily fallback, ledger_tolerance.FALLBACK_DAILY).
INCOME_TOLERANCE_USD_PER_DAY = 1.0


def income_check(
    snapshot: dict[str, Any],
    served_from: datetime,
    served_to: datetime,
    episode_net: float,
) -> dict[str, Any]:
    """Compare the episode net with the exchange income (realized + commission) of the stored daily ledger.

    The ledger has one row set per UTC day, so only a window of whole UTC days can be compared; any other
    window answers ``window_not_day_aligned``. A missing day answers ``incomplete`` and names the days.
    """
    check: dict[str, Any] = {
        "source": "exchange_income_ledger",
        "tolerance_usd_per_day": INCOME_TOLERANCE_USD_PER_DAY,
    }
    served_from, served_to = _as_utc(served_from), _as_utc(served_to)
    # whole-day math is in UTC: a +02:00 midnight is not a UTC day boundary
    served_from, served_to = served_from.astimezone(UTC), served_to.astimezone(UTC)
    daily = snapshot.get("income_daily")
    if daily is None:
        return {**check, "status": "unavailable"}
    midnight = {"hour": 0, "minute": 0, "second": 0, "microsecond": 0}
    if served_from != served_from.replace(**midnight) or served_to != served_to.replace(
        **midnight
    ):
        return {**check, "status": "window_not_day_aligned"}
    days = [
        (served_from + timedelta(days=i)).date().isoformat()
        for i in range((served_to - served_from).days)
    ]
    missing = [d for d in days if d not in daily]
    if missing:
        return {**check, "status": "incomplete", "missing_days": missing}
    rows = [daily[d] for d in days]
    realized = sum(r["realized_pnl"] for r in rows)
    commission = sum(r["commission"] for r in rows)  # the exchange books it negative
    funding = sum(r["funding_fee"] for r in rows)
    difference = episode_net - (realized + commission)
    tolerance = INCOME_TOLERANCE_USD_PER_DAY * len(days)
    return {
        **check,
        "status": "compared",
        "days": len(days),
        "all_days_final": all(r["is_final"] for r in rows),
        "realized_pnl_usd": realized,
        "commission_usd": commission,
        "net_pnl_usd": realized + commission,
        "funding_usd": funding,
        "episode_net_pnl_usd": episode_net,
        "difference_usd": difference,
        "tolerance_usd": tolerance,
        "within_tolerance": abs(difference) <= tolerance,
    }


def apply_live_overlay(report: dict[str, Any], snapshot: dict[str, Any]) -> None:
    from data_manager.services.strategy_realized_live import apply_live_overlay as apply

    apply(report, snapshot)


def strategy_pnl_report(
    snapshot: dict[str, Any],
    *,
    strategy_ids: list[str] | None = None,
    requested_from: Any = None,
    requested_to: Any = None,
) -> dict[str, Any]:
    """Expose the snapshot's single exchange-truth source as a live P&L report.

    With a requested window and a snapshot that carries ``episodes_compact`` the rows, the ``unattributed`` row
    and the ``ledger`` check are computed for the served window (``window_served``); ``window`` stays the
    snapshot's own window. A snapshot from before #967 has no episodes: the snapshot rows are served and
    ``window_mode`` says ``snapshot``. ``unrealized_pnl_usd`` (open positions, the exchange's own unrealized
    P&L split by strategy share) and ``funding_usd`` (the stored funding ledger allocated to the rounds open at
    the funding marks) are filled by the refresh job when it could read them (#994 step 2); each row says so in
    ``unrealized_pnl_usd_status`` and ``funding_usd_status`` (``available`` or the reason). Neither is in
    ``net_pnl_usd``: that stays realized minus fees, so the income-ledger cross-check (#967) is unchanged.
    """
    windowed = None
    if (
        snapshot.get("episodes_compact") is not None
        and requested_from is not None
        and requested_to is not None
    ):
        served_from, served_to = serve_window(snapshot, requested_from, requested_to)
        windowed = windowed_report(snapshot, served_from, served_to)
    report = _snapshot_report(
        snapshot,
        strategy_ids=strategy_ids,
        requested_from=requested_from,
        requested_to=requested_to,
    )
    if windowed is None:
        report["window_mode"] = "snapshot"
        apply_live_overlay(report, snapshot)
        return report
    report.update(windowed)
    report["income_ledger"] = income_check(
        snapshot, served_from, served_to, windowed["ledger"]["net_pnl_usd"]
    )
    report["window_mode"] = "requested"
    report["window_served"] = {
        "from": served_from.isoformat(),
        "to": served_to.isoformat(),
    }
    apply_live_overlay(report, snapshot)
    return report


def _snapshot_report(
    snapshot: dict[str, Any],
    *,
    strategy_ids: list[str] | None = None,
    requested_from: Any = None,
    requested_to: Any = None,
) -> dict[str, Any]:
    source = snapshot.get("strategies") or {}
    names = sorted(set(source) | set(strategy_ids or ()))
    rows: list[dict[str, Any]] = []
    for strategy in names:
        entry = source.get(strategy) or {}
        performance = entry.get("performance") or {}
        rounds = entry.get("rounds") or {}
        realized = performance.get("realized_pnl")
        fees = performance.get("commission")
        net = performance.get("net_pnl")
        unrealized = performance.get("unrealized_pnl")
        funding = performance.get("funding_pnl")
        rows.append(
            {
                "strategy_id": strategy,
                "realized_pnl_usd": realized,
                "unrealized_pnl_usd": unrealized,
                "unrealized_pnl_usd_status": value_status(
                    unrealized,
                    UNREALIZED_UNAVAILABLE
                    if "unrealized" not in snapshot
                    else POSITIONS_UNAVAILABLE,
                ),
                "fees_usd": fees,
                "funding_usd": funding,
                "funding_usd_status": value_status(
                    funding,
                    FUNDING_UNAVAILABLE
                    if "funding_daily" not in snapshot
                    else FUNDING_LEDGER_UNAVAILABLE,
                ),
                "net_pnl_usd": net,
                "trade_count": rounds.get("closed_rounds", 0),
                "win_rate": performance.get("win_rate"),
                "payoff": performance.get("payoff"),
                "expectancy_usd": performance.get("expectancy"),
                "open_rounds": rounds.get("open_rounds", 0),
                "net_unknown": performance.get("net_unknown", 0),
            }
        )
    return {
        "status": _report_status(snapshot),
        "strategies": rows,
        "reconciliation": snapshot.get("reconciliation"),
        "unmatched": snapshot.get("unmatched_headline"),
        "window": snapshot.get("window"),
        "requested_window": {
            "from": requested_from.isoformat()
            if hasattr(requested_from, "isoformat")
            else requested_from,
            "to": requested_to.isoformat()
            if hasattr(requested_to, "isoformat")
            else requested_to,
        }
        if requested_from is not None or requested_to is not None
        else None,
        "computed_at": snapshot.get("computed_at"),
        "source": "data-manager-exchange-ground-truth",
    }


def _report_status(snapshot: dict[str, Any]) -> str:
    from data_manager.services.strategy_stats_snapshot_store import is_stale

    reconciliation = snapshot.get("reconciliation") or {}
    complete = (
        not is_stale(snapshot)
        and reconciliation.get("complete", True) is True
        and not reconciliation.get("partial", False)
    )
    return "complete" if complete else "incomplete"


def _net_r(
    strategy: str, rows: list[tuple[int, bool, float, float, dict[str, Any]]]
) -> dict[str, Any]:
    """The keep/kill contract (``/analysis/strategy-net-r``) for one strategy, oldest close first.

    ``net_r`` holds only rounds with a known risk; the others are counted in ``rounds_without_risk`` and never
    enter as 0, so a strategy whose rounds mostly lack a stop is "too few rounds" to CIO, never "keep".
    """
    net_r: list[str] = []
    unknown = 0
    total = 0.0
    for _, _, share, net, episode in rows:
        pnl = share * net
        total += pnl
        risk = _risk_at_entry(episode, strategy)
        if risk is None:
            unknown += 1
            continue
        net_r.append(repr(pnl / risk))
    return {
        "net_r": net_r,
        "cumulative_net_loss_usd": repr(max(0.0, -total)),
        "closed_rounds": len(rows),
        "synthetic_rounds": 0,
        "rounds_without_risk": unknown,
        "unknown_r_share": (unknown / len(rows)) if rows else None,
        "fee_unknown_fills": 0,
    }
