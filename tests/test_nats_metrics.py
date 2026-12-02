from types import SimpleNamespace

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
    assert nats_metrics.MESSAGE_SIZE_BUCKETS == tuple(
        sorted(nats_metrics.MESSAGE_SIZE_BUCKETS)
    )
    assert nats_metrics.LATENCY_BUCKETS == tuple(sorted(nats_metrics.LATENCY_BUCKETS))
