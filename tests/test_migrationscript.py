"""apps/core/migrationscript.py: how migrations are checked. No database of its own: tests/test_rollback_gate.py runs them.

Run:  .venv/Scripts/python.exe -m pytest tests/test_migrationscript.py -q
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from apps.core import migrationscript as ms  # noqa: E402
from apps.core import rollback, schema_sets, sqlmigrate, sqltokens  # noqa: E402

MESHYCHAT = "meshychat_migrations"
MARK = b"-- no-transaction\n"
CREATE = b"CREATE INDEX CONCURRENTLY i ON t (x);\n"
OLD_CREATE = CREATE.replace(b"CONCURRENTLY", b"CONCURRENTLY IF NOT EXISTS")
DROP = b"DROP INDEX CONCURRENTLY IF EXISTS i;\n"


def _all():
    return [(s.ledger, version, path, checksum) for s in schema_sets.SETS
            for version, _description, path, checksum in sqlmigrate.discover(s.sql_dir)]


def test_every_migration_we_have_can_be_run_and_only_its_first_line_decides_how():
    outside = set()
    found = _all()
    assert len(found) >= 166, "control: they were found"
    for ledger, version, path, checksum in found:
        body, is_outside = ms.up_plan(path, ledger=ledger, version=version, checksum=checksum)
        assert body.encode() == path.read_bytes(), "what runs is exactly what the checksum covers"
        assert is_outside is path.read_bytes().startswith(MARK), path.name
        if is_outside:
            outside.add((ledger, version))
    # Later migrations may be outside a transaction too, so only the old ones are listed here.
    old = {(ledger, v) for ledger, v in outside if v <= (106 if ledger == sqlmigrate.LEDGER else 61)}
    assert old == {(sqlmigrate.LEDGER, 92), (sqlmigrate.LEDGER, 95), (sqlmigrate.LEDGER, 101), (sqlmigrate.LEDGER, 106),
                   (MESHYCHAT, 28)}
    assert {(sqlmigrate.LEDGER, 105), (MESHYCHAT, 64)} <= {(ledger, v) for ledger, v, *_ in found} - outside


def test_the_exceptions_are_exactly_these_five_files_as_they_are():
    assert len(ms.OLD_CREATES) == 5
    on_disk = {(ledger, version, path.name, checksum.hex()) for ledger, version, path, checksum in _all()}
    assert ms.OLD_CREATES <= on_disk, "each one is still there, under its name, with its bytes"
    for ledger, version, path, _checksum in _all():
        if (ledger, version) in {(e[0], e[1]) for e in ms.OLD_CREATES}:
            with pytest.raises(ValueError, match="without IF NOT EXISTS"):
                ms.script_plan(path.read_bytes())            # control: without the exception it is refused


def test_the_files_with_their_own_transaction_are_exactly_these_three_as_they_are():
    assert len(ms.OLD_TRANSACTIONS) == 3
    assert {(ledger, version) for ledger, version, *_ in ms.OLD_TRANSACTIONS} == {(MESHYCHAT, v) for v in (1, 12, 46)}
    assert ms.OLD_TRANSACTIONS <= {(ledger, version, path.name, checksum.hex()) for ledger, version, path, checksum in _all()}


def test_each_of_those_three_is_refused_without_its_exception(monkeypatch):
    old = {(ledger, version) for ledger, version, *_ in ms.OLD_TRANSACTIONS}
    monkeypatch.setattr(ms, "OLD_TRANSACTIONS", frozenset())
    refused = set()
    for ledger, version, path, checksum in _all():
        try:
            ms.up_plan(path, ledger=ledger, version=version, checksum=checksum)
        except ValueError as exc:
            assert "starts or ends a transaction" in str(exc), path.name
            refused.add((ledger, version))
    assert refused == old, "and no other migration has one"


@pytest.mark.parametrize("statement", [
    "BEGIN", "begin /* x */ work", "COMMIT", "Commit And Chain", "ROLLBACK", "ROLLBACK TO SAVEPOINT s", "END", "ABORT",
    "START -- x\nTRANSACTION", "PREPARE TRANSACTION 'x'"])
def test_a_new_migration_may_not_start_or_end_a_transaction(tmp_path, statement):
    path, checksum = _file(tmp_path, f"SELECT 1;\n{statement};\n".encode())
    with pytest.raises(ValueError, match="starts or ends a transaction"):
        ms.up_plan(path, ledger=MESHYCHAT, version=900, checksum=checksum)
    assert ms.script_plan(path.read_bytes())[1] is False, "CONTROL: a down script still may (046's does)"


@pytest.mark.parametrize("body", [
    "DO $$ BEGIN PERFORM 1; END $$;", "SELECT 'x; COMMIT;';", "-- COMMIT;\nSELECT 1;", "SELECT 1 AS \"commit\";",
    "PREPARE q AS SELECT 1;", "CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $f$ BEGIN RETURN 1; END; $f$;"])
def test_the_same_words_elsewhere_are_fine(tmp_path, body):
    path, checksum = _file(tmp_path, body.encode())
    assert ms.up_plan(path, ledger=MESHYCHAT, version=900, checksum=checksum) == (body, False)


@pytest.mark.parametrize("change", ["nothing", "the ledger", "the version", "the name", "the bytes"])
def test_a_transaction_exception_needs_the_same_set_version_name_and_bytes_too(tmp_path, monkeypatch, change):
    body = b"BEGIN;\nSELECT 1;\nCOMMIT;\n"
    path, checksum = _file(tmp_path, body)
    monkeypatch.setattr(ms, "OLD_TRANSACTIONS", frozenset({("a_ledger", 900, path.name, checksum.hex())}))
    where = {"ledger": "another" if change == "the ledger" else "a_ledger", "version": 901 if change == "the version" else 900}
    if change == "the name":
        path, checksum = _file(tmp_path, body, "900_y.sql")
    elif change == "the bytes":
        path, checksum = _file(tmp_path, body + b"-- changed\n")
    if change == "nothing":
        assert ms.up_plan(path, checksum=checksum, **where)[1] is False
    else:
        with pytest.raises(ValueError, match="starts or ends a transaction"):
            ms.up_plan(path, checksum=checksum, **where)


def _file(tmp_path, body, name="900_x.sql"):
    path = tmp_path / name
    path.write_bytes(body)
    return path, hashlib.sha384(body).digest()


@pytest.mark.parametrize("change", ["nothing", "the ledger", "the version", "the name", "the bytes"])
def test_an_exception_needs_the_same_set_version_name_and_bytes(tmp_path, monkeypatch, change):
    path, checksum = _file(tmp_path, MARK + OLD_CREATE)
    monkeypatch.setattr(ms, "OLD_CREATES", frozenset({("a_ledger", 900, path.name, checksum.hex())}))
    where = {"ledger": "a_ledger", "version": 900}
    if change == "the ledger":
        where["ledger"] = "another"
    elif change == "the version":
        where["version"] = 901
    elif change == "the name":
        path, checksum = _file(tmp_path, MARK + OLD_CREATE, "900_y.sql")
    elif change == "the bytes":
        path, checksum = _file(tmp_path, MARK + b"-- changed\n" + OLD_CREATE)
    if change == "nothing":
        assert ms.up_plan(path, checksum=checksum, **where)[1] is True
    else:
        with pytest.raises(ValueError, match="without IF NOT EXISTS"):
            ms.up_plan(path, checksum=checksum, **where)


@pytest.mark.parametrize("body, why", [
    (OLD_CREATE, "can't run in a transaction"), (MARK + OLD_CREATE + b"SELECT 1;\n", "exactly one statement"),
    (MARK + b"CREATE INDEX CONCURRENTLY IF NOT EXISTS ON t (x);\n", "exactly one statement"),
    (MARK + b"DROP INDEX CONCURRENTLY i;\n", "exactly one statement"), (MARK + b"SELECT 1;\n", "exactly one statement"),
    (b"-- first\n" + MARK + OLD_CREATE, "must be exactly the first line"),
])
def test_an_exception_allows_if_not_exists_and_nothing_else(body, why):
    with pytest.raises(ValueError, match=why):
        ms.script_plan(body, if_not_exists=True)


@pytest.mark.parametrize("body, outside", [
    (MARK + CREATE, True), (MARK + DROP, True), (MARK + CREATE.replace(b"INDEX", b"INDEX /* IF NOT EXISTS */"), True),
    (b"-- CREATE INDEX CONCURRENTLY\nSELECT 1;\n", False), (b"SELECT 'DROP INDEX CONCURRENTLY';\n", False),
])
def test_only_the_first_line_decides(tmp_path, body, outside):
    path, checksum = _file(tmp_path, body)
    assert ms.up_plan(path, ledger="l", version=900, checksum=checksum) == (body.decode(), outside)


def test_a_file_that_changed_after_its_checksum_is_refused(tmp_path):
    path, checksum = _file(tmp_path, b"SELECT 1;\n")
    path.write_bytes(b"SELECT 2;\n")
    with pytest.raises(ValueError, match="changed after its checksum"):
        ms.up_plan(path, ledger="l", version=900, checksum=checksum)


def test_every_bad_pending_file_is_named_and_applied_or_later_ones_are_not_asked(tmp_path):
    for name, body in (("901_applied.sql", CREATE), ("902_bad.sql", CREATE), ("903_ok.sql", b"SELECT 1;\n"),
                       ("904_worse.sql", MARK + OLD_CREATE), ("905_later.sql", DROP)):
        (tmp_path / name).write_bytes(body)
    plan = sqlmigrate.discover(tmp_path)
    with pytest.raises(ms.MigrationRefused) as got:
        sqlmigrate.up_plans(plan, {901: b""}, "a_ledger", upto=904)
    said = str(got.value)
    assert "902_bad.sql" in said and "904_worse.sql" in said
    assert not any(name in said for name in ("901_", "903_", "905_"))
    assert set(sqlmigrate.up_plans(plan, {901: b"", 902: b"", 904: b""}, "a_ledger", upto=904)) == {903}


# ------------------------------------------- rollback and --check: the same checks as an apply (Codex on #700)

@pytest.mark.parametrize("sql", [
    b"CREATE VIEW v AS SELECT 1 AS concurrently;\n",
    b"SELECT concurrently FROM t;\n",
    b"CREATE TABLE t (concurrently int);\n",
    b"ALTER TABLE t ADD COLUMN concurrently int;\n",
    b"CREATE INDEX i ON t (concurrently);\n",
    b"COMMENT ON COLUMN t.concurrently IS 'a name';\n",
])
def test_the_word_concurrently_as_a_name_runs_in_a_transaction(sql):
    """The word used to be counted anywhere in a statement, so valid SQL like this was refused."""
    assert ms.script_plan(sql) == (sql.decode(), False)


@pytest.mark.parametrize("sql", [
    CREATE, b"CREATE UNIQUE INDEX CONCURRENTLY i ON t (x);\n", DROP, b"DROP INDEX CONCURRENTLY i;\n",
    b"REINDEX INDEX CONCURRENTLY i;\n", b"REINDEX TABLE CONCURRENTLY t;\n", b"REINDEX (VERBOSE) TABLE CONCURRENTLY t;\n",
    b"ALTER TABLE t DETACH PARTITION p CONCURRENTLY;\n", b"/* first */ CREATE INDEX CONCURRENTLY i ON t (x);\n",
    b"SELECT 1;\nCREATE INDEX CONCURRENTLY i ON t (x);\n",
])
def test_concurrently_as_an_option_is_still_refused_in_a_transaction(sql):
    """CONTROL for the test above: every place a command takes the option is still refused before anything runs."""
    with pytest.raises(ValueError, match="CONCURRENTLY can't run in a transaction"):
        ms.script_plan(sql)


def test_refresh_concurrently_still_runs_in_a_transaction():
    sql = b"REFRESH MATERIALIZED VIEW CONCURRENTLY mv;\n"
    assert ms.script_plan(sql) == (sql.decode(), False)


@pytest.mark.parametrize("statement", ["BEGIN", "COMMIT", "ROLLBACK", "END", "START TRANSACTION", "COMMIT AND CHAIN"])
def test_a_down_script_may_not_start_or_end_a_transaction(tmp_path, statement):
    """A down script runs in one transaction with the removal of its ledger row. A COMMIT in it made the undo stick even
    if removing the row then failed, so the schema was undone while the ledger still said the migration was applied."""
    path = tmp_path / "900_x_down.sql"
    path.write_bytes(f"DROP TABLE t;\n{statement};\n".encode())
    with pytest.raises(ValueError, match="starts or ends a transaction"):
        rollback.down_plan(path)


def test_the_same_words_inside_a_down_scripts_bodies_and_strings_are_fine(tmp_path):
    """CONTROL: a DO block's BEGIN and END, and the words in a string, are not transaction statements."""
    sql = "DO $$ BEGIN RAISE NOTICE 'commit'; END $$;\nCOMMENT ON TABLE t IS 'begin; commit;';\n"
    path = tmp_path / "900_x_down.sql"
    path.write_bytes(sql.encode())
    assert rollback.down_plan(path) == (sql, False)


