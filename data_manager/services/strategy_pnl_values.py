"""Per-strategy funding and unrealized P&L from data the service already stores (petrosa-data-manager#994).

Pure: no I/O. The refresh job reads the stored ledger (per symbol and UTC day funding, the latest exchange
position rows) and hands them here; nothing here calls the exchange.

**Funding.** The exchange books funding per symbol and UTC day. ``scorecard_funding.allocate_funding`` splits each
symbol-day over the rounds open at that day's 00:00, 08:00 and 16:00 UTC marks, by entry notional (qty x price of the
opening fills) times the marks held. Each round's share is then split over its strategies by opening-quantity share
(rule A of ``strategy_stats_exchange``). The three parts add up exactly, in Decimal:

    sum over strategies + unattributed + unallocated == the account's funding for the same days

* ``unattributed``: the part of a round's funding whose strategy is unknown (unmapped quantity, no shares).
* ``unallocated``: a symbol-day with funding but no known round open at a mark (a position the book does not know).

**Unrealized.** The stored exchange position rows carry the exchange's own mark price and unrealized P&L per symbol
and side. Each row is split over the open episode(s) of that symbol and side by opening quantity, then over the
episode's strategies by share. The remainder, and rows with no open episode, are ``unattributed``. As with funding:

    sum over strategies + unattributed == the account's unrealized P&L at ``as_of_ms``
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from data_manager.services.scorecard_funding import Exposure, allocate_funding

ZERO = Decimal("0")
#: Funding and unrealized sums are Decimal-exact; the stored floats are checked against this.
TOLERANCE_USD = 1e-6
_NEUTRAL_SIDES = {"", "BOTH", "NET"}


def _dec(value: Any) -> Decimal:
    return Decimal(str(value)) if value is not None else ZERO


def _shares(episode: dict[str, Any]) -> dict[str, Decimal]:
    """Each participating strategy and its share of the episode's opening quantity (as in rule A)."""
    if episode.get("status") == "attributed" and episode.get("strategy_id"):
        return {str(episode["strategy_id"]): Decimal(1)}
    raw = episode.get("strategy_shares") or episode.get("shares") or {}
    return {str(s): _dec(w) for s, w in raw.items() if _dec(w) > 0}


def _day_key(day: date) -> str:
    return day.isoformat()


def allocate_strategy_funding(
    episodes: list[dict[str, Any]],
    funding: Mapping[tuple[str, date], Decimal],
) -> dict[str, Any]:
    """Split the account's funding by symbol and day over strategies; the parts add up to the account total."""
    exposures: list[Exposure] = []
    skipped = 0
    for index, ep in enumerate(episodes):
        open_ms, notional = ep.get("open_time_ms"), ep.get("entry_notional")
        if not ep.get("symbol") or open_ms is None or notional is None:
            skipped += 1
            continue
        closed_ms = ep.get("close_time_ms")
        exposures.append(
            Exposure(
                key=index,
                symbol=str(ep["symbol"]),
                opened_at=datetime.fromtimestamp(float(open_ms) / 1000.0, tz=UTC),
                closed_at=None
                if closed_ms is None
                else datetime.fromtimestamp(float(closed_ms) / 1000.0, tz=UTC),
                entry_notional=_dec(notional),
                position_side=str(ep.get("position_side") or "NET"),
            )
        )
    allocation = allocate_funding(exposures, dict(funding))

    account: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for (_symbol, day), total in funding.items():
        account[day] += total
    strategies: dict[str, dict[date, Decimal]] = defaultdict(
        lambda: defaultdict(lambda: ZERO)
    )
    unattributed: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for (index, day), amount in allocation.by_round_day.items():
        shares = _shares(episodes[index])
        given = ZERO
        for strategy, share in shares.items():
            part = amount * share
            strategies[strategy][day] += part
            given += part
        unattributed[day] += amount - given
    unallocated: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for (_symbol, day), total in allocation.unallocated.items():
        unallocated[day] += total

    def floats(values: Mapping[date, Decimal]) -> dict[str, float]:
        return {_day_key(d): float(v) for d, v in sorted(values.items())}

    return {
        "account": floats(account),
        "strategies": {s: floats(v) for s, v in sorted(strategies.items())},
        "unattributed": floats(unattributed),
        "unallocated": floats(unallocated),
        "hedged_symbol_days": len(allocation.hedged_symbol_days),
        "episodes_skipped": skipped,
    }


