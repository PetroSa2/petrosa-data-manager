import asyncio
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from data_manager.consumer import nats_metrics


def test_subject_attributes_are_bounded():
    attrs = nats_metrics.attributes("signals.trading.secret-strategy")
    assert set(attrs) == {"environment", "service", "nats_subject_family"}
    assert attrs["nats_subject_family"] == "production"
    assert nats_metrics.attributes("qa.cio.intent.>")["nats_subject_family"] == "qa"


def test_record_received_uses_payload_bytes_without_exposing_payload():
    start = nats_metrics.record_received(
        SimpleNamespace(data=b"payload"), "cio.intent.>"
    )
    assert isinstance(start, float)
    assert nats_metrics.MESSAGE_SIZE_BUCKETS == (
        256,
        1024,
        4096,
        16384,
        65536,
        262144,
        1048576,
    )
    assert nats_metrics.LATENCY_BUCKETS == (
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1,
        2.5,
        5,
    )


def test_histograms_export_contract_through_in_memory_reader(monkeypatch):
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    size, latency = nats_metrics.create_nats_histograms(provider.get_meter("test.nats"))
    labels = {
        "environment": "production",
        "service": "petrosa-data-manager",
        "nats_subject_family": "production",
    }
    size.record(256, labels)
    latency.record(0.005, labels)
    provider.force_flush()
    metrics_data = reader.get_metrics_data()
    assert metrics_data is not None
    metrics = metrics_data.resource_metrics[0].scope_metrics[0].metrics
    exported = {metric.name: metric for metric in metrics}
    assert set(exported) == {
        "petrosa_nats_message_size_bytes",
        "petrosa_nats_consumer_latency_seconds",
    }
    assert (
        exported["petrosa_nats_message_size_bytes"].data.data_points[0].explicit_bounds
        == nats_metrics.MESSAGE_SIZE_BUCKETS
    )
    assert (
        exported["petrosa_nats_consumer_latency_seconds"]
        .data.data_points[0]
        .explicit_bounds
        == nats_metrics.LATENCY_BUCKETS
    )
    assert (
        exported["petrosa_nats_message_size_bytes"].data.data_points[0].attributes
        == labels
    )


def _build(name):
    from data_manager.auditor.streaming_gap_detector import StreamingGapDetector
    from data_manager.consumer.decision_consumer import DecisionConsumer
    from data_manager.consumer.execution_events_consumer import (
        ExecutionEventsConsumer,
    )
    from data_manager.consumer.intent_consumer import IntentConsumer
    from data_manager.consumer.market_data_consumer import MarketDataConsumer
    from data_manager.consumer.pnl_consumer import PnlConsumer
    from data_manager.services.alert_dispatcher import AlertDispatcher
    from data_manager.services.drawdown_breach_subscriber import (
        DrawdownBreachSubscriber,
    )

    nc = SimpleNamespace()
    return {
        "decision": lambda: DecisionConsumer(nats_client=nc),
        "intent": lambda: IntentConsumer(nats_client=nc),
        "market": lambda: MarketDataConsumer(nats_client=nc),
        "execution": lambda: ExecutionEventsConsumer(nats_client=nc),
        "pnl": lambda: PnlConsumer(nats_client=nc),
        "gap": lambda: StreamingGapDetector(candle_repo=SimpleNamespace()),
        "drawdown": lambda: DrawdownBreachSubscriber(repository=None, nats_client=nc),
        "alert": lambda: AlertDispatcher(nats_client=nc),
    }[name]()


def _counts(reader):
    data = reader.get_metrics_data()
    return {
        metric.name: sum(p.count for p in metric.data.data_points)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    ["decision", "intent", "market", "execution", "pnl", "gap", "drawdown", "alert"],
)
async def test_each_consumer_records_size_and_latency(monkeypatch, name):
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    monkeypatch.setattr(
        nats_metrics, "_default_metrics", nats_metrics.NatsMetrics(provider)
    )
    consumer = _build(name)
    msg = SimpleNamespace(subject="events.test", data=b"{}")
    if name in {"decision", "intent", "market", "execution", "pnl"}:
        await consumer._on_message(msg)
        queued, receipt = await consumer._message_queue.get()
        if hasattr(consumer, "_persist"):
            consumer._persist = lambda event: asyncio.sleep(0)  # type: ignore[method-assign]
        await consumer._process_message(queued, receipt)
    else:
        callback = getattr(consumer, "_on_kline_event", None) or consumer._on_message
        await callback(msg)
        await asyncio.sleep(0)
    provider.force_flush()
    assert _counts(reader) == {
        "petrosa_nats_message_size_bytes": 1,
        "petrosa_nats_consumer_latency_seconds": 1,
    }