def test_no_down_script_we_have_starts_or_ends_a_transaction():
    """sql_meshychat/down/046 used to wrap itself in BEGIN and COMMIT. Its lock is pg_advisory_xact_lock, so it is still
    held until the rollback's own transaction ends."""
    downs = [p for s in schema_sets.SETS for p in sorted((s.sql_dir / "down").glob("*.sql"))]
    assert len(downs) >= 40, "control: they were found"
    found = [p.name for p in downs if any(ms._is_transaction_statement(s) for s in
                                          sqltokens.statements(sqltokens.tokens(p.read_text(encoding="utf-8"))))]
    assert found == []
    for p in downs:
        rollback.down_plan(p)


class _Conn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize("single", [False, True], ids=["every set", "one set"])
def test_check_gives_the_gate_the_plans_it_checked_as_an_apply_would(monkeypatch, single):
    """--check used to check the pending files and then ask the gate without them, so a file replaced in between could be
    judged ALLOWED although nobody had checked it. It now prepares exactly as an apply does and passes those plans."""
    import psycopg
    ready = [sqlmigrate.Prepared(s.ledger, {}, 0, (), ()) for s in schema_sets.SETS]
    seen = {}

    def gate(conn, sets=None, **kw):
        seen.update(kw)
        return rollback.Verdict(True, "nothing is pending")
    monkeypatch.setattr(psycopg, "connect", lambda dsn, **kw: _Conn())
    monkeypatch.setattr(schema_sets, "prepare_all", lambda conn: ready)
    monkeypatch.setattr(sqlmigrate, "prepare", lambda conn, **kw: ready[0])
    monkeypatch.setattr(sqlmigrate, "check_pending", lambda *a, **kw: None)
    monkeypatch.setattr(sqlmigrate, "applied", lambda conn, ledger, **kw: {})
    monkeypatch.setattr(sqlmigrate, "discover", lambda sql_dir: [])
    monkeypatch.setattr(schema_sets, "pending", lambda conn: {s.name: [] for s in schema_sets.SETS})
    monkeypatch.setattr(rollback, "gate", gate)
    args = ["--dsn", "postgresql://unused", "--check"] + (["--ledger", MESHYCHAT] if single else [])
    assert sqlmigrate.main(args) == 0
    assert seen.get("prepared") == ([ready[0]] if single else ready), "the gate judged what --check had checked"


