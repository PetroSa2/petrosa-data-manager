"""Tests for the execution events consumer (P0.2c)."""

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from data_manager.consumer.execution_events_consumer import (
    EXECUTION_EVENTS_COLLECTION,
    ExecutionEventsConsumer,
)
from data_manager.consumer.nats_client import NATSClient
from data_manager.models.execution_event import KNOWN_EVENT_TYPES, ExecutionEvent
from data_manager.observability.thin_data_evidence import (
    EXECUTION_EVENT_VALIDATION_ERRORS,
    THIN_DATA_CONSUMER_ERRORS,
)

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
    mongo.db.__getitem__.return_value = collection
    db_manager.mongodb_adapter = mongo
    db_manager.mysql_adapter = MagicMock()
    return db_manager


@pytest.fixture
def execution_events_consumer(mock_nats_client_async, mock_db_manager):
    return ExecutionEventsConsumer(
        nats_client=mock_nats_client_async,
        db_manager=mock_db_manager,
        subject="execution.events.>",
    )


def _exec_payload(**overrides):
    base = {
        "decision_id": "dec_20260518T120000000_xyz789",
        "strategy_id": "strat_momentum_v1",
        "order_id": "ord_abc123",
        "event_type": "filled",
        "timestamp": "2026-05-18T12:00:01+00:00",
        "reason": "fully filled at market",
        "symbol": "BTCUSDT",
        "side": "buy",
        "qty": 0.001,
        "fill_qty": 0.001,
        "fill_quantity": 0.001,
        "price": 65010.0,
        "fill_price": 65010.0,
        "fill_time": "2026-05-18T12:00:01+00:00",
        "fee": 0.0065,
        "fee_asset": "USDT",
        "pnl": None,
        "exchange_order_id": "binance-9988",
    }
    base.update(overrides)
    return base


def test_execution_event_parses_valid_payload():
    data = _exec_payload()
    event = ExecutionEvent.from_nats_message(
        data, subject="execution.events.strat_momentum_v1"
    )
    assert event is not None
    assert event.decision_id == "dec_20260518T120000000_xyz789"
    assert event.strategy_id == "strat_momentum_v1"
    assert event.order_id == "ord_abc123"
    assert event.event_type == "filled"
    assert event.symbol == "BTCUSDT"
    assert event.side == "buy"
    assert event.qty == 0.001
    assert event.fill_qty == 0.001
    assert event.fill_quantity == 0.001
    assert event.price == 65010.0
    assert event.fill_price == 65010.0
    assert event.fill_time == datetime(2026, 5, 18, 12, 0, 1, tzinfo=UTC)
    assert event.fee == 0.0065
    assert event.fee_asset == "USDT"
    assert event.pnl is None
    assert event.reason == "fully filled at market"
    assert event.subject == "execution.events.strat_momentum_v1"
    assert event.payload == {"exchange_order_id": "binance-9988"}


def test_execution_event_accepts_strategy_alias():
    data = _exec_payload()
    data.pop("strategy_id")
    data["strategy"] = "strat_momentum_v1"
    event = ExecutionEvent.from_nats_message(data)
    assert event is not None
    assert event.strategy_id == "strat_momentum_v1"


@pytest.mark.parametrize(
    "event_type",
    [
        "position_closed",
        "position_force_closed_no_stops",
        "unattributed_exchange_close",
    ],
)
def test_execution_event_accepts_close_event_types(event_type):
    event = ExecutionEvent.from_nats_message(_exec_payload(event_type=event_type))
    assert event is not None
    assert event.event_type in KNOWN_EVENT_TYPES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type",
    [
        "position_closed",
        "position_force_closed_no_stops",
        "unattributed_exchange_close",
    ],
)
async def test_process_message_persists_close_event(
    execution_events_consumer, mock_db_manager, event_type
):
    await execution_events_consumer._process_message(
        _build_msg(_exec_payload(event_type=event_type))
    )
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_awaited_once()
    assert collection.insert_one.await_args.args[0]["event_type"] == event_type


def test_execution_event_rejects_missing_required_fields():
    assert ExecutionEvent.from_nats_message({"decision_id": "x"}) is None
    base = _exec_payload()
    for field in ("decision_id", "strategy_id", "order_id", "event_type", "timestamp"):
        payload = dict(base)
        payload.pop(field)
        assert ExecutionEvent.from_nats_message(payload) is None, (
            f"Expected None when {field} missing"
        )


@pytest.mark.parametrize(
    "event_type",
    [
        "position_closed",
        "position_force_closed_no_stops",
        "unattributed_exchange_close",
    ],
)
def test_execution_event_accepts_unattributed_close_without_order_identifiers(
    event_type,
):
    payload = _exec_payload(
        event_type=event_type,
        decision_id="",
        order_id="",
        position_id="position-1",
    )
    event = ExecutionEvent.from_nats_message(payload)
    assert event is not None
    assert event.decision_id == ""
    assert event.order_id == ""


def test_execution_event_rejects_invalid_timestamp():
    bad = _exec_payload(timestamp="not-a-date")
    assert ExecutionEvent.from_nats_message(bad) is None


def test_execution_event_accepts_numeric_timestamp():
    ts = datetime(2026, 5, 18, 12, 0, tzinfo=UTC)
    epoch = ts.timestamp()
    event = ExecutionEvent.from_nats_message(_exec_payload(timestamp=epoch))
    assert event is not None
    assert event.timestamp == ts


