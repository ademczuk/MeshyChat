-- DOWN for sql_meshychat/066. `sqlmigrate.py --rollback-to meshychat:65` runs it. WHAT IS LOST: nothing but the
-- index. The unread queries go back to skill_calls_caller_created_idx and its filter on every call in the window.
-- The drop takes a short ACCESS EXCLUSIVE lock on skill_calls; the 5 s lock_timeout stops it rather than queueing
-- the table's writers behind it.
SET LOCAL lock_timeout = '5s';

DROP INDEX IF EXISTS skill_calls_mesh_reads_idx;

DELETE FROM meshychat_migrations WHERE version = 66;
