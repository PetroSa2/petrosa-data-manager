-- Operator-run migration for PetroSa2/petrosa-data-manager#1038 (MySQL 5.7, InnoDB).
-- trades was unique on trade_id alone, but Binance trade ids are unique per symbol. This makes the key (symbol, trade_id).
-- Order: add the pair index, verify it, drop the old global index, verify, record. Never the other way round.
-- Every ALTER is online (ALGORITHM=INPLACE, LOCK=NONE): the server refuses rather than copy the table. A refusal is a
-- stop-and-reschedule, never a reason to remove those clauses. DDL commits implicitly: a transaction is no rollback.
-- A failed check below runs a statement on a missing table, so the mysql client stops with an error (use no --force).
-- Rerunnable after an interruption between add and drop. The id column stays the surrogate primary key.
-- Run the preflight in the PR runbook first (backup, duplicate (symbol, trade_id) pairs, disk, log size).
-- SHOW CREATE TABLE trades;
SET SESSION lock_wait_timeout = 5;
CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_id VARCHAR(128) NOT NULL PRIMARY KEY,
    applied_at DATETIME(6) NOT NULL
) ENGINE=InnoDB;
--
-- 1. A pair index that exists under the new name must be exactly (symbol, trade_id) and unique, or we stop.
SET @pair_present := (SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_symbol_trade_id');
SET @pair_ok := (SELECT COUNT(*) FROM (
    SELECT index_name FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_symbol_trade_id'
    GROUP BY index_name
    HAVING COUNT(*) = 2 AND MAX(non_unique) = 0 AND MAX(sub_part) IS NULL
       AND MAX(CASE WHEN seq_in_index = 1 THEN column_name END) = 'symbol'
       AND MAX(CASE WHEN seq_in_index = 2 THEN column_name END) = 'trade_id') AS pair_def);
SET @stop_stmt := IF(@pair_present > 0 AND @pair_ok = 0,
    'SELECT * FROM stop_021_idx_trades_symbol_trade_id_has_another_definition', 'SELECT 1');
PREPARE stop_stmt FROM @stop_stmt;
EXECUTE stop_stmt;
DEALLOCATE PREPARE stop_stmt;
--
-- 2. Add the pair index online when it is absent.
SET @add_ddl := IF(@pair_present = 0,
    'ALTER TABLE trades ADD UNIQUE INDEX idx_trades_symbol_trade_id (symbol, trade_id), ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT 1');
PREPARE add_stmt FROM @add_ddl;
EXECUTE add_stmt;
DEALLOCATE PREPARE add_stmt;
--
-- 3. Verify the pair index before anything is dropped.
SET @pair_ok := (SELECT COUNT(*) FROM (
    SELECT index_name FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_symbol_trade_id'
    GROUP BY index_name
    HAVING COUNT(*) = 2 AND MAX(non_unique) = 0 AND MAX(sub_part) IS NULL
       AND MAX(CASE WHEN seq_in_index = 1 THEN column_name END) = 'symbol'
       AND MAX(CASE WHEN seq_in_index = 2 THEN column_name END) = 'trade_id') AS pair_def);
SET @stop_stmt := IF(@pair_ok = 0, 'SELECT * FROM stop_021_pair_index_not_verified', 'SELECT 1');
PREPARE stop_stmt FROM @stop_stmt;
EXECUTE stop_stmt;
DEALLOCATE PREPARE stop_stmt;
--
-- 4. Drop the old global index online, only now and only when it exists. A same-name index that is not exactly
-- unique (trade_id) alone is not ours: stop before any drop.
SET @old_present := (SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_trade_id');
SET @old_ok := (SELECT COUNT(*) FROM (
    SELECT index_name FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_trade_id'
    GROUP BY index_name
    HAVING COUNT(*) = 1 AND MAX(non_unique) = 0 AND MAX(sub_part) IS NULL AND MAX(column_name) = 'trade_id') AS old_def);
SET @stop_stmt := IF(@old_present > 0 AND @old_ok = 0, 'SELECT * FROM stop_021_old_index_has_another_definition', 'SELECT 1');
PREPARE stop_stmt FROM @stop_stmt;
EXECUTE stop_stmt;
DEALLOCATE PREPARE stop_stmt;
SET @drop_ddl := IF(@old_present > 0,
    'ALTER TABLE trades DROP INDEX idx_trades_trade_id, ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT 1');
PREPARE drop_stmt FROM @drop_ddl;
EXECUTE drop_stmt;
DEALLOCATE PREPARE drop_stmt;
--
-- 5. Verify both ends, then record. Nothing is recorded unless the old index is gone and the pair index is right.
SET @old_present := (SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_trade_id');
SET @pair_ok := (SELECT COUNT(*) FROM (
    SELECT index_name FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_symbol_trade_id'
    GROUP BY index_name
    HAVING COUNT(*) = 2 AND MAX(non_unique) = 0 AND MAX(sub_part) IS NULL
       AND MAX(CASE WHEN seq_in_index = 1 THEN column_name END) = 'symbol'
       AND MAX(CASE WHEN seq_in_index = 2 THEN column_name END) = 'trade_id') AS pair_def);
SET @stop_stmt := IF(@old_present > 0 OR @pair_ok = 0, 'SELECT * FROM stop_021_final_index_state_wrong', 'SELECT 1');
PREPARE stop_stmt FROM @stop_stmt;
EXECUTE stop_stmt;
DEALLOCATE PREPARE stop_stmt;
INSERT INTO schema_migrations (migration_id, applied_at)
VALUES ('021_trades_symbol_trade_id_unique', UTC_TIMESTAMP(6))
ON DUPLICATE KEY UPDATE migration_id = VALUES(migration_id);
-- SHOW CREATE TABLE trades;