def test_execution_event_strips_trace_and_decision_context():
    data = _exec_payload(
        _trace_context={"traceparent": "00-..."},
        _decision_context={"strategy_id": "x"},
        _otel_trace_headers={"traceparent": "00-..."},
    )
    event = ExecutionEvent.from_nats_message(data)
    assert event is not None
    assert "_trace_context" not in event.payload
    assert "_decision_context" not in event.payload
    assert "_otel_trace_headers" not in event.payload


def _build_msg(payload, subject="execution.events.strat_momentum_v1"):
    msg = MagicMock()
    msg.data.decode.return_value = json.dumps(payload)
    msg.subject = subject
    return msg


async def _drain_mysql_tasks(consumer):
    tasks = tuple(consumer._mysql_persist_tasks)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_process_message_persists_execution_event(
    execution_events_consumer, mock_db_manager
):
    msg = _build_msg(_exec_payload())
    await execution_events_consumer._process_message(msg)
    await _drain_mysql_tasks(execution_events_consumer)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_awaited_once()
    inserted = collection.insert_one.await_args.args[0]
    # Synthesized _id keeps multi-event-per-order persistence idempotent.
    assert inserted["_id"] == "BTCUSDT:ord_abc123:filled"
    assert inserted["decision_id"] == "dec_20260518T120000000_xyz789"
    assert inserted["order_id"] == "ord_abc123"
    assert inserted["event_type"] == "filled"
    assert inserted["fill_qty"] == 0.001


@pytest.mark.asyncio
async def test_process_message_skips_invalid_payload(
    execution_events_consumer, mock_db_manager
):
    msg = _build_msg({"only": "garbage"})
    before = THIN_DATA_CONSUMER_ERRORS.labels(
        consumer="execution_events",
        error_type="invalid_payload",
        symbol="",
        timeframe="",
    )._value.get()
    await execution_events_consumer._process_message(msg)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_not_awaited()
    assert (
        THIN_DATA_CONSUMER_ERRORS.labels(
            consumer="execution_events",
            error_type="invalid_payload",
            symbol="",
            timeframe="",
        )._value.get()
        == before
    )
    assert (
        EXECUTION_EVENT_VALIDATION_ERRORS.labels(
            producer="petrosa-tradeengine",
            subject="execution.events.strat_momentum_v1",
            validation_field="strategy_id",
        )._value.get()
        >= 1
    )


@pytest.mark.asyncio
async def test_process_message_groups_invalid_timestamp(
    execution_events_consumer, mock_db_manager
):
    subject = "execution.events.strat_momentum_v1"
    before = EXECUTION_EVENT_VALIDATION_ERRORS.labels(
        producer="petrosa-tradeengine",
        subject=subject,
        validation_field="timestamp",
    )._value.get()
    await execution_events_consumer._process_message(
        _build_msg(_exec_payload(timestamp="not-a-timestamp"))
    )
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_not_awaited()
    assert (
        EXECUTION_EVENT_VALIDATION_ERRORS.labels(
            producer="petrosa-tradeengine",
            subject=subject,
            validation_field="timestamp",
        )._value.get()
        == before + 1
    )


@pytest.mark.asyncio
async def test_process_message_groups_non_object_payload(
    execution_events_consumer, mock_db_manager
):
    subject = "execution.events.strat_momentum_v1"
    before = EXECUTION_EVENT_VALIDATION_ERRORS.labels(
        producer="petrosa-tradeengine",
        subject=subject,
        validation_field="payload",
    )._value.get()
    await execution_events_consumer._process_message(
        _build_msg(["not", "an", "object"])
    )
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_not_awaited()
    assert (
        EXECUTION_EVENT_VALIDATION_ERRORS.labels(
            producer="petrosa-tradeengine",
            subject=subject,
            validation_field="payload",
        )._value.get()
        == before + 1
    )


@pytest.mark.asyncio
async def test_process_message_persists_unattributed_close_without_order_id(
    execution_events_consumer, mock_db_manager
):
    msg = _build_msg(
        _exec_payload(
            event_type="position_force_closed_no_stops",
            decision_id="",
            order_id="",
            position_id="position-1",
        )
    )
    await execution_events_consumer._process_message(msg)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_awaited_once()
    assert collection.insert_one.await_args.args[0]["event_type"] == (
        "position_force_closed_no_stops"
    )


@pytest.mark.asyncio
async def test_process_message_handles_invalid_json(
    execution_events_consumer, mock_db_manager
):
    msg = MagicMock()
    msg.data.decode.return_value = "{not-json}"
    subject = "execution.events.strat_momentum_v1"
    msg.subject = subject
    thin_before = THIN_DATA_CONSUMER_ERRORS.labels(
        consumer="execution_events",
        error_type="json_decode",
        symbol="",
        timeframe="",
    )._value.get()
    validation_before = EXECUTION_EVENT_VALIDATION_ERRORS.labels(
        producer="petrosa-tradeengine", subject=subject, validation_field="json"
    )._value.get()
    await execution_events_consumer._process_message(msg)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_not_awaited()
    assert (
        THIN_DATA_CONSUMER_ERRORS.labels(
            consumer="execution_events",
            error_type="json_decode",
            symbol="",
            timeframe="",
        )._value.get()
        == thin_before
    )
    assert (
        EXECUTION_EVENT_VALIDATION_ERRORS.labels(
            producer="petrosa-tradeengine", subject=subject, validation_field="json"
        )._value.get()
        == validation_before + 1
    )


