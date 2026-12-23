-- DOWN for sql_meshychat/063. `sqlmigrate.py --rollback-to meshychat:62` runs it (the rollback gate,
-- apps/core/rollback.py), in one transaction with its ledger row. It gives back what 063 found, read from the record
-- 063 left in the comment of 062's index: nothing when the old index was absent (production), or the old index,
-- rebuilt with the options it had (the same text PostgreSQL stored), and then it removes the record.
-- THE REBUILD IS A PLAIN CREATE INDEX, not CONCURRENTLY, so that it is one transaction with the record and the ledger
-- row. Writes to shared_memory wait until it commits (on production's size an estimate of 10 to 25 minutes, not
-- measured). Reads go on, and the prefix search keeps its own index throughout. Where writes must not wait, build the
-- old index by hand first, CONCURRENTLY, under a reviewed plan; this file then stops at the index that is there, and
-- that plan must also settle 063's record and ledger row.
-- WHAT COMES BACK: the old index, when 063 dropped one. WHAT IS LOST: nothing. Without 063's record it refuses rather
-- than guess, and so it does when the recorded options are not ones it can put back.
-- THE RECORD IS READ TWICE (Codex on #702). The first reading decides the build. The second comes after an ALTER INDEX
-- on 062's index that sets the pending-list limit it already has: it changes nothing and takes that index's ACCESS
-- EXCLUSIVE lock, which every COMMENT ON INDEX must wait for. A record that changed in between refuses everything, the
-- build included. That lock is taken last, so no reader of shared_memory is held for the time of the build.
SET LOCAL lock_timeout = '5s';

DO $$
DECLARE
    sch constant text := 'public';
    tbl constant text := 'shared_memory';
    old_name constant text := 'idx_shared_memory_value_trgm';
    new_name constant text := 'idx_shared_memory_value_trgm_p8k';
    new_oid oid := to_regclass(format('%I.%I', sch, new_name));
    note text;
    found text;
    options text;
    new_options text[];
    new_limit text;
    again text;
BEGIN
    IF new_oid IS NULL THEN
        RAISE EXCEPTION 'down/063 refused: % is not there, and it carries the record of what 063 found', new_name;
    END IF;
    note := obj_description(new_oid, 'pg_class');
    found := substring(note FROM '^063 found ' || old_name || ': (absent|present options=.+)$');
    IF found IS NULL THEN
        RAISE EXCEPTION 'down/063 refused: % carries no record of what 063 found (comment: %)',
            new_name, coalesce(note, 'none');
    END IF;
    IF found <> 'absent' THEN
        options := substr(found, length('present options=') + 1);
        IF options <> 'unset' AND options !~
           '^(fastupdate|gin_pending_list_limit)=[a-z0-9]+(,(fastupdate|gin_pending_list_limit)=[a-z0-9]+)*$' THEN
            RAISE EXCEPTION 'down/063 refused: the recorded options can not be put back (%)', options;
        END IF;
        EXECUTE format('CREATE INDEX %I ON %I.%I USING GIN (meshychat_jsonb_values_text(value) gin_trgm_ops)',
                       old_name, sch, tbl)
                || CASE WHEN options = 'unset' THEN ''
                        ELSE ' WITH (' || regexp_replace(options, '=([a-z0-9]+)', '=''\1''', 'g') || ')' END;
    END IF;
    SELECT c.reloptions INTO new_options FROM pg_class c WHERE c.oid = new_oid FOR UPDATE;
    SELECT substr(o, length('gin_pending_list_limit=') + 1) INTO new_limit
      FROM unnest(coalesce(new_options, '{}'::text[])) AS o
     WHERE o LIKE 'gin\_pending\_list\_limit=%';
    IF new_limit IS NULL THEN                                 -- the lock; neither form changes an option
        EXECUTE format('ALTER INDEX %I.%I RESET (gin_pending_list_limit)', sch, new_name);
    ELSE
        EXECUTE format('ALTER INDEX %I.%I SET (gin_pending_list_limit = %L)', sch, new_name, new_limit);
    END IF;
    again := obj_description(new_oid, 'pg_class');
    IF again IS DISTINCT FROM note THEN
        RAISE EXCEPTION 'down/063 refused: the record changed while this ran (% -> %)', note, coalesce(again, 'none');
    END IF;
    EXECUTE format('COMMENT ON INDEX %I.%I IS NULL', sch, new_name);
END $$;

DELETE FROM meshychat_migrations WHERE version = 63;
