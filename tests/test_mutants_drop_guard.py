"""The mutation runner never drops a database: it only says which may be left (PR 696, 29 Nov 2026).

It used to drop each recorded database by name, WITH (FORCE), after every run. It starts no server of its own, and
PostgreSQL can only drop by name, so it can't prove that a database is the run's. These tests don't start the runner,
and they use no database: they load its file for some of its parts. LEFT_SCRIPT runs here with a stand-in for psycopg.
"""
from __future__ import annotations

import importlib.util
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

NAME = "meshy_test_4242_0a1b2c"
OTHER = "meshy_test_4343_0a1b2d"
STARTED = datetime(2026, 11, 29, 12, 0, 0, 123456, tzinfo=timezone.utc)
SYSTEM = 7000000000000000001
LINE = f"{NAME}\t16384\t{SYSTEM}\t{STARTED.isoformat()}"


@pytest.fixture(scope="module")
def runner():
    path = Path(__file__).resolve().parent.parent / "tools" / "mutants" / "run.py"
    spec = importlib.util.spec_from_file_location("mutants_run_for_its_database_report", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


def test_the_runner_has_no_way_to_drop_a_database(runner):
    source = Path(runner.__file__).read_text(encoding="utf-8").upper()
    assert "PG_DATABASE" in source, "CONTROL: it does read the list of databases"
    for word in ("DROP DATABASE", "DROPDB", "PG_TERMINATE_BACKEND", "WITH (FORCE)"):
        assert word not in source, word


@pytest.mark.parametrize("text, args, odd", [
    (f"{NAME}\n{LINE}\n", [LINE], []),                                     # CONTROL: what a normal run writes
    (f"{NAME}\n", [NAME], []),                                             # killed before the identity was saved
    ("", [], []),
    (f"{NAME}\n{LINE}\n{OTHER}\n", [LINE, OTHER], []),                     # a test started a second pytest
    (f"{NAME}\n{LINE}\n{LINE}\n", [LINE], []),                             # the same identity twice is still one
    (f"{NAME}\n{LINE}\n{LINE.replace('16384', '16385')}\n", [NAME], []),   # two identities: neither can be trusted
    (f"{NAME}\n{NAME}\t16384\n", [NAME], [f"{NAME}\t16384"]),              # cut off while it was being written
    (f"{NAME}\n{NAME}\t16384\t\t{STARTED.isoformat()}\n", [NAME], [f"{NAME}\t16384\t\t{STARTED.isoformat()}"]),
    (f"{NAME}\n{NAME}\t16384\t\0\t1\n", [NAME], [f"{NAME}\t16384\t\0\t1"]),      # a NUL can't be passed to a process
    ("postgres\npostgres\t1\t2\t3\n", [], ["postgres", "postgres\t1\t2\t3"]),
])
def test_the_record_gives_at_most_one_identity_for_each_name(runner, text, args, odd):
    assert runner.recorded_databases(text) == (args, odd)


def _run_script(runner, monkeypatch, capsys, args, *, there=True, system=SYSTEM, started=STARTED):
    """Run LEFT_SCRIPT with a stand-in server that fails on any statement but its two reads. Returns what it printed."""
    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, sql, params=None):
            if sql == "SELECT 1 FROM pg_database WHERE datname = %s OR oid::text = %s":
                assert params == (NAME, "16384"), "the name OR the oid: a renamed database is still there"
                self.answer = (1,) if there else None
            elif sql == "SELECT system_identifier, pg_postmaster_start_time() FROM pg_control_system()":
                self.answer = (system, started)
            else:
                raise AssertionError(f"an unexpected statement: {sql}")
            return self

        def fetchone(self):
            return self.answer

    fake = types.ModuleType("psycopg")
    fake.connect = lambda *_args, **_kwargs: Conn()
    monkeypatch.setitem(sys.modules, "psycopg", fake)
    monkeypatch.setattr(sys, "argv", ["-c", *args])
    monkeypatch.setenv("MESHY_TEMPLATE_DSN", "postgresql://nobody@127.0.0.1:1/nothing")
    exec(compile(runner.LEFT_SCRIPT, "LEFT_SCRIPT", "exec"), {"__name__": "__main__"})
    return capsys.readouterr().out.splitlines()


