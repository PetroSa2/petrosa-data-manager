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


@pytest.mark.asyncio
async def test_subscriber_callbacks_export_points(monkeypatch):
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    histogram = nats_metrics.NatsMetrics(provider)
    original = nats_metrics._default_metrics
    nats_metrics._default_metrics = histogram
    try:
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

        consumers = [
            (DecisionConsumer(nats_client=SimpleNamespace()), "events.decision"),
            (IntentConsumer(nats_client=SimpleNamespace()), "events.intent"),
            (MarketDataConsumer(nats_client=SimpleNamespace()), "events.market"),
            (
                ExecutionEventsConsumer(nats_client=SimpleNamespace()),
                "events.execution",
            ),
            (PnlConsumer(nats_client=SimpleNamespace()), "events.pnl"),
            (StreamingGapDetector(candle_repo=SimpleNamespace()), "events.kline"),
            (
                DrawdownBreachSubscriber(
                    repository=None, nats_client=SimpleNamespace()
                ),
                "events.drawdown",
            ),
            (AlertDispatcher(nats_client=SimpleNamespace()), "events.alert"),
        ]
        for consumer, subject in consumers[:3]:
            await consumer._on_message(SimpleNamespace(subject=subject, data=b"{}"))
            msg, receipt = await consumer._message_queue.get()
            consumer._persist = lambda event: asyncio.sleep(0)  # type: ignore[method-assign]
            await consumer._process_message(msg, receipt)

        for consumer, subject in consumers[3:]:
            callback = (
                getattr(consumer, "_on_kline_event", None) or consumer._on_message
            )
            await callback(SimpleNamespace(subject=subject, data=b"{}"))

        await asyncio.sleep(0)

        provider.force_flush()
        data = reader.get_metrics_data()
        assert data is not None
        points = {
            metric.name: metric.data.data_points
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        }
        assert (
            sum(point.count for point in points["petrosa_nats_message_size_bytes"]) == 6
        )
        assert (
            sum(
                point.count for point in points["petrosa_nats_consumer_latency_seconds"]
            )
            == 7
        )
        assert {
            point.attributes["nats_subject_family"]
            for point in points["petrosa_nats_message_size_bytes"]
        } == {"production"}

        assert all(
            point.attributes
            == {
                "environment": "qa",
                "service": "petrosa-data-manager",
                "nats_subject_family": "production",
            }
            for point in points["petrosa_nats_message_size_bytes"]
        )

        await AlertDispatcher(nats_client=SimpleNamespace())._on_message(
            SimpleNamespace(subject="events.alert", data=None)
        )
    finally:
        nats_metrics._default_metrics = original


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