@pytest.mark.parametrize("tier", ["production", "qa"])
def test_environment_label_uses_deployment_tier(monkeypatch, tier):
    monkeypatch.setattr(nats_metrics.constants, "DEPLOYMENT_TIER", tier)
    assert nats_metrics.attributes("x.y")["environment"] == tier


@pytest.mark.asyncio
async def test_latency_histogram_includes_processing_delay(monkeypatch):
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    histogram = nats_metrics.NatsMetrics(provider)
    original = nats_metrics._default_metrics
    nats_metrics._default_metrics = histogram
    try:
        from data_manager.services.alert_dispatcher import AlertDispatcher

        dispatcher = AlertDispatcher(nats_client=SimpleNamespace())
        monkeypatch.setattr(dispatcher, "dispatch", lambda **_: asyncio.sleep(0.3))
        await dispatcher._on_message(
            SimpleNamespace(subject="events.alert", data=b"{}")
        )
        provider.force_flush()
        data = reader.get_metrics_data()
        points = [
            point
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == "petrosa_nats_consumer_latency_seconds"
            for point in metric.data.data_points
        ]
        assert sum(point.count for point in points) == 1
        assert sum(point.sum for point in points) >= 0.3
    finally:
        nats_metrics._default_metrics = original


# --- failure paths, queue wait, LLM consumer and startup guard (#934 review round 2) ---------


@pytest.fixture
def nats_reader(monkeypatch):
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    monkeypatch.setattr(
        nats_metrics, "_default_metrics", nats_metrics.NatsMetrics(provider)
    )
    yield reader, provider
    provider.shutdown()


def _latency_sum(reader):
    data = reader.get_metrics_data()
    return sum(
        p.sum
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "petrosa_nats_consumer_latency_seconds"
        for p in metric.data.data_points
    )


_BOTH_ONCE = {
    "petrosa_nats_message_size_bytes": 1,
    "petrosa_nats_consumer_latency_seconds": 1,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["execution", "pnl"])
async def test_latency_recorded_on_failure(nats_reader, monkeypatch, name):
    reader, provider = nats_reader
    consumer = _build(name)

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(consumer, "_handle_message", boom)
    await consumer._on_message(SimpleNamespace(subject="events.test", data=b"{}"))
    queued, receipt = await consumer._message_queue.get()
    with pytest.raises(RuntimeError):
        await consumer._process_message(queued, receipt)
    provider.force_flush()
    assert _counts(reader) == _BOTH_ONCE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,module,counter",
    [
        (
            "execution",
            "data_manager.consumer.execution_events_consumer",
            "execution_messages_failed",
        ),
        ("pnl", "data_manager.consumer.pnl_consumer", "pnl_messages_failed"),
    ],
)
async def test_worker_counts_processing_error(monkeypatch, name, module, counter):
    import importlib
    from unittest.mock import MagicMock

    mod = importlib.import_module(module)
    failed = MagicMock()
    monkeypatch.setattr(mod, counter, failed)
    consumer = _build(name)

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(consumer, "_handle_message", boom)
    await consumer._message_queue.put((SimpleNamespace(subject="x", data=b"{}"), 0.0))
    consumer.running = True
    task = asyncio.create_task(consumer._worker(0))
    for _ in range(100):
        if failed.add.called:
            break
        await asyncio.sleep(0.01)
    consumer.running = False
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert failed.add.call_args.args[1]["error_type"] == "processing"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["execution", "pnl"])
async def test_latency_includes_queue_wait(nats_reader, monkeypatch, name):
    reader, provider = nats_reader
    consumer = _build(name)

    async def ok(*args, **kwargs):
        return None

    monkeypatch.setattr(consumer, "_handle_message", ok)
    await consumer._on_message(SimpleNamespace(subject="events.test", data=b"{}"))
    await asyncio.sleep(0.2)
    queued, receipt = await consumer._message_queue.get()
    await consumer._process_message(queued, receipt)
    provider.force_flush()
    assert _latency_sum(reader) >= 0.2