@pytest.mark.asyncio
async def test_process_message_sets_decision_context_attrs(execution_events_consumer):
    msg = _build_msg(_exec_payload())
    with patch(
        "data_manager.consumer.execution_events_consumer.set_decision_context"
    ) as mock_set:
        await execution_events_consumer._process_message(msg)
    assert mock_set.called
    _, kwargs = mock_set.call_args
    assert kwargs["decision_id"] == "dec_20260518T120000000_xyz789"
    assert kwargs["strategy_id"] == "strat_momentum_v1"
    assert kwargs["symbol"] == "BTCUSDT"


@pytest.mark.asyncio
async def test_persist_tolerates_duplicate_key(
    execution_events_consumer, mock_db_manager
):
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    try:
        from pymongo.errors import DuplicateKeyError
    except ImportError:
        DuplicateKeyError = Exception  # type: ignore[assignment, misc]
    collection.insert_one.side_effect = DuplicateKeyError("dup")
    event = ExecutionEvent.from_nats_message(_exec_payload())
    assert event is not None
    assert await execution_events_consumer._persist(event) is True


@pytest.mark.asyncio
async def test_persist_returns_false_without_adapter(execution_events_consumer):
    execution_events_consumer.db_manager = None
    event = ExecutionEvent.from_nats_message(_exec_payload())
    assert event is not None
    assert await execution_events_consumer._persist(event) is False


@pytest.mark.asyncio
async def test_persist_returns_false_when_mongo_fails(
    execution_events_consumer, mock_db_manager
):
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = RuntimeError("mongo down")
    event = ExecutionEvent.from_nats_message(_exec_payload())
    assert event is not None
    assert await execution_events_consumer._persist(event) is False
    await _drain_mysql_tasks(execution_events_consumer)
    mock_db_manager.mysql_adapter.write.assert_not_called()


@pytest.mark.asyncio
async def test_persist_dual_writes_to_mysql(execution_events_consumer, mock_db_manager):
    event = ExecutionEvent.from_nats_message(_exec_payload())
    assert event is not None
    mock_db_manager.mysql_adapter.write.return_value.failed = 0
    assert await execution_events_consumer._persist(event) is True
    await _drain_mysql_tasks(execution_events_consumer)
    args, kwargs = mock_db_manager.mysql_adapter.write.call_args
    assert [e.model_dump(exclude={"event_key"}) for e in args[0]] == [
        event.model_dump()
    ]
    assert args[0][0].event_key == f"{event.symbol}:{event.order_id}:{event.event_type}"
    assert args[1] == EXECUTION_EVENTS_COLLECTION
    assert kwargs == {"insert_only": True, "natural_key": "event_key"}


@pytest.mark.asyncio
async def test_mysql_kill_switch_preserves_mongo(
    execution_events_consumer, mock_db_manager, monkeypatch
):
    monkeypatch.setenv("PETROSA_EXECUTION_EVENTS_MYSQL_PERSIST_ENABLED", "false")
    event = ExecutionEvent.from_nats_message(_exec_payload())
    assert event is not None
    assert await execution_events_consumer._persist(event) is True
    mock_db_manager.mysql_adapter.write.assert_not_called()


@pytest.mark.asyncio
async def test_mysql_failure_does_not_fail_mongo(
    execution_events_consumer, mock_db_manager
):
    mock_db_manager.mysql_adapter.write.side_effect = RuntimeError("mysql down")
    event = ExecutionEvent.from_nats_message(_exec_payload())
    assert event is not None
    assert await execution_events_consumer._persist(event) is True
    await _drain_mysql_tasks(execution_events_consumer)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_subscribes_to_configured_subject(
    execution_events_consumer, mock_nats_client_async, mock_db_manager
):
    mock_nats_client_async.subscribe.return_value = MagicMock()
    execution_events_consumer._owns_nats_client = False
    started = await execution_events_consumer.start()
    assert started is True
    assert (
        mock_nats_client_async.subscribe.await_args.kwargs["subject"]
        == "execution.events.>"
    )
    mock_db_manager.mongodb_adapter.ensure_indexes.assert_awaited_once_with(
        EXECUTION_EVENTS_COLLECTION
    )
    await execution_events_consumer.stop()


@pytest.mark.asyncio
async def test_start_preinitializes_fill_counters(
    execution_events_consumer, mock_nats_client_async, monkeypatch
):
    import data_manager.consumer.execution_events_consumer as execution_events_consumer_module

    mock_nats_client_async.subscribe.return_value = MagicMock()
    execution_events_consumer._owns_nats_client = False
    calls = []
    monkeypatch.setattr(
        execution_events_consumer_module,
        "preinitialize_fill_counters",
        lambda: calls.append(True),
    )
    started = await execution_events_consumer.start()
    assert started is True
    assert calls == [True]
    await execution_events_consumer.stop()


@pytest.mark.asyncio
async def test_start_returns_false_when_subscribe_fails(
    execution_events_consumer, mock_nats_client_async
):
    mock_nats_client_async.subscribe.return_value = None
    execution_events_consumer._owns_nats_client = False
    started = await execution_events_consumer.start()
    assert started is False


def test_default_subject_uses_constants_topic_env(monkeypatch):
    """Subscriber MUST read the prefix from NATS_TOPIC_EXECUTION_EVENTS."""
    # The constant is resolved at import time, so assert the default form.
    import constants

    assert constants.NATS_TOPIC_EXECUTION_EVENTS == "execution.events"
    assert constants.NATS_EXECUTION_EVENTS_SUBJECT.endswith(".>")
    assert constants.NATS_EXECUTION_EVENTS_SUBJECT.startswith(
        constants.NATS_TOPIC_EXECUTION_EVENTS
    )


