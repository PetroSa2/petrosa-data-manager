"""Bounded OpenTelemetry metrics shared by NATS consumers."""

from __future__ import annotations

import time
from typing import Any

from opentelemetry import metrics

import constants

_meter = metrics.get_meter("data_manager.nats")
MESSAGE_SIZE_BUCKETS = (128, 512, 2048, 8192, 32768, 131072, 524288, 2097152)
LATENCY_BUCKETS = (0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 30.0, 120.0)

nats_message_size = _meter.create_histogram(
    "petrosa_nats_message_size_bytes",
    description="NATS message size observed when received",
    unit="By",
)
nats_consumer_latency = _meter.create_histogram(
    "petrosa_nats_consumer_latency_seconds",
    description="NATS consumer latency from receipt to processing boundary",
    unit="s",
)


def subject_family(subject: str) -> str:
    return "qa" if subject.startswith("qa.") else "production"


def attributes(subject: str) -> dict[str, str]:
    return {
        "environment": constants.ENVIRONMENT,
        "service": constants.OTEL_SERVICE_NAME,
        "nats_subject_family": subject_family(subject),
    }


def record_received(msg: Any, subject: str) -> float:
    nats_message_size.record(len(getattr(msg, "data", b"")), attributes(subject))
    return time.monotonic()


def record_latency(start_time: float, subject: str) -> None:
    nats_consumer_latency.record(time.monotonic() - start_time, attributes(subject))