@pytest.mark.parametrize("sql", [
    b"SELECT index concurrently FROM (SELECT 1 AS index) AS t;\n",
    b"REINDEX (CONCURRENTLY FALSE) TABLE t;\n",
    b"REINDEX (VERBOSE, CONCURRENTLY OFF) TABLE t;\n",
    b"ALTER TABLE t ADD COLUMN concurrently int;\n",
    b"CREATE SCHEMA s CREATE VIEW v AS SELECT index concurrently FROM (SELECT 1 AS index) AS t;\n",
    b"ALTER TABLE public.t ALTER COLUMN detach TYPE concurrently;\n",
    b"ALTER TABLE public.t ADD COLUMN detach partition COLLATE public.concurrently;\n",
    b"ALTER TABLE ONLY (public.t) ADD COLUMN detach partition COLLATE public.concurrently;\n",
])
def test_concurrently_is_read_at_the_commands_own_positions(sql):
    """Codex on #701: the pair INDEX CONCURRENTLY was matched anywhere, and any REINDEX that said the word was refused,
    even with the option turned off."""
    assert ms.script_plan(sql) == (sql.decode(), False)


@pytest.mark.parametrize("sql", [
    b"REINDEX (CONCURRENTLY TRUE) TABLE t;\n", b"REINDEX (CONCURRENTLY) TABLE t;\n",
    b"REINDEX (VERBOSE, CONCURRENTLY ON) INDEX i;\n", b"CREATE INDEX /* a comment */ CONCURRENTLY i ON t (x);\n",
    b"CREATE SCHEMA s CREATE INDEX CONCURRENTLY i ON t (x);\n",
    b"CREATE SCHEMA s CREATE VIEW v AS SELECT 1 CREATE UNIQUE INDEX CONCURRENTLY i ON t (x);\n",
    b"ALTER TABLE public.t DETACH PARTITION public.p CONCURRENTLY;\n",
    b"ALTER TABLE IF EXISTS ONLY public.t DETACH PARTITION public.p CONCURRENTLY;\n",
    b'ALTER TABLE "Odd".t * DETACH PARTITION p CONCURRENTLY;\n',
    b'ALTER TABLE public.U&"ta\\0062le" DETACH PARTITION p CONCURRENTLY;\n',
    b"ALTER TABLE U&\"t!0061\" UESCAPE '!' DETACH PARTITION p CONCURRENTLY;\n",
    b"ALTER TABLE ONLY (public.t) DETACH PARTITION p CONCURRENTLY;\n",
    b'ALTER TABLE u & "x" DETACH PARTITION p CONCURRENTLY;\n',
])
def test_the_option_turned_on_is_still_refused(sql):
    """CONTROL for the test above."""
    with pytest.raises(ValueError, match="CONCURRENTLY can't run in a transaction"):
        ms.script_plan(sql)


