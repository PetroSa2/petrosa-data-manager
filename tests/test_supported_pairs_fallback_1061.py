import importlib

import constants

FUNDED = {
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "ADAUSDT", "DOTUSDT",
    "LINKUSDT", "LTCUSDT", "BCHUSDT", "XLMUSDT", "XRPUSDT",
}  # fmt: skip


def test_supported_pairs_fallback_matches_funded_set(monkeypatch):
    monkeypatch.delenv("SUPPORTED_PAIRS", raising=False)
    try:
        reloaded = importlib.reload(constants)
        assert set(reloaded.SUPPORTED_PAIRS) == FUNDED
        assert len(reloaded.SUPPORTED_PAIRS) == 10
        assert "SOLUSDT" not in reloaded.SUPPORTED_PAIRS
    finally:
        monkeypatch.undo()
        importlib.reload(constants)
