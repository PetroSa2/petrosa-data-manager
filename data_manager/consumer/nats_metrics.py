"""Bounded OpenTelemetry metrics shared by NATS consumers."""

from __future__ import annotations

import time
from typing import Any

from opentelemetry import metrics

import constants

MESSAGE_SIZE_BUCKETS = (256, 1024, 4096, 16384, 65536, 262144, 1048576)
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)


def create_nats_histograms(meter: Any) -> tuple[Any, Any]:
    return (
        meter.create_histogram(
            "petrosa_nats_message_size_bytes",
            description="NATS message size observed when received",
            unit="By",
            explicit_bucket_boundaries_advisory=MESSAGE_SIZE_BUCKETS,
        ),
        meter.create_histogram(
            "petrosa_nats_consumer_latency_seconds",
            description="NATS consumer latency from receipt to processing boundary",
            unit="s",
            explicit_bucket_boundaries_advisory=LATENCY_BUCKETS,
        ),
    )


class NatsMetrics:
    def __init__(self, meter_provider: Any | None = None) -> None:
        meter = (meter_provider or metrics.get_meter_provider()).get_meter(
            "data_manager.nats"
        )
        self.nats_message_size, self.nats_consumer_latency = create_nats_histograms(
            meter
        )

    def record_received(self, msg: Any, subject: str) -> float:
        data = getattr(msg, "data", b"")
        self.nats_message_size.record(
            len(data) if isinstance(data, bytes | bytearray) else 0,
            attributes(subject),
        )
        return time.perf_counter()

    def record_latency(self, start_time: float, subject: str) -> None:
        self.nats_consumer_latency.record(
            time.perf_counter() - start_time, attributes(subject)
        )

    def observe(self, msg: Any, subject: str):
        start_time = self.record_received(msg, subject)

        class Observation:
            def __enter__(inner_self):
                return start_time

            def __exit__(inner_self, exc_type, exc_value, traceback):
                self.record_latency(start_time, subject)
                return False

        return Observation()


def subject_family(subject: str) -> str:
    return "qa" if subject.startswith("qa.") else "production"


def attributes(subject: str) -> dict[str, str]:
    return {
        "environment": constants.DEPLOYMENT_TIER,
        "service": constants.OTEL_SERVICE_NAME,
        "nats_subject_family": subject_family(subject),
    }


_default_metrics = NatsMetrics()
nats_message_size = _default_metrics.nats_message_size
nats_consumer_latency = _default_metrics.nats_consumer_latency


def record_received(msg: Any, subject: str) -> float:
    return _default_metrics.record_received(msg, subject)


def record_latency(start_time: float, subject: str) -> None:
    _default_metrics.record_latency(start_time, subject)


def observe_message(msg: Any, subject: str):
    return _default_metrics.observe(msg, subject)
