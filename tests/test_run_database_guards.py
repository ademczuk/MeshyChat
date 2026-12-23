"""conftest checks WHICH database it has before it migrates or drops it (Codex on PR 682, 29 Nov 2026).

Both used to go by name alone. If the run's database had been replaced under the same name, the migrations could have
changed the replacement, and the end of the run could have ended its sessions and dropped it. No database is used here:
the stand-in connection records what it is asked to do.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

NAME = "meshy_test_4242_0a1b2c"
STARTED = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
OURS = (NAME, 16384, 7000000000000000001, STARTED)
OTHERS = {
    "another oid": (NAME, 16385, OURS[2], STARTED),                       # dropped and made again under the same name
    "another cluster": (NAME, OURS[1], OURS[2] + 1, STARTED),
    "another start time": (NAME, OURS[1], OURS[2], STARTED + timedelta(seconds=1)),
    "another name": (NAME + "x", OURS[1], OURS[2], STARTED),
}


class _Conn:
    def __init__(self, row, server=OURS[2:], moved=None):
        self.row, self.server, self.moved, self.did, self.answer = row, server, moved, [], None

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        if text.startswith("SELECT d.datname"):
            self.did.append("identity")
            self.answer = self.row
        elif text == "SELECT system_identifier, pg_postmaster_start_time() FROM pg_control_system()":
            self.did.append("server")
            self.answer = self.server
        elif text == "SELECT datname FROM pg_database WHERE oid = %s":
            assert params == (OURS[1],)
            self.did.append("by oid")
            self.answer = self.moved
        elif "pg_terminate_backend" in text:
            assert params == (NAME,)
            self.did.append("terminate")
        elif text == f'DROP DATABASE IF EXISTS "{NAME}"':
            self.did.append("drop")
        else:
            raise AssertionError(f"an unexpected statement: {text}")
        return self

    def fetchone(self):
        return self.answer

    def rollback(self):
        self.did.append("rollback")

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_the_migration_connection_must_be_to_the_database_this_run_created(run_database_guards):
    require = run_database_guards.require
    conn = _Conn(OURS)
    require(conn, OURS, NAME)
    assert conn.did == ["identity", "rollback"], "CONTROL: accepted, and no transaction is left open for the migrations"
    for row, identity in [*((other, OURS) for other in OTHERS.values()), (None, OURS), (OURS, None), (None, None)]:
        conn = _Conn(row)
        with pytest.raises(RuntimeError, match="REFUSING TO MIGRATE.*" + re.escape(NAME)):      # so that a leftover can be found
            require(conn, identity, NAME)
        assert conn.did == ["identity", "rollback"], "it only read"


def test_the_run_database_is_dropped_only_if_it_is_still_the_same_one(run_database_guards):
    drop = run_database_guards.drop
    conn = _Conn(OURS)
    assert drop(conn, NAME, OURS, True) == ""
    assert conn.did == ["server", "identity", "terminate", "drop"], "CONTROL: the run's own database is dropped, after the checks"
    for what, row in OTHERS.items():
        conn = _Conn(row)
        assert "not the same database" in drop(conn, NAME, OURS, True), what
        assert conn.did == ["server", "identity"], f"{what}: no session was ended and nothing was dropped"


def test_another_server_proves_nothing_about_the_database(run_database_guards):
    """Codex on f88c25f3: if the admin connection reached another server, "no such database" there counted as dropped."""
    drop = run_database_guards.drop
    for server in ((OURS[2] + 1, STARTED), (OURS[2], STARTED + timedelta(seconds=1)), None):
        for row in (None, OURS):
            conn = _Conn(row, server)
            assert "another server" in drop(conn, NAME, OURS, True), server
            assert conn.did == ["server"], "it read nothing else and changed nothing"


def test_without_a_saved_identity_the_database_is_left(run_database_guards):
    drop = run_database_guards.drop
    for row in (OURS, None):
        conn = _Conn(row)
        assert drop(conn, NAME, None, True) == "its identity was not saved when it was created"
        assert conn.did == []


def test_a_database_that_is_gone_from_the_same_server_needs_nothing(run_database_guards):
    drop = run_database_guards.drop
    conn = _Conn(None)
    assert (drop(conn, NAME, OURS, True), conn.did) == ("", ["server", "identity", "by oid"])
    conn = _Conn(None, moved=("somewhere_else",))            # Codex on a375be61: a renamed database was not reported
    assert drop(conn, NAME, OURS, True) == "it now has another name, somewhere_else"
    assert conn.did == ["server", "identity", "by oid"], "and it is left alone"


def test_the_identity_is_recorded_exactly_and_only_when_asked(run_database_guards, tmp_path, monkeypatch):
    record_identity = run_database_guards.record
    record = tmp_path / "databases.txt"
    monkeypatch.delenv("MESHY_TEST_DB_RECORD", raising=False)
    record_identity(OURS)
    assert not record.exists(), "CONTROL: an ordinary run records nothing"
    record.write_text(NAME + "\n", encoding="utf-8")         # the line written before the database exists
    monkeypatch.setenv("MESHY_TEST_DB_RECORD", str(record))
    record_identity((*OURS[:3], STARTED.astimezone(timezone(timedelta(hours=1)))))       # the same moment in another time zone
    assert record.read_text(encoding="utf-8").splitlines() == [NAME, f"{NAME}\t16384\t7000000000000000001\t2026-11-29T12:00:00+00:00"]


def test_without_an_oid_this_run_chose_the_database_is_never_dropped(run_database_guards):
    conn = _Conn(OURS)
    assert "did not use an oid chosen by this run" in run_database_guards.drop(conn, NAME, OURS, False)
    assert conn.did == []


class _Server:
    """CREATE DATABASE against a stand-in: each answer is an exception to raise, or None for success."""

    def __init__(self, *answers, row=None):
        self.answers, self.sql, self.row = list(answers), [], row

    def execute(self, sql, params=None):
        self.sql.append(sql)
        answer = self.answers.pop(0) if self.answers else None
        if answer is not None:
            raise answer

    def fetchone(self):
        return self.row


@pytest.mark.parametrize("template", [None, "meshy_template"])
def test_the_oid_is_chosen_before_the_database_is_created(run_database_guards, template):
    plain = f'CREATE DATABASE "{NAME}"' + (f' TEMPLATE "{template}"' if template else "")
    taken = psycopg.errors.InvalidParameterValue("taken")

    def oids(server):
        assert all(sql.startswith(plain + " OID ") for sql in server.sql), server.sql
        return [int(sql.rsplit(" ", 1)[1]) for sql in server.sql]

    server = _Server()
    oid = run_database_guards.create(server, NAME, template)
    assert oids(server) == [oid] and 2**31 <= oid < 2**32 - 1
    server = _Server(taken, taken)
    oid = run_database_guards.create(server, NAME, template)
    assert len(set(oids(server))) == 3 and oids(server)[-1] == oid, "a taken oid is tried again with another one"
    for refusal in ("SyntaxError", "InsufficientPrivilege", "FeatureNotSupported"):
        server = _Server(getattr(psycopg.errors, refusal)("not allowed here"))
        assert run_database_guards.create(server, NAME, template) is None, refusal
        assert len(server.sql) == 2 and server.sql[1] == plain, "then it is created without one, and never dropped"
    server = _Server(*[taken] * 5)
    assert run_database_guards.create(server, NAME, template) is None and len(server.sql) == 6 and server.sql[-1] == plain
    with pytest.raises(psycopg.errors.ObjectInUse):          # a busy template, for example: the caller decides
        run_database_guards.create(_Server(psycopg.errors.ObjectInUse("busy")), NAME, template)


class _Unique(psycopg.errors.UniqueViolation):
    def __init__(self, constraint):
        super().__init__(constraint)
        self.constraint = constraint

    @property
    def diag(self):
        return type("Diag", (), {"constraint_name": self.constraint})


def test_only_an_oid_taken_at_the_same_moment_is_tried_again(run_database_guards):
    """Codex on a375be61: two CREATEs with the same oid can both pass PostgreSQL's first check, and then one gets this."""
    server = _Server(_Unique("pg_database_oid_index"))
    oid = run_database_guards.create(server, NAME)
    assert len(server.sql) == 2 and server.sql[1] == f'CREATE DATABASE "{NAME}" OID {oid}' != server.sql[0]
    server = _Server(_Unique("pg_database_datname_index"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        run_database_guards.create(server, NAME)
    assert len(server.sql) == 1, "a name that is already used is never tried again"


@pytest.fixture()
def run_state(run_database_guards, monkeypatch, tmp_path):
    """conftest's own values, put back afterwards. The real run's values are never changed for another test."""
    state = run_database_guards.finish.__globals__
    for name in ("RUN_DSN", "RUN_IDENTITY", "RUN_OID_BOUND", "TEMPLATE_DSN"):
        monkeypatch.setitem(state, name, state[name])
    monkeypatch.setenv("MESHY_TEST_DB_RECORD", str(tmp_path / "databases.txt"))
    return state


def test_a_database_replaced_right_after_it_was_created_is_refused(run_database_guards, run_state, tmp_path):
    """Codex on c18df4a3: the identity is looked up by name, so it could be a replacement's."""
    for row in ((NAME, OURS[1] + 1, *OURS[2:]), None):
        with pytest.raises(RuntimeError, match="REFUSING TO RUN.*" + re.escape(NAME)):
            run_database_guards.remember(_Server(row=row), NAME, OURS[1])
        assert (run_state["RUN_IDENTITY"], run_state["RUN_OID_BOUND"]) == (None, False)
    assert not (tmp_path / "databases.txt").exists(), "a replacement's identity is never recorded"
    run_database_guards.remember(_Server(row=OURS), NAME, OURS[1])
    assert (run_state["RUN_IDENTITY"], run_state["RUN_OID_BOUND"]) == (OURS, True), "CONTROL"
    run_database_guards.remember(_Server(row=OURS), NAME, None)
    assert (run_state["RUN_IDENTITY"], run_state["RUN_OID_BOUND"]) == (OURS, False), "no chosen oid: usable, but never dropped"


@pytest.mark.parametrize("row, identity, bound, did, said", [
    (OURS, OURS, True, ["server", "identity", "terminate", "drop"], None),       # CONTROL: the run's own database is dropped
    (OTHERS["another oid"], OURS, True, ["server", "identity"], "not the same database"),
    (OURS, OURS, False, [], "did not use an oid chosen by this run"),
    (OURS, None, False, [], "identity was not saved"),
    (psycopg.OperationalError("no connection"), OURS, True, [], "checking or dropping it failed (OperationalError)"),
])
def test_the_real_end_of_a_run_drops_only_its_own_database_and_reports_the_rest(
        run_database_guards, run_state, monkeypatch, row, identity, bound, did, said):
    """Codex on c18df4a3: the tests called the helper, so a drop by name in the hook itself would have passed."""
    conn, lines = _Conn(row), []

    def connect(*_args, **_kwargs):
        if isinstance(row, Exception):
            raise row
        return conn

    run_state.update(RUN_DSN=f"postgresql://nobody@127.0.0.1:1/{NAME}", RUN_IDENTITY=identity, RUN_OID_BOUND=bound,
                     TEMPLATE_DSN="postgresql://nobody@127.0.0.1:1/postgres")
    monkeypatch.setattr(psycopg, "connect", connect)
    reporter = type("Reporter", (), {"write_line": staticmethod(lines.append)})
    plugins = type("Plugins", (), {"get_plugin": staticmethod(lambda name: reporter if name == "terminalreporter" else None)})
    session = type("Session", (), {"config": type("Config", (), {"pluginmanager": plugins})})
    run_database_guards.finish(session, 0)
    assert conn.did == did
    assert (lines == []) if said is None else (len(lines) == 1 and NAME in lines[0] and said in lines[0]), lines


class _Admin:
    """The admin connection while the run's database is made: no template, and CREATE with an oid works."""
    name = oid = answer = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        made = re.fullmatch(r'CREATE DATABASE "(meshy_test_\d+_[0-9a-f]{6})" OID (\d+)', sql)
        if made:
            self.name, self.oid = made.group(1), int(made.group(2))
        elif sql == "SELECT 1 FROM pg_database WHERE datname = %s":
            self.answer = None
        elif sql.startswith("SELECT d.datname") and params == (self.name,):
            self.answer = (self.name, self.oid, *OURS[2:])
        else:
            raise AssertionError(f"an unexpected statement: {sql}")

    def fetchone(self):
        return self.answer


@pytest.mark.parametrize("same", [True, False])
def test_the_real_set_up_never_migrates_another_database(run_database_guards, run_state, monkeypatch, same):
    """Codex on a375be61: the tests called the guard itself, so a set-up that no longer called it would have passed."""
    from apps.core import schema_sets
    admin, migrated, seen = _Admin(), [], []

    def connect(dsn, **_kwargs):
        if dsn.endswith("/postgres"):
            return admin
        assert dsn.endswith("/" + admin.name)
        seen.append(_Conn((admin.name, admin.oid + (0 if same else 1), *OURS[2:])))
        return seen[-1]

    run_state["TEMPLATE_DSN"] = "postgresql://nobody@127.0.0.1:1/postgres"
    monkeypatch.setitem(run_state, "_publish", lambda dsn: dsn)
    monkeypatch.delenv("MESHY_NO_TEST_DB", raising=False)
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(schema_sets, "apply_all", lambda conn, **_kwargs: migrated.append(list(conn.did)))
    monkeypatch.setattr(schema_sets, "assert_schema_complete", lambda conn: None)
    if same:
        assert run_database_guards.provision().endswith("/" + admin.name)
        assert migrated == [["identity", "rollback"]], "CONTROL: migrated, after the check and outside its transaction"
        assert run_state["RUN_OID_BOUND"] is True
    else:
        with pytest.raises(RuntimeError, match="REFUSING TO MIGRATE"):
            run_database_guards.provision()
        assert migrated == [] and seen[0].did == ["identity", "rollback"]