@pytest.mark.asyncio
async def test_process_message_sets_otel_span_attributes(execution_events_consumer):
    """Span MUST carry decision.decision_id + execution.event_type per AC."""
    msg = _build_msg(_exec_payload())
    captured = {}

    class _FakeSpan:
        def set_attribute(self, k, v):
            captured[k] = v

        def set_status(self, *_a, **_kw):
            pass

    class _FakeCtxMgr:
        def __enter__(self_inner):
            return _FakeSpan()

        def __exit__(self_inner, *a):
            return False

    with patch(
        "data_manager.consumer.execution_events_consumer.NATSTracePropagator.create_span_from_message",
        return_value=_FakeCtxMgr(),
    ):
        await execution_events_consumer._process_message(msg)

    assert captured.get("decision.decision_id") == "dec_20260518T120000000_xyz789"
    assert captured.get("execution.event_type") == "filled"
    assert captured.get("execution.order_id") == "ord_abc123"


def test_execution_event_parses_fill_audit_aliases():
    """#529: fill_price/fill_quantity/fee aliases map onto first-class fields."""
    data = _exec_payload()
    data.pop("price")
    data.pop("fill_qty")
    data["fill_price"] = 64000.0
    data["fill_quantity"] = 0.002
    data["fees"] = 0.01  # publisher may send fees instead of fee
    data.pop("fee", None)
    event = ExecutionEvent.from_nats_message(data)
    assert event is not None
    assert event.fill_price == 64000.0
    assert event.price == 64000.0
    assert event.fill_qty == 0.002
    assert event.fill_quantity == 0.002
    assert event.fee == 0.01


# --- #256: trade-audit business metrics ---------------------------------


def _patch_business_metrics(monkeypatch):
    """Replace the module-level metric instruments with MagicMocks."""
    import data_manager.consumer.execution_events_consumer as mod

    names = (
        "execution_fills_total",
        "execution_fill_pnl_total",
        "execution_fill_pnl_loss_total",
        "execution_fill_fee_total",
        "execution_fill_wins_total",
        "execution_fill_losses_total",
    )
    mocks = {}
    for name in names:
        m = MagicMock()
        monkeypatch.setattr(mod, name, m)
        mocks[name] = m
    return mocks


@pytest.mark.asyncio
async def test_fill_emits_business_metrics_on_insert(
    execution_events_consumer, mock_db_manager, monkeypatch
):
    mocks = _patch_business_metrics(monkeypatch)
    msg = _build_msg(_exec_payload(event_type="filled", pnl=12.5, fee=0.0065))
    await execution_events_consumer._process_message(msg)

    mocks["execution_fills_total"].add.assert_called_once()
    fills_args = mocks["execution_fills_total"].add.call_args
    assert fills_args.args[0] == 1
    attrs = fills_args.args[1]
    assert attrs["symbol"] == "BTCUSDT"
    assert attrs["side"] == "buy"

    mocks["execution_fill_pnl_total"].add.assert_called_once_with(12.5, attrs)
    mocks["execution_fill_pnl_loss_total"].add.assert_not_called()
    mocks["execution_fill_fee_total"].add.assert_called_once_with(0.0065, attrs)
    mocks["execution_fill_wins_total"].add.assert_called_once_with(1, attrs)
    mocks["execution_fill_losses_total"].add.assert_not_called()


@pytest.mark.asyncio
async def test_loss_fill_increments_losses_counter(
    execution_events_consumer, monkeypatch
):
    mocks = _patch_business_metrics(monkeypatch)
    msg = _build_msg(_exec_payload(event_type="filled", pnl=-4.0))
    await execution_events_consumer._process_message(msg)

    mocks["execution_fill_losses_total"].add.assert_called_once()
    mocks["execution_fill_wins_total"].add.assert_not_called()
    # #1134: the loss amount is recorded as a positive number.
    mocks["execution_fill_pnl_loss_total"].add.assert_called_once()
    assert mocks["execution_fill_pnl_loss_total"].add.call_args.args[0] == 4.0
    mocks["execution_fill_pnl_total"].add.assert_not_called()


@pytest.mark.asyncio
async def test_non_fill_event_emits_no_business_metrics(
    execution_events_consumer, monkeypatch
):
    mocks = _patch_business_metrics(monkeypatch)
    msg = _build_msg(_exec_payload(event_type="placed", pnl=None, fee=None))
    await execution_events_consumer._process_message(msg)

    mocks["execution_fills_total"].add.assert_not_called()
    mocks["execution_fill_pnl_total"].add.assert_not_called()


@pytest.mark.asyncio
async def test_duplicate_replay_does_not_double_count_metrics(
    execution_events_consumer, mock_db_manager, monkeypatch
):
    mocks = _patch_business_metrics(monkeypatch)
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    try:
        from pymongo.errors import DuplicateKeyError
    except ImportError:
        DuplicateKeyError = Exception  # type: ignore[assignment, misc]
    collection.insert_one.side_effect = DuplicateKeyError("dup")

    msg = _build_msg(_exec_payload(event_type="filled", pnl=9.0))
    await execution_events_consumer._process_message(msg)

    # Persist returned True (idempotent) but it was not a fresh insert.
    mocks["execution_fills_total"].add.assert_not_called()


