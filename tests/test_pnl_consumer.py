"""Tests for the pnl events consumer (P0.2d, #141 / umbrella #140).

Mirrors `test_execution_events_consumer.py` so the four audit-trail
subscribers are tested with the same matrix. The publisher side of P0.2d
lands with P4.1 P&L computation; until then this consumer no-ops on the
wire, but its parsing, model validation, persistence path, and OTel
context propagation are fully exercised here.
"""

import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from data_manager.consumer.nats_client import NATSClient
from data_manager.consumer.pnl_consumer import (
    PNL_EVENTS_COLLECTION,
    PnlConsumer,
)
from data_manager.models.pnl_event import PnlEvent

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017


@pytest.fixture
def mock_nats_client_async():
    return AsyncMock(spec=NATSClient)


@pytest.fixture
def mock_db_manager():
    db_manager = MagicMock()
    mongo = MagicMock()
    mongo.ensure_indexes = AsyncMock()
    mongo._prepare_for_bson = lambda d: d
    mongo.db = MagicMock()
    collection = MagicMock()
    collection.insert_one = AsyncMock()
    collection.find_one = AsyncMock(return_value=None)
    collection.find.return_value.to_list = AsyncMock(return_value=[])
    mongo.db.__getitem__.return_value = collection
    db_manager.mongodb_adapter = mongo
    db_manager.mysql_adapter = MagicMock()
    return db_manager


@pytest.fixture
def pnl_consumer(mock_nats_client_async, mock_db_manager):
    return PnlConsumer(
        nats_client=mock_nats_client_async,
        db_manager=mock_db_manager,
        subject="pnl.events.>",
    )


