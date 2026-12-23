-- DOWN for sql_meshychat/065. `sqlmigrate.py --rollback-to meshychat:64` runs it. It gives the index back the
-- pending-list limit 065 found, read from the record 065 left in the index's comment: RESET when it was unset (the
-- server default, 4 MB), the same value when one was set (production's 512, set by hand before 065), and then it
-- removes the comment. WHAT IS LOST: nothing. A change made by hand to the option after 065 is overwritten: check
-- pg_class.reloptions first. Without 065's record on an existing index it refuses rather than guess. The value goes
-- back as the text 065 recorded. The first ALTER INDEX takes the index's ACCESS EXCLUSIVE lock BEFORE the record is
-- read, so no COMMENT ON INDEX can change it between the read and the restore (Codex on #702); a refusal rolls that
-- first ALTER back with everything else.
SET LOCAL lock_timeout = '5s';

DO $$
DECLARE
    note text;
    found_limit text;
BEGIN
    IF to_regclass('mesh_ctx_lexical_terms') IS NULL THEN
        RETURN;
    END IF;
    ALTER INDEX mesh_ctx_lexical_terms RESET (gin_pending_list_limit);      -- the lock first; the value follows
    note := obj_description('mesh_ctx_lexical_terms'::regclass, 'pg_class');
    found_limit := substring(note FROM '^065 found gin_pending_list_limit=(.+)$');
    IF found_limit IS NULL THEN
        RAISE EXCEPTION 'down/065 refused: mesh_ctx_lexical_terms carries no record of what 065 found (comment: %)',
            coalesce(note, 'none');
    END IF;
    IF found_limit <> 'unset' THEN
        EXECUTE format('ALTER INDEX mesh_ctx_lexical_terms SET (gin_pending_list_limit = %L)', found_limit);
    END IF;
    COMMENT ON INDEX mesh_ctx_lexical_terms IS NULL;
END $$;

DELETE FROM meshychat_migrations WHERE version = 65;
