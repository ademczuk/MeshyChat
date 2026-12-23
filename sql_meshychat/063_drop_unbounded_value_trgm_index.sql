SET LOCAL lock_timeout = '5s';

-- Drop the unbounded trigram index on shared_memory; 062's prefix index replaces it.
--
-- WHY. Every write to shared_memory pays every index on it. idx_shared_memory_value_trgm (sql/106, renamed by 046)
-- indexes ALL the text of a value, so one 65 KB value still adds the trigrams of 65,000 characters to its pending list.
-- 062 added idx_shared_memory_value_trgm_p8k on the first 8,000 characters, and the dashboard search reads only that
-- expression (apps/dashboard/queries.py), so nothing reads the old index any more. This file drops it, so that a new
-- database, a restore and a test database end where production is.
--
-- PRODUCTION HAS NO OLD INDEX ALREADY. It was dropped there by hand on 3 Dec 2026, after a memory fault damaged its
-- pages. On such a database this file drops nothing and records that it found none.
-- A LIMIT THAT FOLLOWS, on such a database only: 046 and down/046 rename a column OF the old index, so a rollback
-- below 46 stops at down/046 on a missing relation. down/063 gives back what 063 found, which there is nothing. That
-- has been so since the hand drop, with or without this file; before such a rollback, build the old index by hand.
--
-- ONE TRANSACTION WITH ITS LEDGER ROW, and a plain DROP INDEX, not CONCURRENTLY (the redesign after Codex's review of
-- #683). A file outside a transaction can stop between its statement and its ledger row, and it may hold only one
-- statement, so it could not look at 062's index first. Here the check, the record, the drop and the ledger row commit
-- together or not at all. THE COST: it takes an ACCESS EXCLUSIVE lock on shared_memory until the commit, and it takes
-- it FIRST, also where there is no old index to drop: every other statement locks the table before its indexes, and a
-- file that locked 062's index first could deadlock with one that already holds the table (txxxx's review of #683).
-- The work under the lock is quick, but the lock waits for every statement that is running on the table, and
-- everything else on the table waits behind it. lock_timeout = 5 s bounds that: if a lock isn't free within 5 s, the
-- file fails, nothing changes, and it can be run again. A migrating deploy runs it with the server stopped.
--
-- THE CHECK BEFORE THE DROP. 062's index must be there and usable, or this file refuses and the old index stays:
-- idx_shared_memory_value_trgm_p8k is on public.shared_memory, is a GIN index on exactly
-- left(meshychat_jsonb_values_text(value), 8000) with gin_trgm_ops, has no WHERE, and is valid, ready and live. So this
-- file may be pending together with 062: a 062 build that fails stops the pass before this file, and an INVALID index
-- of that name left by an earlier attempt stops 062 and would be refused here too.
-- The old index is dropped only if it is the one sql/106 makes (GIN, meshychat_jsonb_values_text(value), gin_trgm_ops,
-- no WHERE) and carries no option but fastupdate and gin_pending_list_limit: down/063 can rebuild only that. Anything
-- else of that name is refused, not dropped. Whether the old index is valid makes no difference: an invalid one is
-- dropped too, and down/063 gives back a valid one.
--
-- WHAT IT FOUND IS RECORDED, as 065 does, so that down/063 gives back exactly that. The record is the COMMENT of 062's
-- index: "063 found idx_shared_memory_value_trgm: absent", or "063 found idx_shared_memory_value_trgm: present
-- options=<its options, or unset>". Production's old index carried gin_pending_list_limit=512, set by hand on
-- 24 Nov 2026; a database built from these files has none. 062 sets no comment; if its index has one, this file
-- refuses rather than overwrite it.
-- READ UNDER LOCKS (Codex on #702). The old index's options are read with its pg_class row locked FOR UPDATE. The
-- comment is read after an ALTER INDEX on 062's index that sets the pending-list limit it already has: it changes
-- nothing, and it takes that index's ACCESS EXCLUSIVE lock, which every COMMENT ON INDEX must wait for.
-- Down: down/063.
DO $$
DECLARE
    sch constant text := 'public';
    tbl constant text := 'shared_memory';
    old_name constant text := 'idx_shared_memory_value_trgm';
    new_name constant text := 'idx_shared_memory_value_trgm_p8k';
    tbl_oid oid := to_regclass(format('%I.%I', sch, tbl));
    new_oid oid := to_regclass(format('%I.%I', sch, new_name));
    old_oid oid := to_regclass(format('%I.%I', sch, old_name));
    as_expected boolean;
    new_options text[];
    new_limit text;
    old_options text[];
    found text;
BEGIN
    IF tbl_oid IS NULL THEN
        RAISE EXCEPTION '063 refused: %.% is not there', sch, tbl;
    END IF;
    SELECT i.indrelid = tbl_oid AND i.indisvalid AND i.indisready AND i.indislive AND i.indpred IS NULL
           AND i.indnkeyatts = 1 AND am.amname = 'gin' AND oc.opcname = 'gin_trgm_ops'
           AND replace(replace(lower(pg_get_indexdef(i.indexrelid, 1, false)), '"', ''), ' ', '')
               ~ '^left\((public\.)?meshychat_jsonb_values_text\(value\),8000\)$'
      INTO as_expected
      FROM pg_index i
      JOIN pg_class c ON c.oid = i.indexrelid
      JOIN pg_am am ON am.oid = c.relam
      JOIN pg_opclass oc ON oc.oid = i.indclass[0]
     WHERE i.indexrelid = new_oid;
    IF as_expected IS NOT TRUE THEN
        RAISE EXCEPTION '063 refused: % is missing, not usable, or not the index 062 makes; % stays', new_name, old_name;
    END IF;
    EXECUTE format('LOCK TABLE %I.%I IN ACCESS EXCLUSIVE MODE', sch, tbl);   -- the table before any of its indexes
    SELECT c.reloptions INTO new_options FROM pg_class c WHERE c.oid = new_oid FOR UPDATE;
    SELECT substr(o, length('gin_pending_list_limit=') + 1) INTO new_limit
      FROM unnest(coalesce(new_options, '{}'::text[])) AS o
     WHERE o LIKE 'gin\_pending\_list\_limit=%';
    IF new_limit IS NULL THEN                                 -- the lock first; neither form changes an option
        EXECUTE format('ALTER INDEX %I.%I RESET (gin_pending_list_limit)', sch, new_name);
    ELSE
        EXECUTE format('ALTER INDEX %I.%I SET (gin_pending_list_limit = %L)', sch, new_name, new_limit);
    END IF;
    IF obj_description(new_oid, 'pg_class') IS NOT NULL THEN
        RAISE EXCEPTION '063 refused: % already has a comment, where 063 records what it found', new_name;
    END IF;
    IF old_oid IS NULL THEN
        found := 'absent';
    ELSE
        SELECT c.reloptions INTO old_options FROM pg_class c WHERE c.oid = old_oid FOR UPDATE;
        SELECT i.indrelid = tbl_oid AND i.indpred IS NULL AND i.indnkeyatts = 1 AND am.amname = 'gin'
               AND oc.opcname = 'gin_trgm_ops'
               AND replace(replace(lower(pg_get_indexdef(i.indexrelid, 1, false)), '"', ''), ' ', '')
                   ~ '^(public\.)?meshychat_jsonb_values_text\(value\)$'
          INTO as_expected
          FROM pg_index i
          JOIN pg_class c ON c.oid = i.indexrelid
          JOIN pg_am am ON am.oid = c.relam
          JOIN pg_opclass oc ON oc.oid = i.indclass[0]
         WHERE i.indexrelid = old_oid;
        IF as_expected IS NOT TRUE THEN
            RAISE EXCEPTION '063 refused: % is not the index sql/106 makes, so down/063 could not rebuild it', old_name;
        END IF;
        IF EXISTS (SELECT 1 FROM unnest(coalesce(old_options, '{}'::text[])) AS o
                    WHERE o !~ '^(fastupdate|gin_pending_list_limit)=[a-z0-9]+$') THEN
            RAISE EXCEPTION '063 refused: % has an option down/063 could not put back (%)', old_name, old_options;
        END IF;
        found := 'present options=' || coalesce(nullif(array_to_string(old_options, ','), ''), 'unset');
        EXECUTE format('DROP INDEX %I.%I', sch, old_name);
    END IF;
    EXECUTE format('COMMENT ON INDEX %I.%I IS %L', sch, new_name, '063 found ' || old_name || ': ' || found);
END $$;