_OTHER_SERVER = "this is another server, or it has restarted since, so it can't be checked"


@pytest.mark.parametrize("there", [True, False])
@pytest.mark.parametrize("args, server, why", [
    ([NAME], {}, "no single identity was recorded for it, so it can't be checked"),    # always, even if the name isn't there
    ([LINE], {"system": SYSTEM + 1}, _OTHER_SERVER),
    ([LINE], {"started": STARTED + timedelta(microseconds=1)}, _OTHER_SERVER),
])
def test_what_can_not_be_checked_is_always_reported(runner, monkeypatch, capsys, args, server, why, there):
    assert _run_script(runner, monkeypatch, capsys, args, there=there, **server) == [f"left {NAME}: {why}"]


def test_nothing_is_said_only_if_the_same_server_no_longer_has_it(runner, monkeypatch, capsys):
    assert _run_script(runner, monkeypatch, capsys, [LINE]) == [f"left {NAME}: its name or its oid is still there"]
    assert _run_script(runner, monkeypatch, capsys, [LINE], there=False) == []
    local = STARTED.astimezone(timezone(timedelta(hours=1)))
    assert _run_script(runner, monkeypatch, capsys, [LINE], there=False, started=local) == [], "the same moment in another time zone"


def test_what_conftest_records_is_what_the_runner_reads(runner, run_database_guards, monkeypatch, capsys, tmp_path):
    record = tmp_path / "databases.txt"
    record.write_text(NAME + "\n", encoding="utf-8")
    monkeypatch.setenv("MESHY_TEST_DB_RECORD", str(record))
    run_database_guards.record((NAME, 16384, SYSTEM, STARTED))
    args, odd = runner.recorded_databases(record.read_text(encoding="utf-8"))
    assert (args, odd) == ([LINE], [])
    assert _run_script(runner, monkeypatch, capsys, args, there=False) == []


def test_every_problem_names_the_database(runner, monkeypatch, tmp_path):
    record = tmp_path / "databases.txt"
    record.write_text(f"{NAME}\n{LINE}\n{OTHER}\nsomething else\n", encoding="utf-8")
    answer = types.SimpleNamespace(returncode=0, stderr=b"", stdout=f"left {OTHER}: a reason\n".encode())
    asked = []
    monkeypatch.setattr(runner.subprocess, "run", lambda cmd, **_kwargs: asked.append(cmd) or answer)
    problem = runner.left_run_databases(str(record))
    assert asked[0][-2:] == [LINE, OTHER]
    assert f"the run's database {OTHER}: a reason" in problem and "something else" in problem and NAME not in problem
    answer.returncode, answer.stderr = 1, b"it failed"
    problem = runner.left_run_databases(str(record))
    assert f"checking them failed (it failed): {NAME}, {OTHER}" in problem
    for failure in (OSError("no"), ValueError("a NUL"), runner.subprocess.TimeoutExpired("x", 1)):
        def fails(*_args, _failure=failure, **_kwargs):
            raise _failure
        monkeypatch.setattr(runner.subprocess, "run", fails)
        assert f"couldn't be checked ({type(failure).__name__}): {NAME}, {OTHER}" in runner.left_run_databases(str(record))


def test_a_record_that_can_not_be_read_is_reported_and_a_missing_one_is_not(runner, tmp_path):
    bad = tmp_path / "bad.txt"
    bad.write_bytes(NAME.encode() + b"\n\xff\xfe\n")
    assert "can't be read, so its databases may be left (UnicodeDecodeError)" in runner.left_run_databases(str(bad))
    assert "can't be read" in runner.left_run_databases(str(tmp_path)), "a folder"
    assert runner.left_run_databases(str(tmp_path / "missing.txt")) is None