@pytest.mark.asyncio
async def test_fill_without_pnl_emits_count_but_no_win_loss(
    execution_events_consumer, monkeypatch
):
    mocks = _patch_business_metrics(monkeypatch)
    msg = _build_msg(_exec_payload(event_type="filled", pnl=None, fee=0.02))
    await execution_events_consumer._process_message(msg)

    mocks["execution_fills_total"].add.assert_called_once()
    mocks["execution_fill_fee_total"].add.assert_called_once()
    mocks["execution_fill_pnl_total"].add.assert_not_called()
    mocks["execution_fill_wins_total"].add.assert_not_called()
    mocks["execution_fill_losses_total"].add.assert_not_called()


# --- #889: fill counters pre-initialized on a fresh registry -----------------


def test_fill_counters_preinitialized_on_fresh_registry(monkeypatch):
    """Every bounded fill counter exists at 0 before the first fill (#889)."""
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    # conftest disables the OTel SDK for the suite; this test needs a real one.
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)

    import data_manager.consumer.execution_events_consumer as mod

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    try:
        points_by_name = _assert_preinitialized(provider, reader, mod)
    finally:
        provider.shutdown()

    assert points_by_name


def _assert_preinitialized(provider, reader, mod):
    import constants

    meter = provider.get_meter("test.fresh-registry")
    counters = mod._create_fill_counters(meter)

    applied = mod.preinitialize_fill_counters(counters)

    symbols = list(
        dict.fromkeys(
            pair.strip() for pair in constants.SUPPORTED_PAIRS if pair.strip()
        )
    )
    assert applied == 1 + 3 * (len(symbols) + 1)

    data: Any = reader.get_metrics_data()
    points_by_name: dict[str, Any] = {}
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                points_by_name[metric.name] = metric.data.data_points

    assert set(points_by_name) == {
        name for name, _description in mod._FILL_COUNTER_SPECS
    }
    expected = {(None, None)}
    expected.update(
        (symbol, side)
        for symbol in [*symbols, "other"]
        for side in ("buy", "sell", "other")
    )

    for name, points in points_by_name.items():
        seen = {
            (point.attributes.get("symbol"), point.attributes.get("side"))
            for point in points
        }
        assert seen == expected, name
        assert all(point.value == 0 for point in points), name
        for point in points:
            if point.attributes.get("symbol") is not None:
                assert point.attributes.get("consumer") == "execution", name
            else:
                assert point.attributes == {}, name

    return points_by_name


def test_preinitialized_fill_label_set_is_bounded():
    """Only configured symbols and buy/sell sides are pre-created (#889)."""
    import data_manager.consumer.execution_events_consumer as mod

    label_sets = mod._fill_label_sets()

    sides = {attrs.get("side") for attrs in label_sets}
    assert sides == {None, "buy", "sell", "other"}
    symbols = {attrs.get("symbol") for attrs in label_sets}
    assert None in symbols
    assert symbols - {None, "other"} == set(mod.constants.SUPPORTED_PAIRS)


@pytest.mark.asyncio
async def test_fill_metrics_clamp_unknown_symbol_and_side(
    execution_events_consumer, monkeypatch
):
    """A payload symbol/side outside the bounded set lands in `other` (#889)."""
    mocks = _patch_business_metrics(monkeypatch)
    msg = _build_msg(_exec_payload(symbol="DOGEUSDT", side="long", pnl=1.0))
    await execution_events_consumer._process_message(msg)

    attrs = mocks["execution_fills_total"].add.call_args.args[1]
    assert attrs["symbol"] == "other"
    assert attrs["side"] == "other"


@pytest.mark.asyncio
async def test_fill_metrics_normalize_side_case(execution_events_consumer, monkeypatch):
    """An exchange-style uppercase side maps onto the bounded label (#889)."""
    mocks = _patch_business_metrics(monkeypatch)
    msg = _build_msg(_exec_payload(side="SELL", pnl=-1.0))
    await execution_events_consumer._process_message(msg)

    attrs = mocks["execution_fills_total"].add.call_args.args[1]
    assert attrs["symbol"] == "BTCUSDT"
    assert attrs["side"] == "sell"


@pytest.mark.asyncio
async def test_two_fills_of_one_order_are_both_stored_and_replay_is_ignored(
    execution_events_consumer, mock_db_manager
):
    """#1034: each trade id keys its own fill doc; a replayed fill is still a duplicate."""
    from pymongo.errors import DuplicateKeyError

    stored: dict[str, dict] = {}

    async def insert_one(doc):
        if doc["_id"] in stored:
            raise DuplicateKeyError("dup")
        stored[doc["_id"]] = doc

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one

    def fill(trade_id):
        body = _exec_payload(event_type="partial_fill", reason="user_data_stream_fill")
        if trade_id is not None:
            body["trade_id"] = trade_id
        event = ExecutionEvent.from_nats_message(body)
        assert event is not None
        return event

    consumer = execution_events_consumer
    order_id = fill(1).order_id
    assert await consumer._persist(fill(1)) is True
    assert consumer._last_persist_was_insert is True
    assert await consumer._persist(fill(2)) is True
    assert consumer._last_persist_was_insert is True
    assert await consumer._persist(fill(2)) is True
    assert consumer._last_persist_was_insert is False
    assert await consumer._persist(fill(None)) is True
    assert set(stored) == {
        f"BTCUSDT:{order_id}:1:partial_fill",
        f"BTCUSDT:{order_id}:2:partial_fill",
        f"BTCUSDT:{order_id}:partial_fill",
    }


