import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from data_manager.api.routes import ingest

T = "2026-09-24T00:00:00Z"


def _rec(symbol=None, rate="0.1"):
    rec = {"timestamp": T, "funding_rate": rate}
    if symbol is not None:
        rec["symbol"] = symbol
    return rec


@pytest.fixture
def mysql():
    m = MagicMock()
    ingest.set_database_manager(
        SimpleNamespace(mongodb_adapter=SimpleNamespace(db={}), mysql_adapter=m)
    )
    return m


@pytest.fixture
def insert(monkeypatch):
    mock = AsyncMock(side_effect=lambda rates: len(rates))
    monkeypatch.setattr(ingest.FundingRepository, "insert_batch", mock)
    return mock


def _run(**kw):
    return asyncio.run(ingest.ingest_funding(ingest.FundingRequest(**kw)))


def _rejected(reason):
    return ingest.ingest_rejected_total.labels(
        route="funding", reason=reason
    )._value.get()


def test_mixed_batch_is_split_and_uppercased(mysql, insert):
    result = _run(rates=[_rec("BTCUSDT"), _rec("ethusdt"), _rec("BTCUSDT")])
    assert result["inserted"] == 3
    assert result["by_symbol"] == {"BTCUSDT": 2, "ETHUSDT": 1}
    assert [r.symbol for r in insert.await_args.args[0]] == [
        "BTCUSDT",
        "ETHUSDT",
        "BTCUSDT",
    ]


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"rates": [_rec()]}, "missing_symbol"),
        ({"rates": [_rec("FOOUSDT")]}, "untracked_symbol"),
        ({"rates": [_rec("rates")]}, "placeholder_symbol"),
        ({"symbol": "rates", "rates": [_rec()]}, "placeholder_symbol"),
        ({"symbol": "BTCUSDT", "rates": [_rec("ETHUSDT")]}, "symbol_mismatch"),
        ({"rates": [_rec("BTCUSDT"), _rec("")]}, "missing_symbol"),
    ],
)
def test_bad_symbol_gives_422_and_writes_nothing(mysql, insert, kwargs, reason):
    before = _rejected(reason)
    with pytest.raises(HTTPException) as exc:
        _run(**kwargs)
    assert exc.value.status_code == 422
    assert insert.await_count == 0
    assert _rejected(reason) == before + 1


def test_legacy_single_symbol_request_still_works(mysql, insert):
    result = _run(symbol="btcusdt", rates=[_rec(), _rec(rate="0.2")])
    assert result["inserted"] == 2
    assert result["by_symbol"] == {"BTCUSDT": 2}
    assert {r.symbol for r in insert.await_args.args[0]} == {"BTCUSDT"}


def test_mysql_row_carries_the_record_symbol_never_rates(mysql):
    mongo = SimpleNamespace(db={}, write=AsyncMock(return_value=1))
    ingest.set_database_manager(
        SimpleNamespace(mongodb_adapter=mongo, mysql_adapter=mysql)
    )
    _run(rates=[_rec("ethusdt")])
    rows = [row for c in mysql.write.call_args_list for row in c.args[0]]
    assert [row.symbol for row in rows] == ["ETHUSDT"]
    assert rows[0].id.startswith("ETHUSDT:")
