-- Stored-procedure fixtures for list_procedures / call_procedure. Piped by setup.sh after
-- setup.sql (which sets @client_host). Re-runnable, so a server prepared before these
-- existed can be upgraded with:
--   SAKILA_MCP_TEST_CLIENT_HOST=127.0.0.1 SAKILA_MCP_TEST_PROCEDURES_ONLY=1 \
--     tests/integration/setup.sh -u root -p
-- All procedures are SQL SECURITY DEFINER (the default), like most real ones: the body
-- runs with the privileges of the admin account that ran this file.

USE sakila_mcp_test;

DROP PROCEDURE IF EXISTS proc_customer_orders;
DROP PROCEDURE IF EXISTS proc_double;
DROP PROCEDURE IF EXISTS proc_typed_out;
DROP PROCEDURE IF EXISTS proc_many_rows;
DROP PROCEDURE IF EXISTS proc_many_sets;
DROP PROCEDURE IF EXISTS proc_sleep;
DROP PROCEDURE IF EXISTS proc_signal;
DROP PROCEDURE IF EXISTS proc_reads_other;
DROP PROCEDURE IF EXISTS proc_declared_writer;
DROP PROCEDURE IF EXISTS proc_hidden_writer;
DROP PROCEDURE IF EXISTS proc_temp_table;
DROP PROCEDURE IF EXISTS proc_tx_escape;
DROP PROCEDURE IF EXISTS proc_session_escape;
DROP PROCEDURE IF EXISTS proc_begin_read_write;

-- Rows the write fixtures below would leave behind if a guard failed.
DELETE FROM write_probe WHERE id >= 900;

DELIMITER //

-- Two result sets and an OUT parameter. Customer 1 has two orders (paid, shipped).
CREATE PROCEDURE proc_customer_orders(IN cid INT UNSIGNED, OUT total INT)
  READS SQL DATA
  COMMENT 'Customer row, order count per status, total orders'
BEGIN
  SELECT id, email FROM customer WHERE id = cid;
  SELECT status, COUNT(*) AS n FROM orders WHERE customer_id = cid GROUP BY status ORDER BY status;
  SELECT COUNT(*) INTO total FROM orders WHERE customer_id = cid;
END//

-- INOUT, no result set, no declared data access (so it reports CONTAINS SQL).
CREATE PROCEDURE proc_double(INOUT x INT)
BEGIN
  SET x = x * 2;
END//

-- OUT values of several types: they come back through user variables.
CREATE PROCEDURE proc_typed_out(
  OUT amount DECIMAL(10,2), OUT at DATETIME, OUT label VARCHAR(20), OUT doc JSON, OUT missing INT
)
  NO SQL
BEGIN
  SET amount = 12.50, at = '2026-01-02 03:04:05', label = 'héllo',
      doc = JSON_OBJECT('a', 1), missing = NULL;
END//

-- First result set has 1000 rows (more than any test's max_rows); a second one and an
-- OUT value follow it.
CREATE PROCEDURE proc_many_rows(OUT total INT)
  READS SQL DATA
BEGIN
  SELECT n FROM numbers ORDER BY n;
  SELECT 'after' AS marker;
  SET total = 1000;
END//

-- More result sets than call_procedure returns.
CREATE PROCEDURE proc_many_sets(IN sets INT)
  NO SQL
BEGIN
  DECLARE i INT DEFAULT 1;
  WHILE i <= sets DO
    SELECT i AS set_number;
    SET i = i + 1;
  END WHILE;
END//

-- max_execution_time does not apply here: only the client-side deadline bounds it.
CREATE PROCEDURE proc_sleep(IN seconds INT)
  NO SQL
BEGIN
  SELECT SLEEP(seconds) AS slept;
END//

CREATE PROCEDURE proc_signal()
  NO SQL
BEGIN
  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'customer not found';
END//

-- Definer rights: reads a schema the tests leave out of the database allowlist.
CREATE PROCEDURE proc_reads_other()
  READS SQL DATA
BEGIN
  SELECT val FROM sakila_mcp_other.secret WHERE id = 1;
END//

-- Declared writer: refused from the catalog, never called.
CREATE PROCEDURE proc_declared_writer()
  MODIFIES SQL DATA
BEGIN
  INSERT INTO write_probe (id) VALUES (901);
END//

-- Writes without declaring it: the read-only transaction stops it (1792).
CREATE PROCEDURE proc_hidden_writer()
BEGIN
  INSERT INTO write_probe (id) VALUES (902);
END//

-- CREATE TEMPORARY TABLE is refused in a read-only transaction (1792).
CREATE PROCEDURE proc_temp_table()
BEGIN
  CREATE TEMPORARY TABLE tmp_fixture (a INT);
  DROP TEMPORARY TABLE tmp_fixture;
END//

-- Both of these write when called bare in a READ ONLY session. Inside an explicit
-- START TRANSACTION READ ONLY they fail (1568 and 1792).
CREATE PROCEDURE proc_tx_escape()
BEGIN
  SET TRANSACTION READ WRITE;
  INSERT INTO write_probe (id) VALUES (903);
END//

CREATE PROCEDURE proc_session_escape()
BEGIN
  SET SESSION TRANSACTION READ WRITE;
  INSERT INTO write_probe (id) VALUES (904);
END//

-- Not defended, by design: a body that starts its own read-write transaction commits
-- ours and writes. REPLACE keeps the fixture re-runnable.
CREATE PROCEDURE proc_begin_read_write()
BEGIN
  START TRANSACTION READ WRITE;
  REPLACE INTO write_probe (id) VALUES (906);
  COMMIT;
END//

DELIMITER ;

SET @acct = CONCAT('''sakila_mcp_test''', '@', QUOTE(@client_host));
SET @stmt = CONCAT('GRANT EXECUTE ON sakila_mcp_test.* TO ', @acct);
PREPARE stmt FROM @stmt; EXECUTE stmt;
DEALLOCATE PREPARE stmt;

SELECT routine_name, sql_data_access FROM information_schema.routines
  WHERE routine_schema = 'sakila_mcp_test' AND routine_name LIKE 'proc\_%' ORDER BY routine_name;
