"""sql_meshychat/061 refuses to run over a scale factor already set by hand (PR 666 review, 19 Nov 2026).

WHY. 061 sets autovacuum_vacuum_scale_factor and autovacuum_analyze_scale_factor to 0.02 on skill_calls and
skill_call_events; its down script RESETs both. If either table already had its own setting, the rollback
would not restore it but drop it. So 061 checks first and refuses, and the check reads the same tables the
ALTERs change (unqualified names through the search path, ::regclass) after locking them.

WHAT IS PINNED, on a throwaway database holding only two stand-in tables (needs Postgres: HQB gate, never HQD):
  * on clean tables 061 sets 0.02 on both, and its down script returns both to no setting;
  * a factor set by hand on either table refuses 061 and leaves that factor as it was;
  * with an empty schema ahead of public on the search path (so current_schema() is not where the tables
    are), a factor on public's table still refuses 061: the check follows the names the ALTERs use.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[1]
UP = (ROOT / "sql_meshychat" / "061_calls_autovacuum.sql").read_text(encoding="utf-8")
DOWN = (ROOT / "sql_meshychat" / "down" / "061_calls_autovacuum_down.sql").read_text(encoding="utf-8")
DSN = os.environ.get("MESHY_TEST_DSN",
                     "postgresql://meshychat_owner:change-me@127.0.0.1:5434/meshy_django")


def _admin() -> str:
    return DSN.rsplit("/", 1)[0] + "/postgres"


def test_061_runs_in_one_transaction_with_its_ledger_row():
    """Codex on #666 P2: a comment that named CREATE INDEX CONCURRENTLY made 061 commit apart from its ledger row. Only
    the first line decides now (apps/core/migrationscript.py). No database."""
    from apps.core.migrationscript import script_plan
    for sql in (UP, DOWN, "-- conflicts with CREATE INDEX CONCURRENTLY and more\n" + UP):
        assert script_plan(sql.encode()) == (sql, False)
    marked = "-- no-transaction\nCREATE INDEX CONCURRENTLY i ON t (x);\n"
    assert script_plan(marked.encode()) == (marked, True), "control: that line does decide"


@pytest.fixture()
def db():
    name = f"meshy_061_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    with psycopg.connect(_admin(), autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    try:
        with psycopg.connect(DSN.rsplit("/", 1)[0] + "/" + name) as conn:
            conn.execute("CREATE TABLE skill_calls (x int)")
            conn.execute("CREATE TABLE skill_call_events (x int)")
            conn.commit()
            yield conn
    finally:
        with psycopg.connect(_admin(), autocommit=True) as c:
            c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                      "WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            c.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _options(conn, table: str) -> list[str]:
    row = conn.execute("SELECT coalesce(reloptions, '{}'::text[]) FROM pg_class WHERE oid = %s::regclass",
                       (table,)).fetchone()
    return sorted(row[0])


def _run(conn, body: str) -> None:
    """As sqlmigrate runs a file: the whole body in one execute, inside one transaction."""
    with conn.transaction():
        conn.execute(body)


def test_clean_tables_get_the_factors_and_the_down_script_removes_them(db):
    _run(db, UP)
    want = ["autovacuum_analyze_scale_factor=0.02", "autovacuum_vacuum_scale_factor=0.02"]
    assert _options(db, "skill_calls") == want
    assert _options(db, "skill_call_events") == want
    _run(db, DOWN)
    assert _options(db, "skill_calls") == []
    assert _options(db, "skill_call_events") == []


@pytest.mark.parametrize("table", ["skill_calls", "skill_call_events"])
def test_a_factor_set_by_hand_refuses_061_and_stays(db, table):
    db.execute(f"ALTER TABLE {table} SET (autovacuum_vacuum_scale_factor = 0.05)")
    db.commit()
    with pytest.raises(psycopg.errors.RaiseException, match="061 refused"):
        _run(db, UP)
    assert _options(db, table) == ["autovacuum_vacuum_scale_factor=0.05"]
    other = "skill_call_events" if table == "skill_calls" else "skill_calls"
    assert _options(db, other) == []


def test_the_check_reads_the_tables_the_alters_change_not_current_schema(db):
    # current_schema() is the first schema on the path (empty_first), but the unqualified names the ALTERs
    # use resolve to public. A check keyed on current_schema() would find nothing and let 061 overwrite.
    db.execute("CREATE SCHEMA empty_first")
    db.execute("ALTER TABLE public.skill_calls SET (autovacuum_analyze_scale_factor = 0.1)")
    db.execute("SET search_path = empty_first, public")
    db.commit()
    assert db.execute("SELECT current_schema()").fetchone()[0] == "empty_first"
    with pytest.raises(psycopg.errors.RaiseException, match="061 refused"):
        _run(db, UP)
    assert _options(db, "public.skill_calls") == ["autovacuum_analyze_scale_factor=0.1"]
