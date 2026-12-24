"""The exchange-history client stays below tradeengine's rate guard (dm#1116)."""

from __future__ import annotations

import asyncio
import json
import math
from collections import deque

import httpx
import pytest

from data_manager.api.routes import ground_truth
from data_manager.maintenance.strategy_stats_refresh import RUN_BUDGET_SECONDS
from data_manager.services import exchange_history_client as module
from data_manager.services.exchange_history_client import (
    MIN_REQUEST_INTERVAL_SECONDS,
    ExchangeHistoryClient,
    ExchangeHistoryError,
    RequestPacer,
)

DAY_MS = 24 * 60 * 60 * 1000
END_MS = 1_766_530_000_000
START_MS = END_MS - 30 * DAY_MS
CALLS_PER_SYMBOL = 10  # 30 days = five 7-day spans, fills and orders

pytestmark = pytest.mark.asyncio


class _Clock:
    """Simulated time: a sleep moves it forward and lets other tasks run."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        wake = self.now + seconds
        await asyncio.sleep(0)
        self.now = max(self.now, wake)


class _Guard:
    """Tradeengine's guard (#833): 48 admitted requests in any 60 s, else 429."""

    def __init__(self, clock: _Clock, latency: float = 0.0) -> None:
        self.clock = clock
        self.latency = latency
        self.admitted: deque[float] = deque()
        self.accepted = 0
        self.rejected = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        now = self.clock.now
        while self.admitted and now - self.admitted[0] >= 60.0:
            self.admitted.popleft()
        if len(self.admitted) >= ground_truth.GUARD_CALLS_PER_MINUTE:
            self.rejected += 1
            retry = max(1, math.ceil(60.0 - (now - self.admitted[0])))
            return httpx.Response(
                429,
                json={"detail": {"error": "rate_limited"}},
                headers={"Retry-After": str(retry)},
            )
        self.admitted.append(now)
        self.accepted += 1
        self.clock.now += self.latency
        return httpx.Response(200, json={"rows": [], "next_after_id": None})


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    """Simulated time behind the process-wide pacer the clients use by default."""
    simulated = _Clock()
    monkeypatch.setenv("DM_SERVICE_TOKENS", json.dumps({"tradeengine": "t"}))
    monkeypatch.setattr(
        module,
        "_PACER",
        RequestPacer(MIN_REQUEST_INTERVAL_SECONDS, simulated, simulated.sleep),
    )
    return simulated


def _client(guard: _Guard, clock: _Clock) -> ExchangeHistoryClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(guard))
    return ExchangeHistoryClient(base_url="http://te", http=http, sleep=clock.sleep)


async def _walk(client: ExchangeHistoryClient, symbols: int) -> None:
    for index in range(symbols):
        await client.fills(f"S{index}", START_MS, END_MS)
        await client.orders(f"S{index}", START_MS, END_MS)


@pytest.mark.parametrize("latency", [0.0, 0.2, 3.0])
async def test_a_30_day_refresh_of_10_symbols_is_never_rejected(clock, latency) -> None:
    guard = _Guard(clock, latency)

    await _walk(_client(guard, clock), symbols=10)

    calls = 10 * CALLS_PER_SYMBOL
    assert guard.accepted == calls
    assert guard.rejected == 0
    # Slow answers are not paced on top: the wait is the larger of the two, not the sum.
    assert clock.now <= calls * max(latency, MIN_REQUEST_INTERVAL_SECONDS) + 1e-6
    assert clock.now < RUN_BUDGET_SECONDS


async def test_clients_of_one_process_share_the_pace(clock) -> None:
    guard = _Guard(clock)

    await asyncio.gather(
        _walk(_client(guard, clock), symbols=5), _walk(_client(guard, clock), symbols=5)
    )

    assert guard.accepted == 10 * CALLS_PER_SYMBOL
    assert guard.rejected == 0


async def test_a_retry_takes_a_slot_too(clock) -> None:
    sent: list[float] = []

    def limited(request: httpx.Request) -> httpx.Response:
        sent.append(clock.now)
        return httpx.Response(
            429,
            json={"detail": {"error": "rate_limited"}},
            headers={"Retry-After": "1"},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(limited))
    client = ExchangeHistoryClient(base_url="http://te", http=http, sleep=clock.sleep)
    with pytest.raises(ExchangeHistoryError):
        await client.fills("BTCUSDT", 0, 1000)

    gaps = [b - a for a, b in zip(sent, sent[1:], strict=False)]
    assert len(sent) == module.MAX_RETRIES + 1
    assert min(gaps) >= MIN_REQUEST_INTERVAL_SECONDS - 1e-9


async def test_an_idle_pacer_does_not_delay_or_save_up_slots(clock) -> None:
    pacer = RequestPacer(1.4, clock, clock.sleep)
    await pacer.wait_turn()
    assert clock.now == 0.0
    clock.now = 100.0
    await pacer.wait_turn()
    assert clock.now == 100.0
    await pacer.wait_turn()
    assert clock.now == pytest.approx(101.4)


async def test_the_pace_fits_the_guard_and_the_route_budget() -> None:
    assert 60.0 / MIN_REQUEST_INTERVAL_SECONDS < ground_truth.GUARD_CALLS_PER_MINUTE
    paced = 10 * CALLS_PER_SYMBOL * MIN_REQUEST_INTERVAL_SECONDS
    assert paced < ground_truth.time_budget_seconds(30, 10)