class _NoConnection:
    def __init__(self):
        self.calls = []

    def __call__(self, dsn, **kw):
        self.calls.append(dsn)
        raise AssertionError("connected")


@pytest.mark.parametrize("target", ["", "meshychat:", "meshychat:\u00b2", "meshychat:-1", "no_such_set:5",
                                    "meshychat:" + "9" * 4301])
def test_a_malformed_rollback_target_is_a_usage_error_before_any_connection(monkeypatch, target):
    """Codex on #701: an empty target went down the apply path, and a superscript digit passed isdigit() and then
    raised from int()."""
    import psycopg
    connect, forward = _NoConnection(), []
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(sqlmigrate, "prepare", lambda *a, **kw: forward.append("prepare"))
    monkeypatch.setattr(schema_sets, "prepare_all", lambda *a, **kw: forward.append("prepare_all"))
    with pytest.raises(SystemExit) as got:
        sqlmigrate.main(["--dsn", "postgresql://unused", "--rollback-to", target])
    assert got.value.code == 2 and connect.calls == [] and forward == []


def _fake_connection(monkeypatch):
    import psycopg
    monkeypatch.setattr(psycopg, "connect", lambda dsn, **kw: _Conn())


def test_files_that_cant_be_read_are_a_named_refusal_not_a_traceback(monkeypatch, capsys):
    """Codex on #701 (P3): discovery raised OSError or ValueError straight through, in both directions."""
    _fake_connection(monkeypatch)
    monkeypatch.setattr(sqlmigrate, "applied", lambda conn, ledger, **kw: {1: b"c"})

    def gone(sql_dir):
        raise OSError("the folder is gone")
    monkeypatch.setattr(sqlmigrate, "discover", gone)
    assert sqlmigrate.main(["--dsn", "postgresql://unused", "--check"]) == 1
    assert "can't be read" in capsys.readouterr().err
    name = schema_sets.SETS[-1].name
    assert sqlmigrate.main(["--dsn", "postgresql://unused", "--rollback-to", f"{name}:0"]) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "can't be read" in err and "nothing is undone" in err


