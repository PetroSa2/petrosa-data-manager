"""Generic gateway collection policy tests."""

from data_manager.api.gateway_policy import DENY_BY_DESIGN, check_generic
from data_manager.persistence_registry import REGISTRY


def test_collection_policy_examples():
    assert check_generic("mongodb", "klines_15m", "insert") is True
    assert check_generic("mongodb", "tradeengine_boot_probes", "read") is True
    assert check_generic("mongodb", "tradeengine_boot_probes", "insert") is True
    assert check_generic("mongodb", "tradeengine_boot_probes", "delete") is False
    assert check_generic("mongodb", "app_config", "delete") is False
    assert check_generic("mysql", "klines_m15", "read") is True
    assert check_generic("mysql", "signals", "insert") is False


def test_every_registry_entry_has_policy_decision():
    from data_manager.api.gateway_policy import GENERIC_POLICY

    for collection in REGISTRY:
        assert collection in GENERIC_POLICY["mongodb"] or collection in DENY_BY_DESIGN


def test_the_equity_peak_collection_is_readable_and_upsertable_but_not_deletable():
    assert check_generic("mongodb", "risk_equity_peak", "read") is True
    assert check_generic("mongodb", "risk_equity_peak", "upsert") is True
    assert check_generic("mongodb", "risk_equity_peak", "delete") is False
    assert REGISTRY["risk_equity_peak"].classification == "operational"


def test_strategy_lifecycle_states_preserves_live_evidence_access():
    assert check_generic("mongodb", "strategy_lifecycle_states", "read") is True
    assert check_generic("mongodb", "strategy_lifecycle_states", "upsert") is True
    assert check_generic("mongodb", "strategy_lifecycle_states", "update") is True
    assert check_generic("mongodb", "strategy_lifecycle_states", "insert") is False
    assert check_generic("mongodb", "strategy_lifecycle_states", "delete") is False
    assert REGISTRY["strategy_lifecycle_states"].classification == "transient_only"


def test_cio_gate_decisions_is_denied_to_the_generic_gateway():
    from data_manager.api.gateway_policy import GENERIC_POLICY

    assert "cio_gate_decisions" in REGISTRY
    assert "cio_gate_decisions" not in GENERIC_POLICY["mongodb"]
    assert "cio_gate_decisions" in DENY_BY_DESIGN
    for op in ("read", "insert", "upsert", "update", "delete"):
        assert check_generic("mongodb", "cio_gate_decisions", op) is False
