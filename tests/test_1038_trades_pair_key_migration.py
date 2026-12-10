"""Migration 021 contract: trades is unique on (symbol, trade_id), not on trade_id alone (petrosa-data-manager#1038).

Static checks run everywhere. The rehearsal runs the exact files on a throwaway MySQL 5.7 container (or the server
named by MYSQL_REHEARSAL_HOST) and skips when Docker is unavailable.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

import pytest
import sqlalchemy as sa

MIGRATIONS = Path(__file__).parents[1] / "data_manager" / "scripts" / "migrations"
FORWARD = MIGRATIONS / "021_trades_symbol_trade_id_unique.sql"
ROLLBACK = MIGRATIONS / "021_trades_symbol_trade_id_unique_rollback.sql"
MIGRATION_ID = "021_trades_symbol_trade_id_unique"

OLD_TRADES = """
CREATE TABLE trades (
  id VARCHAR(64) NOT NULL PRIMARY KEY,
  symbol VARCHAR(20) NOT NULL,
  trade_id BIGINT NOT NULL,
  price DECIMAL(20,8) NOT NULL,
  UNIQUE KEY idx_trades_trade_id (trade_id),
  KEY idx_trades_symbol_timestamp (symbol, price)
) ENGINE=InnoDB
"""


def _code(path: Path) -> str:
    return "\n".join(
        line
        for line in path.read_text().splitlines()
        if not line.lstrip().startswith("--")
    )


def _statements(path: Path) -> list[str]:
    return [part.strip() for part in _code(path).split(";") if part.strip()]


def _text(path: Path) -> str:
    return _code(path).upper()


def test_adapter_declares_the_pair_key_and_not_the_global_one():
    from data_manager.db.mysql_adapter import MySQLAdapter

    adapter = MySQLAdapter("sqlite:///:memory:", role="serving")
    adapter.engine_options = {}
    adapter.connect()
    table = adapter._get_table("trades")
    uniques = {
        c.name: list(c.columns.keys())
        for c in table.constraints
        if isinstance(c, sa.UniqueConstraint)
    }
    assert uniques == {"idx_trades_symbol_trade_id": ["symbol", "trade_id"]}
    assert table.primary_key.columns.keys() == ["id"]


def test_forward_adds_the_pair_index_before_it_drops_the_old_one():
    code = _text(FORWARD)
    add = code.index("ADD UNIQUE INDEX IDX_TRADES_SYMBOL_TRADE_ID (SYMBOL, TRADE_ID)")
    drop = code.index("DROP INDEX IDX_TRADES_TRADE_ID")
    assert add < drop
    # The pair index is verified between the add and the drop.
    assert "STOP_021_PAIR_INDEX_NOT_VERIFIED" in code[add:drop]
    # Recording comes last, after the final verification.
    record = code.index("INSERT INTO SCHEMA_MIGRATIONS")
    assert code.index("STOP_021_FINAL_INDEX_STATE_WRONG") < record
    assert code.rindex("ALTER TABLE") < record
    assert MIGRATION_ID.upper() in code[record:]


@pytest.mark.parametrize("path", [FORWARD, ROLLBACK], ids=["forward", "rollback"])
def test_every_alter_is_online_guarded_and_never_a_table_copy(path: Path):
    code = _text(path)
    alters = re.findall(r"'ALTER TABLE[^']*'", code)
    assert len(alters) == 2
    assert all("ALGORITHM=INPLACE, LOCK=NONE" in a for a in alters)
    assert "INFORMATION_SCHEMA.STATISTICS" in code
    assert "SET SESSION LOCK_WAIT_TIMEOUT = 5" in code
    assert "ALGORITHM=COPY" not in code
    for word in ("DROP TABLE", "TRUNCATE", "DELETE FROM TRADES", "IF NOT EXISTS ("):
        assert word not in code


def test_rollback_refuses_cross_symbol_ids_and_restores_before_it_drops():
    code = _text(ROLLBACK)
    check = code.index("GROUP BY TRADE_ID HAVING COUNT(*) > 1")
    restore = code.index("ADD UNIQUE INDEX IDX_TRADES_TRADE_ID (TRADE_ID)")
    verify = code.index("STOP_021_ROLLBACK_OLD_INDEX_NOT_VERIFIED")
    drop = code.index("DROP INDEX IDX_TRADES_SYMBOL_TRADE_ID")
    assert check < restore < verify < drop
    assert "STOP_021_ROLLBACK_CROSS_SYMBOL_TRADE_IDS_EXIST" in code[:restore]
    assert "DELETE FROM TRADES" not in code


def test_each_drop_is_preceded_by_a_definition_check_of_the_index_it_drops():
    forward = _text(FORWARD)
    drop = forward.index("DROP INDEX IDX_TRADES_TRADE_ID")
    assert forward.index("STOP_021_OLD_INDEX_HAS_ANOTHER_DEFINITION") < drop
    rollback = _text(ROLLBACK)
    drop = rollback.index("DROP INDEX IDX_TRADES_SYMBOL_TRADE_ID")
    assert rollback.index("STOP_021_ROLLBACK_PAIR_INDEX_HAS_ANOTHER_DEFINITION") < drop


def test_no_ddl_runs_inside_a_transaction():
    for path in (FORWARD, ROLLBACK):
        assert not re.search(r"\b(START TRANSACTION|BEGIN)\b", _text(path))


# ---------------------------------------------------------------- MySQL 5.7 rehearsal


def _rows(cursor, sql: str) -> list[tuple]:
    cursor.execute(sql)
    return list(cursor.fetchall())


def _indexes(cursor) -> dict[str, tuple[int, tuple[str, ...]]]:
    rows = _rows(
        cursor,
        "SELECT index_name, non_unique, column_name FROM information_schema.statistics "
        "WHERE table_schema = DATABASE() AND table_name = 'trades' ORDER BY index_name, seq_in_index",
    )
    found: dict[str, tuple[int, tuple[str, ...]]] = {}
    for name, non_unique, column in rows:
        old = found.get(name, (int(non_unique), ()))
        found[name] = (int(non_unique), old[1] + (column,))
    return found


def _run(cursor, path: Path) -> None:
    for statement in _statements(path):
        cursor.execute(statement)


SAFE_DATABASE = re.compile(r"^(rehearsal|disposable|scratch)_[a-z0-9_]+$")


def _check_target(host: str | None, database: str, opt_in: str | None) -> bool:
    """The rehearsal drops `trades` and `schema_migrations`: an external server needs an explicit opt-in and a
    database named as disposable. Anything else fails closed."""
    if host is None:
        return True
    if opt_in != "yes":
        raise RuntimeError(
            "set MYSQL_REHEARSAL_DISPOSABLE=yes to rehearse on an external server"
        )
    if not SAFE_DATABASE.match(database):
        raise RuntimeError(
            f"database {database!r} is not named rehearsal_*, disposable_* or scratch_*"
        )
    return True


@pytest.mark.parametrize(
    ("host", "database", "opt_in"),
    [
        ("db.example", "petrosa_lab", "yes"),
        ("db.example", "petrosa", "yes"),
        ("db.example", "rehearsal_x", None),
        ("db.example", "rehearsal_x", "true"),
        ("db.example", "rehearsal", "yes"),
        ("db.example", "prod_rehearsal_x", "yes"),
    ],
)
def test_rehearsal_refuses_an_unsafe_external_target(host, database, opt_in):
    with pytest.raises(RuntimeError) as refused:
        _check_target(host, database, opt_in)
    assert str(refused.value)


def test_rehearsal_accepts_a_disposable_external_target_and_its_own_container():
    assert _check_target("db.example", "rehearsal_1038", "yes")
    assert _check_target(None, "petrosa_lab", None)


def _fresh(cursor) -> None:
    cursor.execute("DROP TABLE IF EXISTS trades")
    cursor.execute("DROP TABLE IF EXISTS schema_migrations")
    cursor.execute(OLD_TRADES)
    cursor.execute(
        "INSERT INTO trades (id, symbol, trade_id, price) VALUES ('u1', 'BTCUSDT', 7, 1), ('u2', 'BTCUSDT', 8, 2)"
    )


def _connect(pymysql):
    container_name = "petrosa-trades-pair-key-mysql-57"
    external_host = os.getenv("MYSQL_REHEARSAL_HOST")
    _check_target(
        external_host,
        os.getenv("MYSQL_REHEARSAL_DATABASE", "petrosa_lab"),
        os.getenv("MYSQL_REHEARSAL_DISPOSABLE"),
    )
    owns_container = external_host is None
    port = int(os.getenv("MYSQL_REHEARSAL_PORT", "3306"))
    if owns_container:
        subprocess.run(
            ["docker", "rm", "-f", container_name], check=False, capture_output=True
        )
        docker = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-d",
                "--platform",
                "linux/amd64",
                "--name",
                container_name,
                "-e",
                "MYSQL_ROOT_PASSWORD=labpass",
                "-e",
                "MYSQL_DATABASE=petrosa_lab",
                "-p",
                "127.0.0.1:0:3306",
                "mysql:5.7",
            ],
            capture_output=True,
            text=True,
        )
        if docker.returncode != 0:
            pytest.skip("Docker is unavailable for the local MySQL 5.7 rehearsal")
        port_result = subprocess.run(
            ["docker", "port", container_name, "3306/tcp"],
            check=False,
            capture_output=True,
            text=True,
        )
        if port_result.returncode != 0:
            pytest.skip("MySQL 5.7 container did not start (needs an amd64 host)")
        port = int(port_result.stdout.splitlines()[0].rsplit(":", 1)[1].strip())
    connection = None
    for _ in range(60):
        try:
            connection = pymysql.connect(
                host=external_host or "127.0.0.1",
                port=port,
                user=os.getenv("MYSQL_REHEARSAL_USER", "root"),
                password=os.getenv("MYSQL_REHEARSAL_PASSWORD", "labpass"),
                database=os.getenv("MYSQL_REHEARSAL_DATABASE", "petrosa_lab"),
                connect_timeout=2,
                autocommit=True,
            )
            break
        except pymysql.MySQLError:
            time.sleep(2)
    return connection, owns_container, container_name


def test_021_rehearsal_on_mysql_57():
    pymysql = pytest.importorskip("pymysql")
    connection, owns_container, container_name = _connect(pymysql)
    try:
        if connection is None:
            pytest.fail("MySQL 5.7 container did not become ready")
        with connection, connection.cursor() as cursor:
            cursor.execute("SELECT VERSION()")
            assert cursor.fetchone()[0].startswith(
                os.getenv("MYSQL_REHEARSAL_VERSION", "5.7")
            )
            pair = (0, ("symbol", "trade_id"))
            old = (0, ("trade_id",))

            # Forward from the old shape; a second run changes nothing.
            _fresh(cursor)
            _run(cursor, FORWARD)
            after = _indexes(cursor)
            assert after["idx_trades_symbol_trade_id"] == pair
            assert "idx_trades_trade_id" not in after
            assert "idx_trades_symbol_timestamp" in after
            assert _rows(cursor, "SELECT COUNT(*) FROM trades") == [(2,)]
            _run(cursor, FORWARD)
            assert _indexes(cursor) == after
            assert _rows(
                cursor,
                f"SELECT COUNT(*) FROM schema_migrations WHERE migration_id = '{MIGRATION_ID}'",
            ) == [(1,)]

            # The point of the ticket: same trade_id on another symbol inserts, a repeated pair does not.
            cursor.execute(
                "INSERT INTO trades (id, symbol, trade_id, price) VALUES ('u3', 'ETHUSDT', 7, 3)"
            )
            with pytest.raises(pymysql.err.IntegrityError):
                cursor.execute(
                    "INSERT INTO trades (id, symbol, trade_id, price) VALUES ('u4', 'BTCUSDT', 7, 9)"
                )
            assert _rows(
                cursor, "SELECT id FROM trades WHERE trade_id = 7 ORDER BY id"
            ) == [
                ("u1",),
                ("u3",),
            ]

            # Rollback is refused while a trade_id is held by two symbols; nothing changes.
            before = _indexes(cursor)
            with pytest.raises(pymysql.err.ProgrammingError):
                _run(cursor, ROLLBACK)
            assert _indexes(cursor) == before
            assert _rows(cursor, "SELECT COUNT(*) FROM trades") == [(3,)]

            # Rollback is allowed once ids are unique; a second run changes nothing.
            cursor.execute("DELETE FROM trades WHERE id = 'u3'")
            _run(cursor, ROLLBACK)
            rolled = _indexes(cursor)
            assert rolled["idx_trades_trade_id"] == old
            assert "idx_trades_symbol_trade_id" not in rolled
            _run(cursor, ROLLBACK)
            assert _indexes(cursor) == rolled

            # Interrupted between add and drop: both indexes exist, rerun finishes the job.
            _fresh(cursor)
            cursor.execute(
                "ALTER TABLE trades ADD UNIQUE INDEX idx_trades_symbol_trade_id (symbol, trade_id)"
            )
            _run(cursor, FORWARD)
            assert "idx_trades_trade_id" not in _indexes(cursor)

            # A wrong same-name old index stops the forward script before any drop or recording.
            _fresh(cursor)
            cursor.execute("ALTER TABLE trades DROP INDEX idx_trades_trade_id")
            cursor.execute(
                "ALTER TABLE trades ADD INDEX idx_trades_trade_id (trade_id)"
            )
            with pytest.raises(pymysql.err.ProgrammingError):
                _run(cursor, FORWARD)
            assert _indexes(cursor)["idx_trades_trade_id"] == (1, ("trade_id",))
            assert _rows(cursor, "SELECT COUNT(*) FROM schema_migrations") == [(0,)]

            # A wrong same-name pair index stops the rollback before it drops anything.
            _fresh(cursor)
            cursor.execute(
                "ALTER TABLE trades ADD UNIQUE INDEX idx_trades_symbol_trade_id (trade_id, symbol)"
            )
            with pytest.raises(pymysql.err.ProgrammingError):
                _run(cursor, ROLLBACK)
            assert _indexes(cursor)["idx_trades_symbol_trade_id"] == (
                0,
                ("trade_id", "symbol"),
            )

            # A same-name index with another definition stops the script and drops nothing.
            _fresh(cursor)
            cursor.execute(
                "ALTER TABLE trades ADD UNIQUE INDEX idx_trades_symbol_trade_id (trade_id, symbol)"
            )
            with pytest.raises(pymysql.err.ProgrammingError):
                _run(cursor, FORWARD)
            assert "idx_trades_trade_id" in _indexes(cursor)
            assert _rows(
                cursor,
                f"SELECT COUNT(*) FROM schema_migrations WHERE migration_id = '{MIGRATION_ID}'",
            ) == [(0,)]
    finally:
        if owns_container:
            subprocess.run(
                ["docker", "rm", "-f", container_name], check=False, capture_output=True
            )
