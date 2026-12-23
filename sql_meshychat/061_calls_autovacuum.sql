SET LOCAL lock_timeout = '5s';

-- Vacuum the call tables at 2 percent dead rows, not the server default of 20 percent.
--
-- Why (production, Thu 19 Nov 2026, read-only pg_stat_user_tables): skill_calls held 440,186 dead rows of
-- 2.6 million and had not been vacuumed automatically since Mon 16 Nov; at the default scale factor 0.2 it
-- needs about 520,000 before autovacuum starts. skill_call_events held 1,227,799 dead rows of 10.2 million and
-- had never been. The call-deadline sweep reads skill_calls through the partial index
-- skill_calls_deadline_sweep_idx, whose dead entries a vacuum removes; that read timed out at 20 s on every
-- run from Wed (time withheld) onwards, and message writes beside it waited on disk.
--
-- LOCKS. ALTER TABLE ... SET (storage parameter) takes SHARE UPDATE EXCLUSIVE, which is compatible with plain
-- reads and ordinary writes but conflicts with VACUUM, ANALYZE, concurrent index builds and stronger DDL on
-- the same table. So the lock can wait behind running maintenance, and a stronger lock request queued behind
-- this one can make later writers wait too. lock_timeout bounds each acquisition (5 s), not the migration as
-- a whole; both locks are held to the end of the transaction, the first one while the second is acquired.
-- VACUUM. This lowers the size-dependent part of both thresholds. It starts nothing itself: autovacuum
-- launches on its own cadence, subject to free workers, other work and cost throttling, and the reported dead
-- rows say nothing about analyze (which counts modifications since the last one). Both tables may become
-- eligible together, so plan for overlapping I/O: apply at a quiet hour, or first run a separately authorized
-- plain VACUUM (ANALYZE), one table at a time, checking its progress before the next.
-- Down: sql_meshychat/down/061_calls_autovacuum_down.sql.
--
-- ROUTE: this migration ships ALONE, through redeploy_prod_migrate.ps1 with -ExpectPending '61'.
-- redeploy_prod.ps1 applies no migration and stops at a pending one, leaving production stopped under
-- maintenance, so no code-only release may carry it (PR 665 review, 19 Nov 2026).
--
-- PRECONDITION: neither table has its own setting of either scale factor before this runs. The down script
-- RESETs both, which returns to the server default; a setting made by hand before 061 would be lost on
-- rollback, so its presence refuses the migration instead. Production, read-only on 19 Nov 2026 10:05
-- Vienna: reloptions NULL on skill_calls, skill_call_events and shared_memory.
-- The check reads the tables the ALTERs will change: the same unqualified names, resolved through the
-- search path by ::regclass as ALTER TABLE resolves them, and it runs after both tables are locked in the
-- ALTERs' own mode (SHARE UPDATE EXCLUSIVE, see LOCKS above), so no other session can set a factor between
-- the check and the ALTERs (PR 666 review, 19 Nov 2026).

LOCK TABLE skill_calls, skill_call_events IN SHARE UPDATE EXCLUSIVE MODE;

DO $$
DECLARE
    found text;
BEGIN
    SELECT string_agg(c.oid::regclass::text || '.' || o, ', ' ORDER BY c.oid::regclass::text, o) INTO found
    FROM pg_class c
    CROSS JOIN LATERAL unnest(coalesce(c.reloptions, '{}'::text[])) AS o
    WHERE c.oid IN ('skill_calls'::regclass, 'skill_call_events'::regclass)
      AND split_part(o, '=', 1) IN ('autovacuum_vacuum_scale_factor', 'autovacuum_analyze_scale_factor');
    IF found IS NOT NULL THEN
        RAISE EXCEPTION '061 refused: a scale factor is already set by hand (%); its rollback would lose it', found;
    END IF;
END $$;

ALTER TABLE skill_calls SET (autovacuum_vacuum_scale_factor = 0.02, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE skill_call_events SET (autovacuum_vacuum_scale_factor = 0.02, autovacuum_analyze_scale_factor = 0.02);
