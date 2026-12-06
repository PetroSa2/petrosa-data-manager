import importlib.util
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FAKE = "mongodb+srv://fakeuser:s3cretpass@host.example.net/db"


def _load(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    spec = importlib.util.spec_from_file_location(
        "setup_leader_election", ROOT / "scripts" / "setup_leader_election.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_redact_url_hides_userinfo(monkeypatch):
    mod = _load(monkeypatch)
    out = mod.redact_url(FAKE)
    assert "s3cretpass" not in out
    assert "fakeuser" not in out
    assert out == "mongodb+srv://***@host.example.net/db"
    assert mod.redact_url("mongodb://h:27017/db") == "mongodb://h:27017/db"


@pytest.mark.asyncio
async def test_main_logs_never_contain_password(monkeypatch, caplog):
    mod = _load(monkeypatch)
    monkeypatch.setattr(mod.constants, "MONGODB_URL", FAKE)

    async def noop():
        return None

    monkeypatch.setattr(mod, "setup_leader_election_collections", noop)
    monkeypatch.setattr(mod, "verify_setup", noop, raising=False)
    with caplog.at_level(logging.INFO):
        try:
            await mod.main()
        except BaseException:
            pass
    assert "MongoDB URL: mongodb+srv://***@host.example.net/db" in caplog.text
    assert "s3cretpass" not in caplog.text


@pytest.mark.asyncio
async def test_connect_log_never_contains_password(monkeypatch, caplog):
    mod = _load(monkeypatch)
    monkeypatch.setattr(mod.constants, "MONGODB_URL", FAKE)

    def boom(url):
        raise RuntimeError("no connect")

    monkeypatch.setattr(mod.motor.motor_asyncio, "AsyncIOMotorClient", boom)
    with caplog.at_level(logging.INFO), pytest.raises(BaseException):
        await mod.setup_leader_election_collections()
    assert "Connecting to MongoDB: mongodb+srv://***@host.example.net/db" in caplog.text
    assert "s3cretpass" not in caplog.text
