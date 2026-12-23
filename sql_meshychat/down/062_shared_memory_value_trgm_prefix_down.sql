-- DOWN for sql_meshychat/062. `sqlmigrate.py --rollback-to meshychat:61` runs it (the rollback gate,
-- apps/core/rollback.py). The dashboard search must be on the old expression FIRST (apps/dashboard/queries.py
-- before the change): with this index gone the prefix expression matches no index and the search reads the table.
-- WHAT COMES BACK: nothing; 062 never dropped idx_shared_memory_value_trgm. WHAT IS LOST: nothing but the index.
DROP INDEX IF EXISTS idx_shared_memory_value_trgm_p8k;
DELETE FROM meshychat_migrations WHERE version = 62;