@pytest.mark.asyncio
async def test_exit_leg_from_oco_and_stream_paths_is_stored_once(
    execution_events_consumer, mock_db_manager
):
    """#1034: the OCO and stream publishers both emit `filled` for one SL/TP leg with different trade ids."""
    from pymongo.errors import DuplicateKeyError

    stored: dict[str, dict] = {}

    async def insert_one(doc):
        if doc["_id"] in stored:
            raise DuplicateKeyError("dup")
        stored[doc["_id"]] = doc

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one
    for reason, trade_id in (
        ("oco_exit_stop_loss", "7"),
        ("protective_leg_triggered_fill", "9"),
    ):
        event = ExecutionEvent.from_nats_message(
            _exec_payload(reason=reason, trade_id=trade_id, reduce_only=True)
        )
        assert event is not None
        assert await execution_events_consumer._persist(event) is True
    assert list(stored) == ["BTCUSDT:ord_abc123:filled"]


@pytest.mark.asyncio
@pytest.mark.parametrize("order_level_first", [True, False])
async def test_order_level_and_per_trade_fills_book_each_fill_once(
    execution_events_consumer, mock_db_manager, order_level_first
):
    """#1034: every row is stored and copied (no check-then-write race); readers book the order once."""
    from pymongo.errors import DuplicateKeyError

    from data_manager.services.fill_dedupe import drop_order_level_fills
    from data_manager.services.pnl_calculator import PnlCalculator

    stored: dict[str, dict] = {}

    async def insert_one(doc):
        if doc["_id"] in stored:
            raise DuplicateKeyError("dup")
        stored[doc["_id"]] = doc

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one

    def event(**kw):
        e = ExecutionEvent.from_nats_message(_exec_payload(**kw))
        assert e is not None
        return e

    order_level = event(reason="binance_filled", fill_qty=3.0)
    trades = [
        event(reason="user_data_stream_fill", trade_id=str(i), fill_qty=1.0)
        for i in (1, 2, 3)
    ]
    sequence = [order_level, *trades] if order_level_first else [*trades, order_level]
    copied: list[str] = []

    async def copy(_db, keyed, **_kw):
        copied.extend(key for key, _ in keyed)
        return len(keyed)

    with patch(
        "data_manager.consumer.execution_events_consumer.copy_events_to_mysql", copy
    ):
        for e in [*sequence, trades[0]]:  # the replayed trade is stored once
            assert await execution_events_consumer._persist(e) is True
        await _drain_mysql_tasks(execution_events_consumer)
    expected = [
        "BTCUSDT:ord_abc123:1:filled",
        "BTCUSDT:ord_abc123:2:filled",
        "BTCUSDT:ord_abc123:3:filled",
    ]
    assert sorted(stored) == sorted([*expected, "BTCUSDT:ord_abc123:filled"])
    assert sorted(set(copied)) == sorted(stored)
    calc = PnlCalculator()
    booked = 0.0
    for doc in drop_order_level_fills(list(stored.values())):
        impact = calc.apply_fill(doc)
        assert impact is not None
        booked += impact.opened_qty
    assert booked == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_two_pods_sharing_one_store_each_book_every_fill_once(mock_db_manager):
    """#1034: every pod sees every event; the pod that loses the insert race still books it, once."""
    from pymongo.errors import DuplicateKeyError

    from data_manager.services.pnl_publisher import PnlEventPublisher

    stored: set[str] = set()

    async def insert_one(doc):
        if doc["_id"] in stored:
            raise DuplicateKeyError("dup")
        stored.add(doc["_id"])

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one
    pods = []
    for _ in range(2):
        publisher = PnlEventPublisher(nats_client=MagicMock(publish=AsyncMock()))
        consumer = ExecutionEventsConsumer(
            db_manager=mock_db_manager, on_persisted=publisher.on_persisted
        )
        pods.append((consumer, publisher))
    fills = [
        _exec_payload(
            reason="user_data_stream_fill", trade_id=str(i), fill_qty=1.0, pnl=None
        )
        for i in (1, 2)
    ]
    for body in fills:
        for consumer, _ in pods:
            await consumer._process_message(_build_msg(body))
    await pods[1][0]._process_message(_build_msg(fills[0]))  # a redelivery
    assert len(stored) == 2
    for _, publisher in pods:
        summary = publisher.calculator.position_summary()
        assert [p["long_qty"] for p in summary] == [pytest.approx(2.0)]


@pytest.mark.asyncio
async def test_redelivered_fill_reaches_the_live_pnl_hook_once(mock_db_manager):
    """#1034: a duplicate-key redelivery is persisted=True but must not be booked again live."""
    from pymongo.errors import DuplicateKeyError

    from data_manager.services.pnl_publisher import PnlEventPublisher

    stored: set[str] = set()

    async def insert_one(doc):
        if doc["_id"] in stored:
            raise DuplicateKeyError("dup")
        stored.add(doc["_id"])

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one
    nats = MagicMock(publish=AsyncMock())
    publisher = PnlEventPublisher(nats_client=nats)
    consumer = ExecutionEventsConsumer(
        db_manager=mock_db_manager, on_persisted=publisher.on_persisted
    )
    body = _exec_payload(
        reason="user_data_stream_fill", trade_id="1", fill_qty=1.0, pnl=None
    )
    for _ in range(2):
        await consumer._process_message(_build_msg(body))
    summary = publisher.calculator.position_summary()
    assert [p["long_qty"] for p in summary] == [pytest.approx(1.0)]


