"""#952: wait_for(<event>.wait()) loops stay on wait_for; each site records why and keeps its exit."""

import asyncio
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from data_manager.auditor.scheduler import AuditScheduler
from data_manager.maintenance.mysql_server_status import mysql_server_status_loop

ROOT = Path(__file__).resolve().parent.parent / "data_manager"
WAIT_FOR_EVENT = re.compile(r"asyncio\.wait_for\(\s*[\w.]+\.wait\(\)")
MARKER = "# event-wait:"


def test_every_event_wait_site_carries_the_marker():
    hits = 0
    for path in ROOT.rglob("*.py"):
        lines = path.read_text().splitlines()
        text = "\n".join(lines)
        for m in WAIT_FOR_EVENT.finditer(text):
            hits += 1
            line_no = text.count("\n", 0, m.start())
            assert any(
                MARKER in lines[i] for i in range(max(0, line_no - 4), line_no)
            ), f"{path}:{line_no + 1} wait_for on an event has no '{MARKER}' comment"
    assert hits == 9


@pytest.mark.asyncio
async def test_loop_ends_when_event_set_and_cancel_land_together():
    stop = asyncio.Event()
    entered = asyncio.Event()
    calls = []

    def getter():
        calls.append(1)
        entered.set()

    task = asyncio.create_task(mysql_server_status_loop(getter, stop))
    await entered.wait()
    await asyncio.sleep(0)
    stop.set()
    task.cancel()
    await asyncio.wait({task}, timeout=5)

    # Either outcome is fine: the cancel is delivered, or swallowed and the guard exits.
    assert task.done()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_audit_stop_clears_running_before_setting_event():
    scheduler = AuditScheduler(db_manager=MagicMock(), leader_election=MagicMock())
    scheduler.running = True
    seen = []
    real_set = scheduler._stop_event.set

    def spy():
        seen.append(scheduler.running)
        real_set()

    scheduler._stop_event.set = spy
    scheduler.streaming_detector = None
    await scheduler.stop()

    assert seen == [False]