def _pnl_payload(**overrides):
    base = {
        "decision_id": "dec_20260518T120000000_xyz789",
        "strategy_id": "strat_momentum_v1",
        "timestamp": "2026-05-18T12:00:05+00:00",
        "pnl_kind": "closed",
        "realized_pnl_usd": 12.5,
        "order_id": "ord_abc123",
        "currency": "USD",
        "extra_field": "preserved",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


def test_pnl_event_parses_valid_payload():
    data = _pnl_payload()
    event = PnlEvent.from_nats_message(data, subject="pnl.events.strat_momentum_v1")
    assert event is not None
    assert event.decision_id == "dec_20260518T120000000_xyz789"
    assert event.strategy_id == "strat_momentum_v1"
    assert event.pnl_kind == "closed"
    assert event.realized_pnl_usd == 12.5
    assert event.order_id == "ord_abc123"
    assert event.currency == "USD"
    assert event.subject == "pnl.events.strat_momentum_v1"
    assert event.payload == {"extra_field": "preserved"}


def test_pnl_event_accepts_kind_alias():
    """Publisher may send `kind` rather than `pnl_kind` — both are accepted."""
    data = _pnl_payload()
    del data["pnl_kind"]
    data["kind"] = "mark_to_market"
    data["unrealized_pnl_usd"] = 3.14
    event = PnlEvent.from_nats_message(data)
    assert event is not None
    assert event.pnl_kind == "mark_to_market"
    assert event.unrealized_pnl_usd == 3.14


def test_pnl_event_rejects_missing_required_fields():
    assert PnlEvent.from_nats_message({"decision_id": "d"}) is None
    assert PnlEvent.from_nats_message({"decision_id": "d", "strategy_id": "s"}) is None
    assert (
        PnlEvent.from_nats_message(
            {"decision_id": "d", "strategy_id": "s", "pnl_kind": "closed"}
        )
        is None
    )


def test_pnl_event_rejects_invalid_timestamp():
    bad = _pnl_payload(timestamp="not-a-date")
    assert PnlEvent.from_nats_message(bad) is None


def test_pnl_event_accepts_numeric_timestamp():
    ts = datetime(2026, 5, 18, 12, 0, tzinfo=UTC)
    event = PnlEvent.from_nats_message(_pnl_payload(timestamp=ts.timestamp()))
    assert event is not None
    assert event.timestamp == ts


def test_pnl_event_strips_trace_and_decision_context():
    data = _pnl_payload(
        _trace_context={"traceparent": "00-..."},
        _otel_trace_headers={"traceparent": "00-..."},
        _decision_context={"strategy_id": "x"},
    )
    event = PnlEvent.from_nats_message(data)
    assert event is not None
    assert "_trace_context" not in event.payload
    assert "_otel_trace_headers" not in event.payload
    assert "_decision_context" not in event.payload


# ---------------------------------------------------------------------------
# Consumer
# ---------------------------------------------------------------------------


def _build_msg(payload, subject="pnl.events.strat_momentum_v1"):
    msg = MagicMock()
    msg.data.decode.return_value = json.dumps(payload)
    msg.subject = subject
    return msg


async def _drain_mysql_tasks(consumer):
    tasks = tuple(consumer._mysql_persist_tasks)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_process_message_persists_pnl(pnl_consumer, mock_db_manager):
    msg = _build_msg(_pnl_payload())
    await pnl_consumer._process_message(msg)
    await _drain_mysql_tasks(pnl_consumer)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_awaited_once()
    inserted = collection.insert_one.await_args.args[0]
    assert inserted["decision_id"] == "dec_20260518T120000000_xyz789"
    assert inserted["pnl_kind"] == "closed"
    # The synthesized _id composes decision_id + pnl_kind + timestamp microseconds.
    assert inserted["_id"].startswith("dec_20260518T120000000_xyz789:closed:")


@pytest.mark.asyncio
async def test_process_message_skips_invalid_payload(pnl_consumer, mock_db_manager):
    msg = _build_msg({"only": "garbage"})
    await pnl_consumer._process_message(msg)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_message_handles_invalid_json(pnl_consumer, mock_db_manager):
    msg = MagicMock()
    msg.data.decode.return_value = "{not-json}"
    msg.subject = "pnl.events.strat_momentum_v1"
    await pnl_consumer._process_message(msg)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_message_sets_decision_context_attrs(pnl_consumer):
    msg = _build_msg(_pnl_payload(pnl_kind="mark_to_market"))
    with patch("data_manager.consumer.pnl_consumer.set_decision_context") as mock_set:
        await pnl_consumer._process_message(msg)
    assert mock_set.called
    _, kwargs = mock_set.call_args
    assert kwargs["decision_id"] == "dec_20260518T120000000_xyz789"
    assert kwargs["strategy_id"] == "strat_momentum_v1"


@pytest.mark.asyncio
async def test_persist_tolerates_duplicate_key(pnl_consumer, mock_db_manager):
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    try:
        from pymongo.errors import DuplicateKeyError
    except ImportError:
        DuplicateKeyError = Exception  # type: ignore[assignment, misc]
    collection.insert_one.side_effect = DuplicateKeyError("dup")
    event = PnlEvent.from_nats_message(_pnl_payload())
    assert event is not None
    assert await pnl_consumer._persist(event) is True


@pytest.mark.asyncio
async def test_persist_returns_false_without_adapter(pnl_consumer):
    pnl_consumer.db_manager = None
    event = PnlEvent.from_nats_message(_pnl_payload())
    assert event is not None
    assert await pnl_consumer._persist(event) is False


@pytest.mark.asyncio
async def test_persist_returns_false_when_mongo_fails(pnl_consumer, mock_db_manager):
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = RuntimeError("mongo down")
    event = PnlEvent.from_nats_message(_pnl_payload())
    assert event is not None
    assert await pnl_consumer._persist(event) is False
    await _drain_mysql_tasks(pnl_consumer)
    mock_db_manager.mysql_adapter.write.assert_not_called()


@pytest.mark.asyncio
async def test_persist_dual_writes_to_mysql(pnl_consumer, mock_db_manager):
    event = PnlEvent.from_nats_message(_pnl_payload())
    assert event is not None
    assert await pnl_consumer._persist(event) is True
    await _drain_mysql_tasks(pnl_consumer)
    mock_db_manager.mysql_adapter.write.assert_called_once()
    (rows, table), _ = mock_db_manager.mysql_adapter.write.call_args
    assert table == PNL_EVENTS_COLLECTION
    inserted = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    doc_id = inserted.insert_one.await_args.args[0]["_id"]
    assert [r.model_dump(exclude={"event_key"}) for r in rows] == [event.model_dump()]
    assert rows[0].event_key == doc_id


@pytest.mark.asyncio
async def test_two_fills_at_one_instant_are_two_mysql_rows(
    pnl_consumer, mock_db_manager
):
    """#1034: the MySQL event_key is the Mongo _id, which carries the source fill id."""
    for source in ("BTCUSDT:o1:1:filled", "BTCUSDT:o1:2:filled"):
        event = PnlEvent.from_nats_message(_pnl_payload(execution_event_id=source))
        assert event is not None
        assert await pnl_consumer._persist(event) is True
    await _drain_mysql_tasks(pnl_consumer)
    keys = [
        c.args[0][0].event_key
        for c in mock_db_manager.mysql_adapter.write.call_args_list
    ]
    assert len(set(keys)) == 2


@pytest.mark.asyncio
async def test_mysql_kill_switch_preserves_mongo(
    pnl_consumer, mock_db_manager, monkeypatch
):
    monkeypatch.setenv("PETROSA_PNL_EVENTS_MYSQL_PERSIST_ENABLED", "false")
    event = PnlEvent.from_nats_message(_pnl_payload())
    assert event is not None
    assert await pnl_consumer._persist(event) is True
    mock_db_manager.mysql_adapter.write.assert_not_called()


@pytest.mark.asyncio
async def test_mysql_failure_does_not_fail_mongo(pnl_consumer, mock_db_manager):
    mock_db_manager.mysql_adapter.write.side_effect = RuntimeError("mysql down")
    event = PnlEvent.from_nats_message(_pnl_payload())
    assert event is not None
    assert await pnl_consumer._persist(event) is True
    await _drain_mysql_tasks(pnl_consumer)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_subscribes_to_configured_subject(
    pnl_consumer, mock_nats_client_async, mock_db_manager
):
    mock_nats_client_async.subscribe.return_value = MagicMock()
    pnl_consumer._owns_nats_client = False  # don't drive connect()
    started = await pnl_consumer.start()
    assert started is True
    assert (
        mock_nats_client_async.subscribe.await_args.kwargs["subject"] == "pnl.events.>"
    )
    mock_db_manager.mongodb_adapter.ensure_indexes.assert_awaited_once_with(
        PNL_EVENTS_COLLECTION
    )
    await pnl_consumer.stop()


@pytest.mark.asyncio
async def test_start_returns_false_when_subscribe_fails(
    pnl_consumer, mock_nats_client_async
):
    mock_nats_client_async.subscribe.return_value = None
    pnl_consumer._owns_nats_client = False
    started = await pnl_consumer.start()
    assert started is False


def _other_form_store(mock_db_manager) -> dict[str, dict]:
    import re

    from pymongo.errors import DuplicateKeyError

    stored: dict[str, dict] = {}

    async def insert_one(doc):
        if doc["_id"] in stored:
            raise DuplicateKeyError("dup")
        stored[doc["_id"]] = doc

    async def find_one(query, *_a):
        return stored.get(query["_id"])

    def find(query, *_a):
        pattern = re.compile(query["_id"]["$regex"])
        cursor = MagicMock()
        cursor.to_list = AsyncMock(
            return_value=[d for k, d in stored.items() if pattern.match(k)]
        )
        return cursor

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one = AsyncMock(side_effect=insert_one)
    collection.find_one = AsyncMock(side_effect=find_one)
    collection.find = MagicMock(side_effect=find)
    return stored


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_first", ["legacy", "source_linked"])
async def test_pnl_event_under_the_other_id_form_is_kept_and_flagged(
    pnl_consumer, mock_db_manager, stored_first, monkeypatch
):
    """#1034: a doc of the other id form without a matching source id is not proof; keep and flag it."""
    import data_manager.consumer.pnl_consumer as module

    counter = MagicMock()
    monkeypatch.setattr(module, "pnl_legacy_ambiguous", counter)
    legacy = PnlEvent.from_nats_message(_pnl_payload())
    linked = PnlEvent.from_nats_message(
        _pnl_payload(execution_event_id="BTCUSDT:o1:1:filled")
    )
    assert legacy is not None and linked is not None
    stored = _other_form_store(mock_db_manager)
    first, second = (legacy, linked) if stored_first == "legacy" else (linked, legacy)
    assert await pnl_consumer._persist(first) is True
    assert await pnl_consumer._persist(second) is True
    await _drain_mysql_tasks(pnl_consumer)
    assert len(stored) == 2
    flagged = [d for d in stored.values() if d["payload"].get("legacy_ambiguous")]
    assert len(flagged) == 1
    counter.add.assert_called_once()
    rows = [c.args[0][0] for c in mock_db_manager.mysql_adapter.write.call_args_list]
    assert [r.payload.get("legacy_ambiguous", False) for r in rows] == [False, True]


@pytest.mark.asyncio
async def test_legacy_row_then_two_distinct_source_ids_keeps_all_three(
    pnl_consumer, mock_db_manager, monkeypatch
):
    """#1034 regression: an old row plus two fills sharing its key; a redelivered source is still one row."""
    import data_manager.consumer.pnl_consumer as module

    counter = MagicMock()
    monkeypatch.setattr(module, "pnl_legacy_ambiguous", counter)
    stored = _other_form_store(mock_db_manager)
    legacy = PnlEvent.from_nats_message(_pnl_payload())
    assert legacy is not None
    assert await pnl_consumer._persist(legacy) is True
    for source in ("BTCUSDT:o1:1:filled", "BTCUSDT:o1:2:filled", "BTCUSDT:o1:1:filled"):
        event = PnlEvent.from_nats_message(_pnl_payload(execution_event_id=source))
        assert event is not None
        assert await pnl_consumer._persist(event) is True
    assert len(stored) == 3
    linked = [d for d in stored.values() if d["payload"].get("execution_event_id")]
    assert len(linked) == 2
    assert all(d["payload"]["legacy_ambiguous"] is True for d in linked)
    assert counter.add.call_count == 2  # fresh flagged inserts, not the redelivery


@pytest.mark.asyncio
async def test_other_form_verdict_needs_an_equal_source_id():
    from data_manager.consumer.pnl_consumer import other_form_verdict

    linked = {"payload": {"execution_event_id": "a"}}
    assert other_form_verdict([], linked) == "none"
    assert other_form_verdict([{"payload": {}}], linked) == "ambiguous"
    assert other_form_verdict([{"payload": {"execution_event_id": "b"}}], linked) == (
        "ambiguous"
    )
    assert other_form_verdict([{"payload": {"execution_event_id": "a"}}], linked) == (
        "duplicate"
    )
    assert other_form_verdict([linked], {"payload": {}}) == "ambiguous"


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_first", ["legacy", "source_linked"])
async def test_distinct_fills_sharing_the_legacy_key_are_both_kept(
    pnl_consumer, mock_db_manager, stored_first
):
    """#1034: the same decision, kind and instant is not identity; a different fill is never dropped."""
    legacy = PnlEvent.from_nats_message(_pnl_payload(realized_pnl_usd=1.0))
    linked = PnlEvent.from_nats_message(
        _pnl_payload(realized_pnl_usd=2.0, execution_event_id="BTCUSDT:o1:2:filled")
    )
    assert legacy is not None and linked is not None
    stored = _other_form_store(mock_db_manager)
    first, second = (legacy, linked) if stored_first == "legacy" else (linked, legacy)
    assert await pnl_consumer._persist(first) is True
    assert await pnl_consumer._persist(second) is True
    assert len(stored) == 2


@pytest.mark.asyncio
async def test_two_source_ids_sharing_one_legacy_key_are_both_kept(
    pnl_consumer, mock_db_manager
):
    stored = _other_form_store(mock_db_manager)
    for source in ("BTCUSDT:o1:1:filled", "BTCUSDT:o1:2:filled"):
        event = PnlEvent.from_nats_message(_pnl_payload(execution_event_id=source))
        assert event is not None
        assert await pnl_consumer._persist(event) is True
    # the same source again is one row
    again = PnlEvent.from_nats_message(
        _pnl_payload(execution_event_id="BTCUSDT:o1:1:filled")
    )
    assert again is not None
    assert await pnl_consumer._persist(again) is True
    assert len(stored) == 2


@pytest.mark.asyncio
async def test_pnl_legacy_lookup_error_still_stores_the_event(
    pnl_consumer, mock_db_manager, monkeypatch
):
    import data_manager.consumer.pnl_consumer as module

    monkeypatch.setattr(module, "LEGACY_LOOKUP_RETRY_DELAYS", (0.0,))
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.find_one = AsyncMock(side_effect=RuntimeError("mongo down"))
    counter = MagicMock()
    monkeypatch.setattr(module, "pnl_legacy_ambiguous", counter)
    event = PnlEvent.from_nats_message(_pnl_payload(execution_event_id="x"))
    assert event is not None
    assert await pnl_consumer._persist(event) is True
    assert collection.find_one.await_count == 2
    collection.insert_one.assert_awaited_once()
    payload = collection.insert_one.await_args.args[0]["payload"]
    assert payload["legacy_ambiguous"] is True
    assert payload["legacy_ambiguous_reason"] == "lookup_failed"
    counter.add.assert_called_once()
    assert counter.add.call_args.args[1]["reason"] == "lookup_failed"