@pytest.mark.asyncio
async def test_pre_rollout_fill_redelivered_after_rollout_is_a_duplicate(
    mock_db_manager,
):
    """#1034: a stream fill stored as order_id:event_type before the rollout is not stored or booked again."""
    from pymongo.errors import DuplicateKeyError

    from data_manager.services.pnl_publisher import PnlEventPublisher

    legacy_body = _exec_payload(
        reason="user_data_stream_fill", trade_id="1", fill_qty=1.0, pnl=None
    )
    legacy_event = ExecutionEvent.from_nats_message(legacy_body)
    assert legacy_event is not None
    legacy = legacy_event.model_dump()
    legacy["_id"] = "ord_abc123:filled"
    stored: dict[str, dict] = {legacy["_id"]: legacy}

    async def insert_one(doc):
        if doc["_id"] in stored:
            raise DuplicateKeyError("dup")
        stored[doc["_id"]] = doc

    async def find_one(query, *_a):
        return stored.get(query["_id"])

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one
    collection.find_one = AsyncMock(side_effect=find_one)
    publisher = PnlEventPublisher(nats_client=MagicMock(publish=AsyncMock()))
    publisher.replay_history(list(stored.values()))
    consumer = ExecutionEventsConsumer(
        db_manager=mock_db_manager, on_persisted=publisher.on_persisted
    )
    await consumer._process_message(_build_msg(legacy_body))  # the redelivery
    assert list(stored) == ["ord_abc123:filled"]
    # The trade the old key dropped is stored now.
    await consumer._process_message(_build_msg({**legacy_body, "trade_id": "2"}))
    assert sorted(stored) == ["BTCUSDT:ord_abc123:2:filled", "ord_abc123:filled"]
    summary = publisher.calculator.position_summary()
    assert [p["long_qty"] for p in summary] == [pytest.approx(2.0)]


@pytest.mark.asyncio
async def test_legacy_lookup_error_retries_then_stores_flagged_fill(
    mock_db_manager, monkeypatch, caplog
):
    """#1034: a lookup that keeps failing never loses the fill; it is stored flagged and booked once on read."""
    import data_manager.consumer.execution_events_consumer as module
    from data_manager.services.fill_dedupe import drop_order_level_fills

    monkeypatch.setattr(module, "LEGACY_LOOKUP_RETRY_DELAYS", (0.0, 0.0))
    failed = MagicMock()
    monkeypatch.setattr(module, "execution_messages_failed", failed)
    stored: dict[str, dict] = {}

    async def insert_one(doc):
        stored[doc["_id"]] = doc

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one
    collection.find_one = AsyncMock(side_effect=RuntimeError("mongo down"))
    hook = AsyncMock()
    consumer = ExecutionEventsConsumer(db_manager=mock_db_manager, on_persisted=hook)
    body = _exec_payload(reason="user_data_stream_fill", trade_id="1", pnl=None)
    with caplog.at_level("WARNING"):
        await consumer._process_message(_build_msg(body))
    assert collection.find_one.await_count == 3  # first try plus two retries
    assert list(stored) == ["BTCUSDT:ord_abc123:1:filled"]
    assert (
        stored["BTCUSDT:ord_abc123:1:filled"]["payload"]["legacy_check_failed"] is True
    )
    hook.assert_awaited_once()
    assert failed.add.call_args.args[1]["error_type"] == "legacy_lookup"
    assert "execution_event_legacy_lookup_failed" in caplog.text
    # Had the same trade been stored under its legacy id, the read path keeps one row.
    legacy = {**stored["BTCUSDT:ord_abc123:1:filled"], "_id": "ord_abc123:filled"}
    assert (
        len(drop_order_level_fills([legacy, stored["BTCUSDT:ord_abc123:1:filled"]]))
        == 1
    )


@pytest.mark.asyncio
async def test_legacy_lookup_retry_finds_the_legacy_row(mock_db_manager, monkeypatch):
    import data_manager.consumer.execution_events_consumer as module

    monkeypatch.setattr(module, "LEGACY_LOOKUP_RETRY_DELAYS", (0.0, 0.0))
    body = _exec_payload(reason="user_data_stream_fill", trade_id="1", pnl=None)
    legacy_event = ExecutionEvent.from_nats_message(body)
    assert legacy_event is not None
    legacy = {**legacy_event.model_dump(), "_id": "ord_abc123:filled"}
    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.find_one = AsyncMock(side_effect=[RuntimeError("blip"), legacy])
    consumer = ExecutionEventsConsumer(db_manager=mock_db_manager)
    await consumer._process_message(_build_msg(body))
    collection.insert_one.assert_not_called()


@pytest.mark.asyncio
async def test_same_order_and_trade_ids_on_two_symbols_are_two_fills(mock_db_manager):
    """#1034: Binance Futures order ids are unique per symbol only, so the symbol is part of the fill key."""
    from data_manager.services.fill_dedupe import drop_order_level_fills
    from data_manager.services.pnl_publisher import PnlEventPublisher

    stored: dict[str, dict] = {}

    async def insert_one(doc):
        stored[doc["_id"]] = doc

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one
    publisher = PnlEventPublisher(nats_client=MagicMock(publish=AsyncMock()))
    consumer = ExecutionEventsConsumer(
        db_manager=mock_db_manager, on_persisted=publisher.on_persisted
    )
    for symbol in ("BTCUSDT", "ETHUSDT"):
        body = _exec_payload(
            symbol=symbol,
            reason="user_data_stream_fill",
            trade_id="1",
            fill_qty=1.0,
            pnl=None,
        )
        await consumer._process_message(_build_msg(body))
    assert sorted(stored) == [
        "BTCUSDT:ord_abc123:1:filled",
        "ETHUSDT:ord_abc123:1:filled",
    ]
    assert len(drop_order_level_fills(list(stored.values()))) == 2
    summary = publisher.calculator.position_summary()
    assert sorted((p["symbol"], p["long_qty"]) for p in summary) == [
        ("BTCUSDT", pytest.approx(1.0)),
        ("ETHUSDT", pytest.approx(1.0)),
    ]


