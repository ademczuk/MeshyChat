"""sql_meshychat/065: mesh_ctx_lexical_terms keeps a 512 kB GIN pending list (a recorded decision(A), 1 Dec 2026).

The file tests read the migration and its down file. The database tests apply both to a GIN index on a session-local
table built like 048's and read the index back. The up file records what it found in the index's comment, and the down
file gives back exactly that: RESET from the default, the same value from a limit set by hand before 065 (production's
512, Codex on #702). tests/test_rollback_gate.py holds the runner's round trip from an explicit 512."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DSN = os.environ.get("MESHY_TEST_DSN",
                     "postgresql://meshychat_owner:change-me@127.0.0.1:5434/meshy_django")

UP = ROOT / "sql_meshychat" / "065_ctx_lexical_pending_limit.sql"
DOWN = ROOT / "sql_meshychat" / "down" / "065_ctx_lexical_pending_limit_down.sql"
INDEX = "mesh_ctx_lexical_terms"
LEDGER_LINE = "DELETE FROM meshychat_migrations WHERE version = 65;"
TEMP = "pg_temp.lex065_terms"


def _code(path: Path) -> str:
    """The file without its comment lines."""
    return "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                     if line.strip() and not line.lstrip().startswith("--"))


def test_the_migration_records_what_it_found_and_sets_512():
    code = _code(UP)
    assert not UP.read_text(encoding="utf-8").startswith("-- no-transaction"), "an option change runs in a transaction"
    assert code.startswith("SET LOCAL lock_timeout = '5s';")
    assert f"ALTER INDEX {INDEX} SET (gin_pending_list_limit = 512);" in code
    assert "'065 found gin_pending_list_limit=' || coalesce(found_limit, 'unset')" in code
    assert "already has a comment" in code, "065 must refuse rather than overwrite a comment"
    assert "FOR UPDATE" in code and code.index("FOR UPDATE") < code.index(f"ALTER INDEX {INDEX} SET"), (
        "065 must read the option with its pg_class row locked")
    assert code.index(f"ALTER INDEX {INDEX} SET") < code.index("obj_description("), (
        "065 must hold the index lock before it reads the comment")
    assert "CONCURRENTLY" not in code.upper() and "REINDEX" not in code.upper()


def test_the_index_name_is_048s():
    text = (ROOT / "sql_meshychat" / "048_ctx_lexical.sql").read_text(encoding="utf-8")
    assert re.search(rf"CREATE INDEX IF NOT EXISTS {INDEX} ON mesh_ctx_lexical USING gin \(lexemes\);", text), (
        "065 names an index 048 does not create")
    assert f"COMMENT ON INDEX {INDEX}" not in text, "065 keeps its record in the comment 048 leaves empty"


def test_the_down_file_restores_what_065_found_and_removes_only_its_own_row():
    code = _code(DOWN)
    assert code.startswith("SET LOCAL lock_timeout = '5s';")
    assert code.index(f"ALTER INDEX {INDEX} RESET (gin_pending_list_limit);") < code.index("obj_description("), (
        "down must hold the index lock before it reads the record")
    assert "'^065 found gin_pending_list_limit=(.+)$'" in code
    assert f"COMMENT ON INDEX {INDEX} IS NULL;" in code
    assert code.rstrip().endswith(LEDGER_LINE) and code.count("meshychat_migrations") == 1


def _run(conn, path: Path) -> None:
    """The file as the runner sends it (one string, in one transaction), pointed at the session-local index, without
    the ledger line (the session has no ledger of its own)."""
    text = path.read_text(encoding="utf-8").replace(LEDGER_LINE, "").replace(INDEX, TEMP)
    with conn.transaction():
        conn.execute(text)


def _state(conn):
    row = conn.execute("SELECT reloptions, obj_description(oid, 'pg_class') FROM pg_class WHERE oid = to_regclass(%s)",
                       (TEMP,)).fetchone()
    return (row[0], row[1]) if row else None


@pytest.fixture()
def lex():
    with psycopg.connect(DSN, connect_timeout=5) as c:
        c.autocommit = True
        c.execute("CREATE TEMP TABLE lex065 (lexemes text[] NOT NULL)")
        c.execute("CREATE INDEX lex065_terms ON lex065 USING gin (lexemes)")
        yield c
        c.execute("DROP TABLE IF EXISTS pg_temp.lex065")


def test_from_the_default_up_sets_512_and_down_resets(lex):
    assert _state(lex) == (None, None), "CONTROL: a new GIN index carries no options and no comment"
    _run(lex, UP)
    assert _state(lex) == (["gin_pending_list_limit=512"], "065 found gin_pending_list_limit=unset")
    _run(lex, DOWN)
    assert _state(lex) == (None, None)


@pytest.mark.parametrize("by_hand", ["512", "256", "'0256'"])
def test_a_limit_set_by_hand_before_065_comes_back_on_rollback(lex, by_hand):
    """The value comes back as the text PostgreSQL stored, whatever its spelling (Codex on #702)."""
    lex.execute(f"ALTER INDEX {TEMP} SET (gin_pending_list_limit = {by_hand})")
    (stored,), _ = _state(lex)
    value = stored.split("=", 1)[1]
    _run(lex, UP)
    assert _state(lex) == (["gin_pending_list_limit=512"], f"065 found gin_pending_list_limit={value}")
    _run(lex, DOWN)
    assert _state(lex) == ([stored], None)


def test_an_index_with_a_comment_refuses_065_and_keeps_both(lex):
    lex.execute(f"COMMENT ON INDEX {TEMP} IS 'someone else''s note'")
    with pytest.raises(psycopg.errors.RaiseException, match="already has a comment"):
        _run(lex, UP)
    assert _state(lex) == (None, "someone else's note")


def test_down_without_065s_record_refuses_and_changes_nothing(lex):
    lex.execute(f"ALTER INDEX {TEMP} SET (gin_pending_list_limit = 512)")
    with pytest.raises(psycopg.errors.RaiseException, match="no record of what 065 found"):
        _run(lex, DOWN)
    assert _state(lex) == (["gin_pending_list_limit=512"], None)


def test_a_database_without_the_index_is_left_alone(lex):
    lex.execute("DROP TABLE pg_temp.lex065")
    _run(lex, UP)
    _run(lex, DOWN)
    assert _state(lex) is None
