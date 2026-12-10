"""trades_* are copied to MySQL and stamped so the Mongo TTL can expire them (#893)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import constants
from data_manager.api.middleware import metrics
from data_manager.maintenance.trades_recopy import (
    TradesCollectionRecopy,
    TradesRecopy,
)

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _trade(trade_id, age_seconds, **extra):
    stamp = NOW - timedelta(seconds=age_seconds)
    return {
        "_id": f"oid-{trade_id}",
        "symbol": "BTCUSDT",
        "trade_id": trade_id,
        "timestamp": stamp,
        "price": "100",
        "quantity": "2",
        "quote_quantity": "200",
        "is_buyer_maker": True,
        "order_id": "order-1",
        "commission": "0.01",
        "commission_asset": "USDT",
        "trade_time": stamp,
        "extracted_at": stamp,
        "extractor_version": "1.0.0",
        "source": "binance",
        **extra,
    }


class _Cursor:
    def __init__(self, found):
        self.found = found

    def sort(self, field, direction=1):
        self.found.sort(key=lambda d: d[field])
        return self

    def limit(self, n):
        self.found = self.found[:n]
        return self

    async def to_list(self, length=None):
        return list(self.found)


class FakeCollection:
    def __init__(self, documents):
        self.documents = documents
        self.indexes = []

    def find(self, query, **kwargs):
        cutoff = query["$or"][0]["timestamp"]["$lt"]
        return _Cursor(
            [
                d
                for d in self.documents
                if "mysql_copied_at" not in d and d["timestamp"] < cutoff
            ]
        )

    async def update_many(self, query, update):
        for document in self.documents:
            if document["_id"] in query["_id"]["$in"] and (
                "mysql_copied_at" not in document
            ):
                document.update(update["$set"])

    async def create_index(self, keys, **kwargs):
        self.indexes.append(keys)

    async def count_documents(self, query, **kwargs):
        cutoff = query["timestamp"]["$lt"]
        return sum(
            1
            for d in self.documents
            if "mysql_copied_at" not in d and d["timestamp"] < cutoff
        )


class FakeDb(dict):
    async def list_collection_names(self):
        return list(self)


class FakeMysql:
    def __init__(self, failed=0, foreign=()):
        self.failed = failed
        self.foreign = set(foreign)
        self.calls = []

    def existing_trade_keys(self, trade_ids):
        return {("OTHERUSDT" if i in self.foreign else "BTCUSDT", i) for i in trade_ids}

    def write_batch(self, models, table, size, *, insert_only, natural_key):
        self.calls.append((table, insert_only, natural_key, len(models)))
        return SimpleNamespace(
            inserted=len(models) - self.failed, duplicates=0, failed=self.failed
        )


def _job(documents, mysql):
    trades = FakeCollection(documents)
    events = FakeCollection([])
    manager = SimpleNamespace(
        mongodb_adapter=SimpleNamespace(
            db=FakeDb({"trades_BTCUSDT": trades, "execution_events": events})
        ),
        mysql_adapter=mysql,
    )
    return TradesRecopy(manager), trades


@pytest.mark.asyncio
async def test_old_trades_are_copied_insert_only_and_stamped():
    mysql = FakeMysql()
    job, trades = _job([_trade(1, 3600), _trade(2, 10)], mysql)

    copied = await job.run_once(NOW)

    assert copied == 1
    assert mysql.calls == [("trades", True, ("symbol", "trade_id"), 1)]
    assert "mysql_copied_at" in trades.documents[0]
    assert "mysql_copied_at" not in trades.documents[1]  # inside the grace period
    assert trades.indexes  # the (mysql_copied_at, timestamp) scan index


@pytest.mark.asyncio
async def test_failed_mysql_write_leaves_the_trade_unstamped():
    job, trades = _job([_trade(1, 3600)], FakeMysql(failed=1))

    assert await job.run_once(NOW) == 0

    assert "mysql_copied_at" not in trades.documents[0]


@pytest.mark.asyncio
async def test_invalid_trade_is_skipped_and_stays_unstamped():
    broken = _trade(1, 3600)
    del broken["order_id"]
    job, trades = _job([broken, _trade(2, 3600)], FakeMysql())

    assert await job.run_once(NOW) == 1
    assert "mysql_copied_at" not in trades.documents[0]
    assert "mysql_copied_at" in trades.documents[1]


@pytest.mark.asyncio
async def test_gauge_counts_unstamped_documents_older_than_the_ttl():
    old = constants.TRADES_TTL_SECONDS + 60
    job, _ = _job([_trade(1, old), _trade(2, 10)], FakeMysql(failed=1))

    await job.run_once(NOW)
    await job._report_unstamped(["trades_BTCUSDT"], NOW)

    gauge = metrics.MYSQL_UNSTAMPED_PAST_TTL_DOCS.labels(collection="trades_BTCUSDT")
    assert gauge._value.get() == 1


def test_only_trades_symbol_collections_are_accepted():
    with pytest.raises(ValueError) as error:
        TradesCollectionRecopy(MagicMock(), "pnl_events")
    assert "pnl_events" in str(error.value)


@pytest.mark.asyncio
async def test_same_trade_id_on_another_symbol_stays_unstamped_and_is_not_retried():
    job, trades = _job([_trade(1, 3600), _trade(2, 3600)], FakeMysql(foreign={2}))

    await job.run_once(NOW)

    assert "mysql_copied_at" in trades.documents[0]
    assert "mysql_copied_at" not in trades.documents[1]
    skipped = metrics.MYSQL_ARCHIVE_RECOPY_SKIPPED.labels(
        collection="trades_BTCUSDT", reason="trade_id_conflict"
    )
    assert skipped._value.get() == 1
    assert "oid-2" in job._jobs["trades_BTCUSDT"]._skip


def test_existing_trade_keys_returns_symbol_and_trade_id_pairs():
    from data_manager.db.mysql_adapter import MySQLAdapter

    adapter = MySQLAdapter("mysql+pymysql://u:p@localhost/db", role="adhoc")
    adapter._connected = True
    import sqlalchemy as sa

    adapter.tables["trades"] = sa.Table(
        "trades",
        sa.MetaData(),
        sa.Column("symbol", sa.String(20)),
        sa.Column("trade_id", sa.BigInteger),
    )
    conn = MagicMock()
    conn.execute.return_value.all.return_value = [("ETHUSDT", 7), ("BTCUSDT", 8)]
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    with patch.object(adapter, "_ensure_connected", return_value=engine):
        keys = adapter.existing_trade_keys([7, 8])

    assert keys == {("ETHUSDT", 7), ("BTCUSDT", 8)}