@pytest.mark.asyncio
async def test_order_level_fills_with_one_order_id_on_two_symbols_are_two_docs(
    mock_db_manager,
):
    """#1034: an order-level fill id is scoped by symbol too, so neither Mongo nor the MySQL key drops one."""
    from pymongo.errors import DuplicateKeyError

    stored: dict[str, dict] = {}

    async def insert_one(doc):
        if doc["_id"] in stored:
            raise DuplicateKeyError("dup")
        stored[doc["_id"]] = doc

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one
    copied: list[str] = []

    async def copy(_db, keyed, **_kw):
        copied.extend(key for key, _ in keyed)
        return len(keyed)

    consumer = ExecutionEventsConsumer(db_manager=mock_db_manager)
    with patch(
        "data_manager.consumer.execution_events_consumer.copy_events_to_mysql", copy
    ):
        for symbol in ("BTCUSDT", "ETHUSDT"):
            body = _exec_payload(symbol=symbol, reason="binance_filled")
            await consumer._process_message(_build_msg(body))
        await _drain_mysql_tasks(consumer)
    expected = ["BTCUSDT:ord_abc123:filled", "ETHUSDT:ord_abc123:filled"]
    assert sorted(stored) == expected
    assert sorted(copied) == expected


@pytest.mark.asyncio
async def test_pre_rollout_order_level_fill_redelivered_is_a_duplicate(
    mock_db_manager,
):
    """#1034: an order-level fill stored as order_id:event_type is matched by symbol and kind, not stored again."""
    from data_manager.services.pnl_publisher import PnlEventPublisher

    body = _exec_payload(reason="binance_filled", fill_qty=1.0, pnl=None)
    legacy_event = ExecutionEvent.from_nats_message(body)
    assert legacy_event is not None
    legacy = {**legacy_event.model_dump(), "_id": "ord_abc123:filled"}
    stored: dict[str, dict] = {legacy["_id"]: legacy}

    async def insert_one(doc):
        stored[doc["_id"]] = doc

    async def find_one(query, *_a):
        return stored.get(query["_id"])

    collection = mock_db_manager.mongodb_adapter.db.__getitem__.return_value
    collection.insert_one.side_effect = insert_one
    collection.find_one = AsyncMock(side_effect=find_one)
    publisher = PnlEventPublisher(nats_client=MagicMock(publish=AsyncMock()))
    publisher.replay_history(list(stored.values()))
    consumer = ExecutionEventsConsumer(
        db_manager=mock_db_manager, on_persisted=publisher.on_persisted
    )
    await consumer._process_message(_build_msg(body))  # the redelivery
    # The same order id on another symbol is a different order.
    await consumer._process_message(_build_msg({**body, "symbol": "ETHUSDT"}))
    assert sorted(stored) == ["ETHUSDT:ord_abc123:filled", "ord_abc123:filled"]
    summary = publisher.calculator.position_summary()
    assert sorted((p["symbol"], p["long_qty"]) for p in summary) == [
        ("BTCUSDT", pytest.approx(1.0)),
        ("ETHUSDT", pytest.approx(1.0)),
    ]


@pytest.mark.asyncio
async def test_gain_and_loss_fills_both_recorded_non_negative(
    execution_events_consumer, monkeypatch
):
    """#1134: one gain and one loss; every value added is >= 0 and net is right."""
    mocks = _patch_business_metrics(monkeypatch)
    for pnl in (12.5, -4.25):
        msg = _build_msg(_exec_payload(event_type="filled", pnl=pnl))
        await execution_events_consumer._process_message(msg)

    gains = [c.args[0] for c in mocks["execution_fill_pnl_total"].add.call_args_list]
    losses = [
        c.args[0] for c in mocks["execution_fill_pnl_loss_total"].add.call_args_list
    ]
    assert gains == [12.5]
    assert losses == [4.25]
    assert sum(gains) - sum(losses) == 8.25


def test_real_otel_counters_keep_loss_that_a_signed_add_would_drop(monkeypatch):
    """#1134: a real OTel Counter drops negative adds; the loss counter keeps them."""
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    import data_manager.consumer.execution_events_consumer as mod

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])  # keep a reference
    meter = provider.get_meter("t")
    counters = dict(
        zip(
            [n for n, _ in mod._FILL_COUNTER_SPECS],
            mod._create_fill_counters(meter),
            strict=True,
        )
    )
    counters["data_manager_execution_fill_pnl_total"].add(-4.0)  # dropped by OTel
    counters["data_manager_execution_fill_pnl_loss_total"].add(4.0)
    data: Any = reader.get_metrics_data()
    values = {
        m.name: cast(Any, m.data).data_points[0].value
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
    }
    assert "data_manager_execution_fill_pnl_total" not in values or (
        values["data_manager_execution_fill_pnl_total"] == 0
    )
    assert values["data_manager_execution_fill_pnl_loss_total"] == 4.0