def test_checksum_drift_is_a_named_refusal_not_a_traceback(monkeypatch, capsys):
    _fake_connection(monkeypatch)
    monkeypatch.setattr(sqlmigrate, "applied", lambda conn, ledger, **kw: {1: b"was"})
    monkeypatch.setattr(sqlmigrate, "discover", lambda sql_dir: [(1, "x", Path("001_x.sql"), b"now")])
    for args in ([], ["--check"]):
        assert sqlmigrate.main(["--dsn", "postgresql://unused", *args]) == 1
        assert "checksum drift" in capsys.readouterr().err


def test_a_down_script_that_cant_be_looked_up_is_a_refusal_in_both_directions(monkeypatch):
    """Codex on #701 (P3): a down/ folder that can't be read let PermissionError out of the gate and of rollback()."""
    def denied(up_path):
        raise PermissionError(13, "Access is denied")
    monkeypatch.setattr(rollback, "down_script", denied)
    assert "can't be looked up" in rollback._cannot_undo(Path("001_x.sql"))
    monkeypatch.setattr(sqlmigrate, "applied", lambda conn, ledger, **kw: {1: b"c"})
    monkeypatch.setattr(sqlmigrate, "discover", lambda sql_dir: [(1, "x", Path("001_x.sql"), b"c")])
    with pytest.raises(rollback.RollbackRefused, match="can't be looked up"):
        rollback.rollback(_Conn(), schema_sets.SETS[-1], 0)


