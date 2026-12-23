-- DOWN for sql_meshychat/061. `sqlmigrate.py --rollback-to meshychat:60` runs it.
-- Returns both call tables to the server's autovacuum defaults. No data changes. That is the state before 061
-- because 061 refuses to run over a scale factor already set on either table (its precondition block).
-- RESET returns to the server's defaults as they are at rollback time, and it also removes any change made by
-- hand to these two options after 061: check for one (pg_class.reloptions) and reconcile it before running this.

SET LOCAL lock_timeout = '5s';

ALTER TABLE skill_calls RESET (autovacuum_vacuum_scale_factor, autovacuum_analyze_scale_factor);
ALTER TABLE skill_call_events RESET (autovacuum_vacuum_scale_factor, autovacuum_analyze_scale_factor);
