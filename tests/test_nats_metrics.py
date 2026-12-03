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
        from data_manager.consumer.execution_events_consumer import (
            ExecutionEventsConsumer,
        )
        from data_manager.consumer.pnl_consumer import PnlConsumer
        from data_manager.services.alert_dispatcher import AlertDispatcher
        from data_manager.services.drawdown_breach_subscriber import (
            DrawdownBreachSubscriber,
        )

        msg = SimpleNamespace(subject="events.test", data=b"{}")
        consumers = [
            ExecutionEventsConsumer(nats_client=SimpleNamespace()),
            PnlConsumer(nats_client=SimpleNamespace()),
            StreamingGapDetector(candle_repo=SimpleNamespace()),
            DrawdownBreachSubscriber(repository=None, nats_client=SimpleNamespace()),
            AlertDispatcher(nats_client=SimpleNamespace()),
        ]
        for consumer in consumers:
            callback = (
                getattr(consumer, "_on_kline_event", None) or consumer._on_message
            )
            await callback(msg)

        provider.force_flush()
        data = reader.get_metrics_data()
        assert data is not None
        points = {
            metric.name: metric.data.data_points
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        }
        assert len(points["petrosa_nats_message_size_bytes"]) >= 1
        assert len(points["petrosa_nats_consumer_latency_seconds"]) >= 1
    finally:
        nats_metrics._default_metrics = original
