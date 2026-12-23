"""sql_meshychat/063: the unbounded trigram index on shared_memory goes; 062's prefix index stays.

The file tests read the migration and its down file. The database tests send both as the runner sends them (one string,
in one transaction) to a session-local table that carries two indexes built like sql/106's and 062's, and read the
catalog back. 063 refuses unless 062's index is usable, records what it found in that index's comment and drops the old
index; down/063 gives back exactly what was found: nothing when the old index was absent (production, where it was
dropped by hand on 3 Dec 2026), or the old index with the options it had. tests/test_rollback_gate.py holds the REAL
runner's round trip on a new database (everything below 063, then 063, then down/063, catalog compared).

NOT HELD HERE: an INVALID index of 062's name is only reached when the test role may write pg_index (skipped
otherwise), and the down file's second reading of the record (a comment changed by another session during the build)
is checked in the file text only."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DSN = os.environ.get("MESHY_TEST_DSN",
                     "postgresql://meshychat_owner:change-me@127.0.0.1:5434/meshy_django")

UP = ROOT / "sql_meshychat" / "063_drop_unbounded_value_trgm_index.sql"
DOWN = ROOT / "sql_meshychat" / "down" / "063_drop_unbounded_value_trgm_index_down.sql"
OLD = "idx_shared_memory_value_trgm"
NEW = "idx_shared_memory_value_trgm_p8k"
LEDGER_LINE = "DELETE FROM meshychat_migrations WHERE version = 63;"
T_TABLE, T_OLD, T_NEW = "sm063", "idx_sm063_value_trgm", "idx_sm063_value_trgm_p8k"
RECORD = f"063 found {T_OLD}: "
OLD_SQL = f"CREATE INDEX {T_OLD} ON {T_TABLE} USING GIN (meshychat_jsonb_values_text(value) gin_trgm_ops)"
NEW_SQL = (f"CREATE INDEX {T_NEW} ON {T_TABLE} USING GIN (left(meshychat_jsonb_values_text(value), 8000) gin_trgm_ops) "
           "WITH (gin_pending_list_limit = 512)")


def _code(path: Path) -> str:
    """The file without its comment lines."""
    return "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                     if line.strip() and not line.lstrip().startswith("--"))


# ---------------------------------------------------------------- 1. no database
def test_the_migration_is_one_transaction_that_checks_records_and_then_drops():
    from apps.core import migrationscript

    code = _code(UP)
    assert migrationscript.script_plan(UP.read_bytes())[1] is False, "063 runs in one transaction with its ledger row"
    assert code.startswith("SET LOCAL lock_timeout = '5s';")
    assert "CONCURRENTLY" not in code.upper() and "REINDEX" not in code.upper()
    drop = "EXECUTE format('DROP INDEX %I.%I', sch, old_name);"
    assert code.count("DROP INDEX") == 1 and drop in code, "063 drops one index, the old one, by its name"
    assert code.index("i.indisvalid AND i.indisready AND i.indislive") < code.index(drop), (
        "063 must look at 062's index before it drops the old one")
    table_lock = "EXECUTE format('LOCK TABLE %I.%I IN ACCESS EXCLUSIVE MODE', sch, tbl);"
    assert code.index("i.indisvalid AND i.indisready AND i.indislive") < code.index(table_lock) < code.index("ALTER INDEX %I.%I"), (
        "063 must lock the table before 062's index, as every other statement does, and only after its check passed")
    assert code.index("ALTER INDEX %I.%I") < code.index("obj_description(new_oid") < code.index(drop), (
        "063 must hold the lock on 062's index before it reads the comment, and read the comment before the drop")
    assert code.index("WHERE c.oid = old_oid FOR UPDATE") < code.index(drop), (
        "063 must read the old index's options with its pg_class row locked")
    assert "already has a comment" in code, "063 must refuse rather than overwrite a comment"
    assert code.index(drop) < code.index("EXECUTE format('COMMENT ON INDEX %I.%I IS %L'")


def test_the_two_names_are_the_ones_the_chain_makes():
    made_062 = (ROOT / "sql_meshychat" / "062_shared_memory_value_trgm_prefix.sql").read_text(encoding="utf-8")
    assert f"CREATE INDEX CONCURRENTLY {NEW}\n" in made_062, "063 checks an index 062 does not create"
    assert "COMMENT ON INDEX" not in made_062.upper(), "063 keeps its record in the comment 062 leaves empty"
    made_106 = (ROOT / "sql" / "106_shared_memory_value_trgm_index.sql").read_text(encoding="utf-8")
    assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {OLD}\n" in made_106, "063 drops an index sql/106 does not create"
    for path in (UP, DOWN):
        code = _code(path)
        assert f"old_name constant text := '{OLD}';" in code and f"new_name constant text := '{NEW}';" in code, path.name
        assert "sch constant text := 'public';" in code and "tbl constant text := 'shared_memory';" in code, path.name


def test_the_down_file_gives_back_what_063_found_and_removes_only_its_own_row():
    from apps.core import migrationscript

    code = _code(DOWN)
    assert migrationscript.script_plan(DOWN.read_bytes())[1] is False, "down/063 runs in one transaction with its ledger row"
    assert code.startswith("SET LOCAL lock_timeout = '5s';")
    assert "CONCURRENTLY" not in code.upper()
    assert "'^063 found ' || old_name || ': (absent|present options=.+)$'" in code
    build = "EXECUTE format('CREATE INDEX %I ON %I.%I USING GIN (meshychat_jsonb_values_text(value) gin_trgm_ops)'"
    assert code.count("CREATE INDEX") == 1 and build in code
    assert code.index(build) < code.index("ALTER INDEX %I.%I") < code.index("again := obj_description("), (
        "down/063 takes the lock on 062's index after the build, and reads the record again under it")
    assert "IF again IS DISTINCT FROM note THEN" in code
    assert "EXECUTE format('COMMENT ON INDEX %I.%I IS NULL', sch, new_name);" in code
    assert code.rstrip().endswith(LEDGER_LINE) and code.count("meshychat_migrations") == 1


# ---------------------------------------------------------------- 2. a session-local table
def _run(conn, path: Path) -> None:
    """The file as the runner sends it (one string, in one transaction), pointed at the session-local table and its
    indexes, without the ledger line (the session has no ledger of its own)."""
    text = path.read_text(encoding="utf-8")
    assert text.count("'public'") == 1 and "shared_memory" in text, "CONTROL: the two replacements below still find their text"
    text = text.replace(LEDGER_LINE, "").replace("'public'", "'pg_temp'").replace("shared_memory", T_TABLE)
    with conn.transaction():
        conn.execute(text)


def _index(conn, name: str):
    """(options, comment, valid, definition) of a session-local index, or None when it is not there."""
    row = conn.execute(
        "SELECT c.reloptions, obj_description(c.oid, 'pg_class'), i.indisvalid, pg_get_indexdef(c.oid) "
        "FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid WHERE c.oid = to_regclass(%s)",
        (f"pg_temp.{name}",)).fetchone()
    return tuple(row) if row else None


def _both(conn):
    return _index(conn, T_OLD), _index(conn, T_NEW)


@pytest.fixture()
def sm():
    with psycopg.connect(DSN, connect_timeout=5) as c:
        c.autocommit = True
        c.execute(f"CREATE TEMP TABLE {T_TABLE} (value jsonb NOT NULL)")
        c.execute(OLD_SQL)
        c.execute(NEW_SQL)
        yield c
        c.execute(f"DROP TABLE IF EXISTS pg_temp.{T_TABLE}")


def test_up_drops_the_old_index_and_down_builds_it_again(sm):
    before_old, before_new = _both(sm)
    assert before_old[:3] == (None, None, True) and before_new[:3] == (["gin_pending_list_limit=512"], None, True), (
        "CONTROL: both indexes are there as the chain makes them", before_old, before_new)
    _run(sm, UP)
    old, new = _both(sm)
    assert old is None, "063 drops the old index"
    assert new == (["gin_pending_list_limit=512"], RECORD + "present options=unset", True, before_new[3])
    _run(sm, DOWN)
    assert _both(sm) == (before_old, before_new), "down/063 gives back the old index and removes its record"


@pytest.mark.parametrize("by_hand", ["gin_pending_list_limit = 512", "gin_pending_list_limit = '0256'",
                                     "fastupdate = off, gin_pending_list_limit = 256"])
def test_options_set_by_hand_on_the_old_index_come_back_on_rollback(sm, by_hand):
    """Production's old index carried gin_pending_list_limit=512, set by hand on 24 Nov 2026. The options come back as
    the text PostgreSQL stored, whatever their spelling."""
    sm.execute(f"ALTER INDEX pg_temp.{T_OLD} SET ({by_hand})")
    before_old, before_new = _both(sm)
    stored = before_old[0]
    assert stored, "CONTROL: the option was stored"
    _run(sm, UP)
    old, new = _both(sm)
    assert old is None and new[1] == RECORD + "present options=" + ",".join(stored)
    _run(sm, DOWN)
    assert _both(sm) == (before_old, before_new)


def test_a_database_without_the_old_index_records_that_and_down_builds_nothing(sm):
    """Production on 5 Dec 2026: the old index was dropped by hand two days before."""
    sm.execute(f"DROP INDEX pg_temp.{T_OLD}")
    before = _both(sm)
    _run(sm, UP)
    old, new = _both(sm)
    assert old is None and new[1] == RECORD + "absent"
    _run(sm, DOWN)
    assert _both(sm) == before, "nothing was found, so nothing comes back"


def _refused(sm, path: Path, match: str, error=psycopg.errors.RaiseException) -> None:
    before = _both(sm)
    with pytest.raises(error, match=match):
        _run(sm, path)
    assert _both(sm) == before, "a refusal changes nothing"


def test_without_062s_index_063_refuses_and_the_old_index_stays(sm):
    sm.execute(f"DROP INDEX pg_temp.{T_NEW}")
    _refused(sm, UP, "is missing, not usable, or not the index 062 makes")
    assert _index(sm, T_OLD) is not None


@pytest.mark.parametrize("other", [
    f"CREATE INDEX {T_NEW} ON {T_TABLE} USING GIN (left(meshychat_jsonb_values_text(value), 4000) gin_trgm_ops)",
    f"CREATE INDEX {T_NEW} ON {T_TABLE} USING GIN (meshychat_jsonb_values_text(value) gin_trgm_ops)",
    f"CREATE INDEX {T_NEW} ON {T_TABLE} USING GIN (left(meshychat_jsonb_values_text(value), 8000) gin_trgm_ops) "
    "WHERE value IS NOT NULL",
    f"CREATE INDEX {T_NEW} ON {T_TABLE} (left(meshychat_jsonb_values_text(value), 8000))",
], ids=["4000 characters", "the whole value", "a partial index", "a btree"])
def test_an_index_of_062s_name_that_is_not_062s_index_is_refused(sm, other):
    sm.execute(f"DROP INDEX pg_temp.{T_NEW}")
    sm.execute(other)
    _refused(sm, UP, "is missing, not usable, or not the index 062 makes")
    assert _index(sm, T_OLD) is not None


def test_an_invalid_index_of_062s_name_is_refused(sm):
    """An interrupted CREATE INDEX CONCURRENTLY leaves one. A temporary table can't get one that way (the build takes
    the plain path there), so the flag is written directly, which needs a role that may write the catalog."""
    try:
        sm.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(%s)", (f"pg_temp.{T_NEW}",))
    except psycopg.Error as exc:
        pytest.skip(f"this role may not write pg_index: {type(exc).__name__}: {exc}")
    assert _index(sm, T_NEW)[2] is False, "CONTROL: the index reads as invalid"
    _refused(sm, UP, "is missing, not usable, or not the index 062 makes")
    assert _index(sm, T_OLD) is not None


def test_a_comment_on_062s_index_refuses_063_and_keeps_everything(sm):
    sm.execute(f"COMMENT ON INDEX pg_temp.{T_NEW} IS 'someone else''s note'")
    _refused(sm, UP, "already has a comment")
    assert _index(sm, T_NEW)[1] == "someone else's note" and _index(sm, T_OLD) is not None


@pytest.mark.parametrize("other", [
    f"CREATE INDEX {T_OLD} ON {T_TABLE} USING GIN (left(meshychat_jsonb_values_text(value), 100) gin_trgm_ops)",
    f"CREATE INDEX {T_OLD} ON {T_TABLE} USING GIN (meshychat_jsonb_values_text(value) gin_trgm_ops) WHERE value IS NOT NULL",
], ids=["another expression", "a partial index"])
def test_an_old_index_that_down_could_not_rebuild_is_not_dropped(sm, other):
    sm.execute(f"DROP INDEX pg_temp.{T_OLD}")
    sm.execute(other)
    _refused(sm, UP, "is not the index sql/106 makes")
    assert _index(sm, T_OLD) is not None


def test_down_without_063s_record_refuses_and_changes_nothing(sm):
    sm.execute(f"DROP INDEX pg_temp.{T_OLD}")
    _refused(sm, DOWN, "carries no record of what 063 found")
    sm.execute(f"COMMENT ON INDEX pg_temp.{T_NEW} IS 'someone else''s note'")
    _refused(sm, DOWN, "carries no record of what 063 found")


def test_down_stops_at_an_old_index_that_is_already_there(sm):
    """Someone rebuilt it by hand after 063: the record says one was dropped, and the name is taken."""
    _run(sm, UP)
    sm.execute(OLD_SQL)
    _refused(sm, DOWN, "already exists", error=psycopg.errors.DuplicateTable)
    assert _index(sm, T_NEW)[1] == RECORD + "present options=unset", "the record stays for the plan that settles it"


@pytest.mark.parametrize("options", ["fillfactor=10", "gin_pending_list_limit=512); DROP TABLE sm063; --",
                                     "gin_pending_list_limit=", ""])
def test_down_refuses_recorded_options_it_can_not_put_back(sm, options):
    sm.execute(f"DROP INDEX pg_temp.{T_OLD}")
    sm.execute(f"COMMENT ON INDEX pg_temp.{T_NEW} IS %s" % sql.Literal(RECORD + "present options=" + options).as_string(sm))
    _refused(sm, DOWN, "can not be put back|carries no record of what 063 found")
    assert _index(sm, T_OLD) is None and sm.execute("SELECT to_regclass('pg_temp.sm063')").fetchone()[0] is not None
