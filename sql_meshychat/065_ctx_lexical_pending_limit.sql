SET LOCAL lock_timeout = '5s';

-- The transcript-context lexical index's pending list is capped at 512 kB (Bxxxxx, a recorded decision(A), 1 Dec 2026).
--
-- WHY. mesh_ctx_lexical_terms (048) is a GIN index on lexemes with fastupdate on and the server's 4 MB pending-list
-- limit. When the list passes 4 MB, the INSERT that passes it merges the whole list into the index inside its own
-- statement. On production (a 2 GB index, 128 MB of shared_buffers) that merge ran past the ctx job's 30 s statement
-- bound: from 29 Nov to 1 Dec 2026, all 11 ctx_embed_catch_up failures with a recorded time ended on a statement-timeout
-- cancel of "INSERT INTO mesh_ctx_lexical (...)" (ctxjob.py's S6 write), 54 such cancels in all (database log, read with
-- a masked filter). The 512 kB cap makes each merge about 8 times smaller. 062 uses the same cap on shared_memory's
-- trigram index for the same reason.
--
-- ALREADY LIVE BY HAND. Production got ALTER INDEX mesh_ctx_lexical_terms SET (gin_pending_list_limit = 512) at
-- 16:24:50 UTC on 1 Dec 2026, under the same approval. This file makes a rebuild, a restore or a new database carry it.
-- It changes only the index's options and comment, so nothing is rebuilt.
--
-- WHAT IT FOUND IS RECORDED, so the down file gives back exactly that (Codex on #702: a plain RESET would roll
-- production back to the 4 MB that caused the timeouts). The record is the index's COMMENT,
-- "065 found gin_pending_list_limit=<value or unset>": it lives with the index, in the same transaction as the change,
-- and the rollback gate's catalog check reads comments. 048 sets no comment; if the index has one, 065 refuses rather
-- than overwrite it. A database without the index (no 048) is left alone, with nothing recorded. The value is recorded
-- as PostgreSQL stored it, and down/065 sets it back as that same text.
-- READ UNDER LOCKS (Codex on #702): the option is read with its pg_class row locked FOR UPDATE, so no other session can
-- change it until this commits (an ALTER INDEX that got in first makes one of the two fail on a deadlock, never both
-- succeed). The comment is read after this file's ALTER INDEX holds the index's ACCESS EXCLUSIVE lock, which every
-- COMMENT ON INDEX must wait for.
-- Down: down/065.
DO $$
DECLARE
    found_options text[];
    found_limit text;
BEGIN
    IF to_regclass('mesh_ctx_lexical_terms') IS NULL THEN
        RETURN;
    END IF;
    SELECT c.reloptions INTO found_options FROM pg_class c
    WHERE c.oid = 'mesh_ctx_lexical_terms'::regclass FOR UPDATE;
    SELECT substr(o, length('gin_pending_list_limit=') + 1) INTO found_limit
    FROM unnest(coalesce(found_options, '{}'::text[])) AS o
    WHERE o LIKE 'gin\_pending\_list\_limit=%';
    ALTER INDEX mesh_ctx_lexical_terms SET (gin_pending_list_limit = 512);
    IF obj_description('mesh_ctx_lexical_terms'::regclass, 'pg_class') IS NOT NULL THEN
        RAISE EXCEPTION '065 refused: mesh_ctx_lexical_terms already has a comment, where 065 records what it found';
    END IF;
    EXECUTE format('COMMENT ON INDEX mesh_ctx_lexical_terms IS %L',
                   '065 found gin_pending_list_limit=' || coalesce(found_limit, 'unset'));
END $$;