@pytest.mark.parametrize("single", [False, True], ids=["every set", "one set"])
def test_a_ledger_change_between_the_gate_and_the_apply_is_a_named_refusal(monkeypatch, capsys, single):
    """Codex on #701 (new P3): the apply refused on a changed ledger after ALLOWED was printed, and the refusal escaped
    main() as a traceback."""
    _fake_connection(monkeypatch)
    ready = [sqlmigrate.Prepared(s.ledger, {}, 0, (), ()) for s in schema_sets.SETS]

    def changed(*a, **kw):
        raise ms.MigrationRefused("meshychat_migrations: the ledger changed after the migrations were checked")
    monkeypatch.setattr(schema_sets, "prepare_all", lambda conn: ready)
    monkeypatch.setattr(sqlmigrate, "prepare", lambda conn, **kw: ready[0])
    monkeypatch.setattr(rollback, "require", lambda *a, **kw: rollback.Verdict(True, "nothing is pending"))
    monkeypatch.setattr(schema_sets, "apply_all", changed)
    monkeypatch.setattr(sqlmigrate, "apply_prepared", changed)
    args = ["--dsn", "postgresql://unused"] + (["--ledger", MESHYCHAT] if single else [])
    assert sqlmigrate.main(args) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "meshychat_migrations" in err


@pytest.mark.parametrize("ledger", ["bad-ledger", "x;y", "a b", ""])
def test_an_unsafe_ledger_name_is_a_usage_error_before_any_connection(monkeypatch, ledger):
    """Codex on #701 (new P3): --ledger bad-ledger opened the connection and then escaped as ValueError."""
    import psycopg
    connect = _NoConnection()
    monkeypatch.setattr(psycopg, "connect", connect)
    with pytest.raises(SystemExit) as got:
        sqlmigrate.main(["--dsn", "postgresql://unused", "--check", "--ledger", ledger])
    assert got.value.code == 2 and connect.calls == []