@pytest.mark.asyncio
async def test_market_latency_recorded_on_failure(nats_reader):
    reader, provider = nats_reader
    consumer = _build("market")
    await consumer._on_message(SimpleNamespace(subject="events.test", data=b"not json"))
    queued, receipt = await consumer._message_queue.get()
    await consumer._process_message(queued, receipt)
    provider.force_flush()
    assert _counts(reader) == _BOTH_ONCE


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["decision", "intent"])
async def test_decision_intent_latency_recorded_on_failure(
    nats_reader, monkeypatch, name
):
    reader, provider = nats_reader
    consumer = _build(name)
    await consumer._on_message(SimpleNamespace(subject="events.test", data=b"not json"))
    queued, receipt = await consumer._message_queue.get()
    await consumer._process_message(queued, receipt)
    provider.force_flush()
    assert _counts(reader) == _BOTH_ONCE


@pytest.mark.asyncio
async def test_alert_latency_recorded_when_dispatch_fails(nats_reader, monkeypatch):
    reader, provider = nats_reader
    dispatcher = _build("alert")

    async def boom(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatcher, "dispatch", boom)
    await dispatcher._on_message(SimpleNamespace(subject="events.alert", data=b"{}"))
    provider.force_flush()
    assert _counts(reader) == _BOTH_ONCE


@pytest.mark.asyncio
async def test_drawdown_latency_recorded_when_insert_fails(nats_reader):
    from unittest.mock import AsyncMock

    reader, provider = nats_reader
    subscriber = _build("drawdown")
    subscriber._repo = SimpleNamespace(insert=AsyncMock(side_effect=RuntimeError("x")))
    await subscriber._on_message(SimpleNamespace(subject="events.dd", data=b"not json"))
    provider.force_flush()
    assert _counts(reader) == _BOTH_ONCE


@pytest.mark.asyncio
async def test_gap_latency_recorded_on_parse_failure(nats_reader):
    reader, provider = nats_reader
    detector = _build("gap")
    await detector._on_kline_event(
        SimpleNamespace(subject="market.data", data=b"not json")
    )
    provider.force_flush()
    assert _counts(reader) == _BOTH_ONCE


class _LlmMsg:
    def __init__(self, data):
        self.data = data
        self.metadata = SimpleNamespace(num_delivered=1)
        self.acked = self.naked = self.termed = False

    async def ack(self):
        self.acked = True

    async def nak(self, delay=None):
        self.naked = True

    async def term(self):
        self.termed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("save_fails", [False, True])
async def test_llm_consumer_records_size_and_latency(nats_reader, save_fails):
    import json
    from unittest.mock import AsyncMock, MagicMock

    from data_manager.consumer.llm_call_record_consumer import LlmCallRecordConsumer
    from tests.test_llm_call_records_841 import GATEWAY_PAYLOAD

    reader, provider = nats_reader
    store = MagicMock()
    store.save = AsyncMock(
        side_effect=RuntimeError("db") if save_fails else None, return_value=True
    )
    consumer = LlmCallRecordConsumer(MagicMock(), nats_client=MagicMock(), store=store)
    msg = _LlmMsg(json.dumps(GATEWAY_PAYLOAD).encode())
    await consumer.handle(msg)
    provider.force_flush()
    assert _counts(reader) == _BOTH_ONCE
    assert msg.naked is save_fails


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["", "dev"])
async def test_start_rejects_invalid_deployment_tier(monkeypatch, tier):
    import constants
    from data_manager.main import DataManagerApp

    monkeypatch.setattr(constants, "DEPLOYMENT_TIER", tier)
    with pytest.raises(ValueError, match="DEPLOYMENT_TIER"):
        await DataManagerApp().start()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["decision", "intent"])
@pytest.mark.parametrize("persisted", [True, False])
async def test_decision_intent_latency_includes_persistence(
    nats_reader, monkeypatch, name, persisted
):
    reader, provider = nats_reader
    consumer = _build(name)
    calls = []

    async def slow_persist(event):
        calls.append(event)
        await asyncio.sleep(0.3)
        return persisted

    monkeypatch.setattr(consumer, "_persist", slow_persist)
    body = (
        b'{"decision_id":"d1","intent_id":"i1","strategy_id":"s1",'
        b'"timestamp":"2026-01-01T00:00:00Z"}'
    )
    msg = SimpleNamespace(subject="events.test", data=body)
    await consumer._process_message(msg)
    provider.force_flush()
    assert len(calls) == 1
    assert _latency_sum(reader) >= 0.3
