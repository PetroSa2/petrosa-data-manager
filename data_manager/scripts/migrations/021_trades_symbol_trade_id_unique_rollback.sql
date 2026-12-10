-- Rollback for 021_trades_symbol_trade_id_unique (PetroSa2/petrosa-data-manager#1038). Operator-run.
-- Allowed only while no trade_id is held by two symbols. If one is, the script stops: both rows and the pair key stay.
-- Rows are never deleted to force a rollback. Restoring a snapshot instead needs its own explicit recovery plan.
-- Restores the old global index first, verifies it, then drops the pair index. Both ALTERs are online.
-- A failed check runs a statement on a missing table, so the mysql client stops with an error (use no --force).
-- SHOW CREATE TABLE trades;
SET SESSION lock_wait_timeout = 5;
--
-- 1. Stop when any trade_id is stored under more than one symbol.
SET @cross_symbol_ids := (SELECT COUNT(*) FROM (
    SELECT trade_id FROM trades GROUP BY trade_id HAVING COUNT(*) > 1 LIMIT 1) AS dup);
SET @stop_stmt := IF(@cross_symbol_ids > 0, 'SELECT * FROM stop_021_rollback_cross_symbol_trade_ids_exist', 'SELECT 1');
PREPARE stop_stmt FROM @stop_stmt;
EXECUTE stop_stmt;
DEALLOCATE PREPARE stop_stmt;
--
-- 2. Restore the old global unique index when absent; a same-name index with another definition stops the script.
SET @old_present := (SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_trade_id');
SET @old_ok := (SELECT COUNT(*) FROM (
    SELECT index_name FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_trade_id'
    GROUP BY index_name
    HAVING COUNT(*) = 1 AND MAX(non_unique) = 0 AND MAX(sub_part) IS NULL AND MAX(column_name) = 'trade_id') AS old_def);
SET @stop_stmt := IF(@old_present > 0 AND @old_ok = 0, 'SELECT * FROM stop_021_rollback_old_index_has_another_definition', 'SELECT 1');
PREPARE stop_stmt FROM @stop_stmt;
EXECUTE stop_stmt;
DEALLOCATE PREPARE stop_stmt;
SET @restore_ddl := IF(@old_present = 0,
    'ALTER TABLE trades ADD UNIQUE INDEX idx_trades_trade_id (trade_id), ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT 1');
PREPARE restore_stmt FROM @restore_ddl;
EXECUTE restore_stmt;
DEALLOCATE PREPARE restore_stmt;
--
-- 3. Verify the restored index before the pair index goes.
SET @old_ok := (SELECT COUNT(*) FROM (
    SELECT index_name FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_trade_id'
    GROUP BY index_name
    HAVING COUNT(*) = 1 AND MAX(non_unique) = 0 AND MAX(sub_part) IS NULL AND MAX(column_name) = 'trade_id') AS old_def);
SET @stop_stmt := IF(@old_ok = 0, 'SELECT * FROM stop_021_rollback_old_index_not_verified', 'SELECT 1');
PREPARE stop_stmt FROM @stop_stmt;
EXECUTE stop_stmt;
DEALLOCATE PREPARE stop_stmt;
--
-- 4. Drop the pair index online when it exists and is exactly unique (symbol, trade_id); else stop before the drop.
SET @pair_present := (SELECT COUNT(*) FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_symbol_trade_id');
SET @pair_ok := (SELECT COUNT(*) FROM (
    SELECT index_name FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'trades' AND index_name = 'idx_trades_symbol_trade_id'
    GROUP BY index_name
    HAVING COUNT(*) = 2 AND MAX(non_unique) = 0 AND MAX(sub_part) IS NULL
       AND MAX(CASE WHEN seq_in_index = 1 THEN column_name END) = 'symbol'
       AND MAX(CASE WHEN seq_in_index = 2 THEN column_name END) = 'trade_id') AS pair_def);
SET @stop_stmt := IF(@pair_present > 0 AND @pair_ok = 0, 'SELECT * FROM stop_021_rollback_pair_index_has_another_definition', 'SELECT 1');
PREPARE stop_stmt FROM @stop_stmt;
EXECUTE stop_stmt;
DEALLOCATE PREPARE stop_stmt;
SET @drop_ddl := IF(@pair_present > 0,
    'ALTER TABLE trades DROP INDEX idx_trades_symbol_trade_id, ALGORITHM=INPLACE, LOCK=NONE',
    'SELECT 1');
PREPARE drop_stmt FROM @drop_ddl;
EXECUTE drop_stmt;
DEALLOCATE PREPARE drop_stmt;
-- SHOW CREATE TABLE trades;
DELETE FROM schema_migrations WHERE migration_id = '021_trades_symbol_trade_id_unique';
