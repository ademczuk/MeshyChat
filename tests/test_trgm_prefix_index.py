"""The trigram index covers the first MEMORY_SEARCH_PREFIX_CHARS characters of a value (sql_meshychat/062).

WHY. After the pending-list limit of idx_shared_memory_value_trgm was lowered to 512 kB (24 Nov 2026), the writes that still took
8 to 24 s were values of 50 KB or more: one 65 KB transcript-context value adds the trigrams of 65,000 characters to the pending
list in a single insert, and that insert pays the flush. 062 adds an index on left(meshychat_jsonb_values_text(value), 8000); the
dashboard memory search uses the same expression, so it uses that index.

WHAT IS HELD HERE.
  1. (no database) the migration, its down file, and the query agree on the number and the expression; the migration is the one
     statement a no-transaction file may carry, it is CONCURRENTLY, it has NO IF NOT EXISTS, and it does NOT drop the old index.
  2. (database) the plan of the search's expression uses the new index; the OLD expression does not (so a half-done change that
     edits only the query or only the migration is red).
  3. (database) what a search loses: text inside the first 8,000 characters is found, text after them is not.
  4. (database, pgstattuple) a 65 KB value adds at most half the pending pages to the new index that it adds to the old one.
     The thresholds were set by reasoning, NOT from a run: the first run on a container database should print the two numbers
     (they are in the assertion message) and the bound be tightened from them.

Run:  .venv313/Scripts/python.exe -m pytest tests/test_trgm_prefix_index.py -q
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "meshychat.settings")
import django  # noqa: E402

django.setup()

from apps.dashboard import queries  # noqa: E402
from tests.fixtures import signed_rows as sr  # noqa: E402
from tests.fixtures import meshsem_db  # noqa: E402  (peer(): a peer under a new DEV-plane owner; the namespace trigger refuses a product-plane claimant)

DSN = os.environ.get("MESHY_TEST_DSN",
                     "postgresql://meshychat_owner:change-me@127.0.0.1:5434/meshy_django")
MIGRATION = ROOT / "sql_meshychat" / "062_shared_memory_value_trgm_prefix.sql"
DOWN = ROOT / "sql_meshychat" / "down" / "062_shared_memory_value_trgm_prefix_down.sql"
NEW_INDEX = "idx_shared_memory_value_trgm_p8k"
OLD_INDEX = "idx_shared_memory_value_trgm"


def _statements(sql: str) -> list[str]:
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    return [s.strip() for s in body.split(";") if s.strip()]


# ---------------------------------------------------------------- 1. no database
def test_the_migration_is_one_concurrent_statement_without_a_transaction():
    text = MIGRATION.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "-- no-transaction", "a CONCURRENTLY build cannot run inside the runner's transaction"
    (stmt,) = _statements(text)          # exactly one statement: the runner sends the file as one
    assert re.match(r"CREATE INDEX CONCURRENTLY " + NEW_INDEX + r"\b", stmt), stmt
    assert "IF NOT EXISTS" not in stmt.upper(), "a retry must stop on a half-built index, not skip it and record success"
    assert "gin_trgm_ops" in stmt and "gin_pending_list_limit = 512" in stmt, stmt
    assert "DROP" not in "\n".join(_statements(text)).upper(), "062 must not drop the old index (a second, later step)"


def test_the_number_in_the_migration_is_the_number_in_the_query():
    stmt = _statements(MIGRATION.read_text(encoding="utf-8"))[0]
    (n,) = re.findall(r"left\(meshychat_jsonb_values_text\(value\), (\d+)\)", stmt)
    assert int(n) == queries.MEMORY_SEARCH_PREFIX_CHARS == 8000
    sql = queries.memory_search_sql("WITH vis AS (SELECT 'x'::text AS namespace)", 10)
    assert f"left(meshychat_jsonb_values_text(value), {n}) ILIKE" in sql
    assert "meshychat_jsonb_values_text(value) ILIKE" not in sql.replace(f"left(meshychat_jsonb_values_text(value), {n}) ILIKE", ""), \
        "the search still names the unbounded expression somewhere"


def test_the_down_file_drops_only_the_new_index_and_its_version_row():
    stmts = _statements(DOWN.read_text(encoding="utf-8"))
    assert stmts == [f"DROP INDEX IF EXISTS {NEW_INDEX}",
                     "DELETE FROM meshychat_migrations WHERE version = 62"], stmts


# ---------------------------------------------------------------- database
def _own_database(run_dsn: str) -> str:
    """The database that this run created, or no DSN at all. Call it BEFORE connecting.

    These tests create indexes and tables as the owner, so they must never touch any other database. The only accepted target
    is conftest's RUN_DSN (its run_dsn fixture), compared whole: server, port and role as well as name. The module's DSN,
    which the fixtures here were written against, must be that same one. A name of the right shape, or the same value read
    twice from the environment, proves nothing (Codex on #682)."""
    if not run_dsn or DSN != run_dsn or os.environ.get("MESHY_TEST_DSN") != run_dsn or os.environ.get("MESHY_DSN") != run_dsn:
        pytest.fail("refusing to connect: the DSN is not the database this run created")
    return run_dsn


def test_the_database_guard_refuses_before_any_connection(monkeypatch):
    """No database: psycopg.connect is replaced. What this run created stays fixed, and only the target changes."""
    def no_connection(*_args, **_kwargs):
        raise AssertionError("it connected")

    here = sys.modules[__name__]
    created = "postgresql://owner:x@127.0.0.1:5434/meshy_test_4242_0a1b2c"
    monkeypatch.setattr(psycopg, "connect", no_connection)

    def use(dsn, test_dsn=None, app_dsn=None):
        monkeypatch.setattr(here, "DSN", dsn)
        monkeypatch.setenv("MESHY_TEST_DSN", dsn if test_dsn is None else test_dsn)
        monkeypatch.setenv("MESHY_DSN", dsn if app_dsn is None else app_dsn)

    use(created)
    assert _own_database(created) == created, "CONTROL: the database this run created is accepted"
    others = [created.replace("127.0.0.1", "192.168.50.20"),     # the same name on another server
              created.replace(":5434", ":5435"),                 # ... on another port
              created.replace("owner:x@", "other:x@"),           # ... as another role
              created.replace("_4242_", "_4343_"),               # another run's database
              created.replace("0a1b2c", "0a1b2d"),
              created + "?options=-csearch_path%3Dother", created + "0",
              "postgresql://owner:x@127.0.0.1:5434/meshy", "postgresql://owner:x@127.0.0.1:5434/meshy_template"]
    for dsn in others:
        use(dsn)                                                 # the module and both variables all agree with each other
        with pytest.raises(pytest.fail.Exception):
            _own_database(created)
    for kwargs in ({"test_dsn": others[0]}, {"app_dsn": others[0]}):
        use(created, **kwargs)
        with pytest.raises(pytest.fail.Exception):
            _own_database(created)
    use(created)
    for nothing in ("", None):
        with pytest.raises(pytest.fail.Exception):
            _own_database(nothing)


def test_the_run_dsn_fixture_is_what_conftest_created(run_dsn):
    """The fixture gives the value conftest made, which is also the one every test module was given. It opens no connection."""
    assert run_dsn and _own_database(run_dsn) == run_dsn


def test_a_connection_to_another_database_of_the_same_name_is_refused(run_identity, run_is_this):
    """Codex on 0c7a4a4c: the DSN can be right while something else answers there. Nothing is connected to: the stand-in
    answers as this run's database did when it was created, and then with each part changed."""
    from datetime import timedelta

    seen = []

    class _Conn:
        def __init__(self, row):
            self.row = row

        def execute(self, sql, *_params):
            seen.append(sql)
            assert sql.lstrip().upper().startswith("SELECT"), "the check only reads"
            return self

        def fetchone(self):
            return self.row

    name, oid, system, started = run_identity
    run_is_this(_Conn((name, oid, system, started)))         # CONTROL: the identity saved when it was created is accepted
    for row in ((name + "x", oid, system, started),
                (name, oid + 1, system, started),            # dropped and made again under the same name
                (name, oid, system + 1, started),            # another cluster
                (name, oid, system, started + timedelta(seconds=1)),     # a copy of the cluster, or a server that restarted
                None):
        with pytest.raises(pytest.fail.Exception):
            run_is_this(_Conn(row))
    assert len(seen) == 6


@pytest.fixture()
def owner(run_dsn, run_is_this):
    with psycopg.connect(_own_database(run_dsn), autocommit=True) as c:
        run_is_this(c)                                       # before any write, and before any test sees the connection
        yield c


@pytest.fixture()
def world(owner):
    who = meshsem_db.peer(owner, "trgm")
    ns = f"test/trgm-{uuid.uuid4().hex[:10]}"
    owner.execute("INSERT INTO shared_memory_namespace (namespace, owner_peer_id, owner_owner_id, claimant_plane, ephemeral, retention_policy) "
                  "VALUES (%s,%s,%s,'dev',FALSE,'keep_all') ON CONFLICT (namespace) DO NOTHING", (ns, who["peer_id"], who["owner_id"]))
    made = []

    def put(text: str) -> uuid.UUID:
        rid = uuid.uuid4()
        cols = sr.row(who["peer_id"], who["owner_id"], ns, f"note/{rid.hex[:10]}", {"body": text}, rid=rid,
                      call_id=f"call/{rid}", author_label="trgm-test")
        sr.insert(owner, cols)
        made.append(rid)
        return rid
    yield {"ns": ns, "put": put, "who": who}
    owner.execute("DELETE FROM shared_memory WHERE namespace = %s", (ns,))


def _index_names(node) -> set[str]:
    """Every "Index Name" in a plan, EXACT strings: 'idx_shared_memory_value_trgm' is a prefix of '..._p8k', so a substring test on the
    JSON would pass for the wrong index (uxxx, review of PR 682, P3-2)."""
    found: set[str] = set()
    if isinstance(node, dict):
        if isinstance(node.get("Index Name"), str):
            found.add(node["Index Name"])
        for v in node.values():
            found |= _index_names(v)
    elif isinstance(node, list):
        for v in node:
            found |= _index_names(v)
    return found


def _explain(owner, sql: str, params) -> set[str]:
    owner.execute("SET enable_seqscan = off")
    try:
        (plan,) = owner.execute("EXPLAIN (FORMAT JSON) " + sql, params).fetchone()
    finally:
        owner.execute("RESET enable_seqscan")
    return _index_names(plan)


def test_the_search_expression_uses_the_new_index_and_the_old_one_does_not(owner, world):
    new = _explain(owner, f"SELECT id FROM shared_memory WHERE left(meshychat_jsonb_values_text(value), {queries.MEMORY_SEARCH_PREFIX_CHARS}) ILIKE '%%' || %s || '%%'", ("needle",))
    assert NEW_INDEX in new and OLD_INDEX not in new, new
    old = _explain(owner, "SELECT id FROM shared_memory WHERE meshychat_jsonb_values_text(value) ILIKE '%%' || %s || '%%'", ("needle",))
    assert not ({OLD_INDEX, NEW_INDEX} & old), old           # 063 dropped the old index: the old expression has no trigram index


def test_what_a_search_finds_and_what_it_loses(owner, world):
    n = queries.MEMORY_SEARCH_PREFIX_CHARS
    early, late = f"zqxnear{uuid.uuid4().hex[:6]}", f"zqxfar{uuid.uuid4().hex[:6]}"
    filler = "lorem ipsum dolor sit amet " * 600                       # about 16,000 characters
    a = world["put"](early + " " + filler)                              # needle at character 0
    b = world["put"](filler[: n + 500] + " " + late)                    # needle past the prefix
    expr = f"left(meshychat_jsonb_values_text(value), {n})"
    found = lambda needle: {r[0] for r in owner.execute(
        f"SELECT id FROM shared_memory WHERE namespace = %s AND {expr} ILIKE '%%' || %s || '%%'", (world["ns"], needle))}
    assert found(early) == {a}, "text inside the prefix must be found"
    assert found(late) == set(), "text after the prefix is NOT found: this is what the change costs"
    unbounded = {r[0] for r in owner.execute(
        "SELECT id FROM shared_memory WHERE namespace = %s AND meshychat_jsonb_values_text(value) ILIKE '%%' || %s || '%%'",
        (world["ns"], late))}
    assert unbounded == {b}, "positive control: the unbounded expression finds the late needle"


def test_an_existing_index_stops_062_and_nothing_is_recorded(owner, run_dsn, run_is_this, tmp_path):
    """Codex on #682: an interrupted build can leave an INVALID index of this name. With IF NOT EXISTS, a retry skipped it
    and the runner recorded 062 as applied. This runs the REAL runner, on this file alone, with a ledger of its own, on the
    database that already has the index. Any existing index of the name must stop it; its validity makes no difference."""
    from apps.core import sqlmigrate

    folder = tmp_path / "sql"
    folder.mkdir()
    (folder / MIGRATION.name).write_bytes(MIGRATION.read_bytes())
    ledger = f"trgm_test_migrations_{uuid.uuid4().hex[:8]}"
    definition = "SELECT pg_get_indexdef(to_regclass(%s))"
    before = owner.execute(definition, (f"public.{NEW_INDEX}",)).fetchone()[0]
    assert before, "CONTROL: the index is there, so this is a retry over an existing index"
    checked = False
    try:
        with psycopg.connect(_own_database(run_dsn)) as conn:    # not autocommit: what the migrator's own command hands in
            run_is_this(conn)
            conn.commit()                                        # the runner must not start inside the check's transaction
            checked = True                                       # only from here can the runner make its ledger
            with pytest.raises(psycopg.errors.DuplicateTable):
                sqlmigrate.migrate(conn, sql_dir=folder, ledger=ledger, verbose=False)
            conn.rollback()
            assert sqlmigrate.applied(conn, ledger, create_if_missing=False) == {}, "a stopped migration is not recorded"
        assert owner.execute(definition, (f"public.{NEW_INDEX}",)).fetchone()[0] == before, "the index is left as it was"
    finally:
        if checked:                                              # and the runner's connection is closed by now, so nothing blocks this
            owner.execute(f"DROP TABLE IF EXISTS {ledger}")


def _pending_pages(owner, index: str) -> int:
    owner.execute("SELECT pg_stat_force_next_flush()")
    return owner.execute("SELECT pending_pages FROM pgstatginindex(%s::regclass)", (f"public.{index}",)).fetchone()[0]


def test_a_65kb_value_adds_a_fraction_of_the_pending_pages_to_the_new_index(owner, world):
    # NOTE (uxxx, P3-3): the 512 kB limit of the OLD index was set on production by hand; a test database keeps the default 4 MB for any index
    # made without the option. This compares PAGES ADDED, a ratio, so it is not evidence about the live inline flush. The unbounded side is a THROWAWAY index with the old definition, created and dropped here, so the test keeps working after the separate PR that drops the old index.
    try:
        owner.execute("CREATE EXTENSION IF NOT EXISTS pgstattuple")
    except psycopg.Error as exc:
        pytest.skip(f"pgstattuple is not available to this role: {exc}")
    full = f"idx_tmp_trgm_full_{uuid.uuid4().hex[:8]}"
    owner.execute(f"CREATE INDEX {full} ON shared_memory USING GIN (meshychat_jsonb_values_text(value) gin_trgm_ops)")
    try:
        rnd = random.Random(7)
        words = ["".join(rnd.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(rnd.randint(3, 9))) for _ in range(40000)]
        text = " ".join(words)[:65000]
        for _ in range(3):                                              # a vacuum between the two reads would empty a list: retry
            b_old, b_new = _pending_pages(owner, full), _pending_pages(owner, NEW_INDEX)
            world["put"](text)
            a_old, a_new = _pending_pages(owner, full), _pending_pages(owner, NEW_INDEX)
            d_old, d_new = a_old - b_old, a_new - b_new
            if d_old > 0 and d_new > 0:
                break
        else:
            # A list that was emptied between the two reads, or that did not grow, proves nothing about the ratio. Text this
            # long must add pages to BOTH lists, so zero is not accepted either (Codex on #682).
            pytest.fail(f"no usable reading in 3 tries; the last was full {b_old} -> {a_old}, prefix {b_new} -> {a_new}")
        assert d_old > 0, f"the full index took no pending pages ({b_old} -> {a_old}): fastupdate off, or a flush ran in between"
        assert d_new * 2 <= d_old, f"pending pages added by one 65 KB value: full index {d_old}, prefix index {d_new}"
    finally:
        owner.execute(f"DROP INDEX IF EXISTS {full}")