def _side_matches(episode_side: Any, row_side: Any) -> bool:
    a, b = str(episode_side or "").upper(), str(row_side or "").upper()
    return a == b or a in _NEUTRAL_SIDES or b in _NEUTRAL_SIDES


def allocate_strategy_unrealized(
    episodes: list[dict[str, Any]], positions: Mapping[str, Any]
) -> dict[str, Any]:
    """Split the exchange's open-position unrealized P&L over strategies; the parts add up to the account total."""
    open_episodes = [ep for ep in episodes if ep.get("close_time_ms") is None]
    strategies: dict[str, Decimal] = defaultdict(lambda: ZERO)
    unattributed: dict[str, Decimal] = defaultdict(lambda: ZERO)
    account = ZERO
    rows = positions.get("rows") or []
    for row in rows:
        value = _dec(row.get("unrealized_pnl"))
        account += value
        candidates = [
            ep
            for ep in open_episodes
            if ep.get("symbol") == row.get("symbol")
            and _side_matches(ep.get("position_side"), row.get("position_side"))
        ]
        weights = [_dec(ep.get("opening_qty")) for ep in candidates]
        total_weight = sum(weights, ZERO)
        if not candidates or total_weight <= 0:
            unattributed["no_open_episode"] += value
            continue
        given_row = ZERO
        for ep, weight in zip(candidates, weights, strict=True):
            part = value * weight / total_weight
            given_ep = ZERO
            for strategy, share in _shares(ep).items():
                piece = part * share
                strategies[strategy] += piece
                given_ep += piece
            unattributed["unmapped_share"] += part - given_ep
            given_row += part
        unattributed["unmapped_share"] += value - given_row
    return {
        "as_of_ms": positions.get("as_of_ms"),
        "positions": len(rows),
        "account": float(account),
        "strategies": {s: float(v) for s, v in sorted(strategies.items())},
        "unattributed": {k: float(v) for k, v in sorted(unattributed.items()) if v},
    }


def days_of_window(start: datetime, end: datetime) -> list[str]:
    """The UTC days of ``[start, end)`` as ISO dates (``start`` and ``end`` are timezone-aware)."""
    from datetime import timedelta

    first = start.astimezone(UTC).date()
    last = (end.astimezone(UTC) - timedelta(microseconds=1)).date()
    return [
        (first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)
    ]


def funding_for_days(allocation: Mapping[str, Any], days: list[str]) -> dict[str, Any]:
    """Per-strategy funding and the tie-out against the account total, over the given UTC days."""
    per = {
        s: sum(v.get(d, 0.0) for d in days)
        for s, v in (allocation.get("strategies") or {}).items()
    }
    account = sum((allocation.get("account") or {}).get(d, 0.0) for d in days)
    unattributed = sum((allocation.get("unattributed") or {}).get(d, 0.0) for d in days)
    unallocated = sum((allocation.get("unallocated") or {}).get(d, 0.0) for d in days)
    difference = account - (sum(per.values()) + unattributed + unallocated)
    return {
        "by_strategy": per,
        "check": {
            "status": "compared",
            "days": len(days),
            "account_funding_usd": account,
            "strategies_usd": sum(per.values()),
            "unattributed_usd": unattributed,
            "unallocated_usd": unallocated,
            "difference_usd": difference,
            "tolerance_usd": TOLERANCE_USD,
            "within_tolerance": abs(difference) <= TOLERANCE_USD,
            "hedged_symbol_days": allocation.get("hedged_symbol_days", 0),
        },
    }


def unrealized_check(allocation: Mapping[str, Any]) -> dict[str, Any]:
    """The tie-out of per-strategy unrealized P&L against the exchange's account total."""
    strategies = sum((allocation.get("strategies") or {}).values())
    unattributed = sum((allocation.get("unattributed") or {}).values())
    difference = float(allocation.get("account", 0.0)) - (strategies + unattributed)
    return {
        "status": "compared",
        "as_of_ms": allocation.get("as_of_ms"),
        "positions": allocation.get("positions", 0),
        "account_unrealized_usd": float(allocation.get("account", 0.0)),
        "strategies_usd": strategies,
        "unattributed_usd": unattributed,
        "difference_usd": difference,
        "tolerance_usd": TOLERANCE_USD,
        "within_tolerance": abs(difference) <= TOLERANCE_USD,
    }
