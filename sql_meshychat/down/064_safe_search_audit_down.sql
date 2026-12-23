-- DOWN for sql_meshychat/064. `sqlmigrate.py --rollback-to meshychat:63` runs it. It drops the safe-search audit.
SET LOCAL lock_timeout = '5s';

DROP TABLE IF EXISTS safe_search_audit;

DELETE FROM meshychat_migrations WHERE version = 64;
