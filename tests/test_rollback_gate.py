"""A deploy refuses to roll the schema forward when it could not roll it back (E03).

BACKGROUND (docs/ISSUE-RESOLUTION-MAP.md, "rollback leaves the DB migrated"; V1-DESIGN-RULES D):
a rollback restored the previous image and left the schema migrated, because there were no
down-migrations. The rule: the deploy must be able to roll the database back, or must refuse
to roll forward.

At 8caac46 `apps/core/sqlmigrate.py` applied forward only, and one down script existed
(sql_meshychat/down/014, run by hand or by tests/test_signed_bytes_down.py). Nothing refused a
pending migration that had no way back.

THE GATE (apps/core/rollback.py), on every apply path that iterates the declared sets
(`schema_sets.apply_all`, so `sqlmigrate.py` and the test provisioning) and on the single-set
CLI path. A pending migration may be applied when ANY of these holds:
  * the database is fresh (no ledger row in any set): the way back is to drop it;
  * every pending migration has a down script, `<set>/down/<same stem>_down.sql`;
  * the operator names a verified backup (`--rollback-backup MANIFEST`, tools/backup) taken
    of THIS database at its CURRENT schema, and not older than a day: the way back is the
    restore.
Otherwise it refuses, names the versions without a down script, and applies nothing.

`sqlmigrate.py --rollback-to SET:VERSION` runs the down scripts newest first, each in its own
transaction with its ledger row, and refuses the whole plan, before running any of it, when a
version in the range has no down script.

Every down script is also held to what it claims: applying the migration and then its down
script must give back the catalog the migration found (test_every_down_script_restores...),
except the objects its `-- KEEPS:` header names.

Run:  .venv/Scripts/python.exe -m pytest tests/test_rollback_gate.py -q
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from apps.core import migrationscript, schema_sets, sqlmigrate  # noqa: E402

DSN = os.environ.get("MESHY_TEST_DSN",
                     "postgresql://meshychat_owner:change-me@127.0.0.1:5434/meshy_django")
DIVERGENCE = "meshychat"

PROBE_998 = b"CREATE TABLE rollback_probe_998 (x int);\n"
PROBE_998_DOWN = b"DROP TABLE rollback_probe_998;\n"
PROBE_999 = b"CREATE TABLE rollback_probe_999 (x int);\n"
PROBE_999_DOWN = b"DROP TABLE rollback_probe_999;\n"


def _admin() -> str:
    return DSN.rsplit("/", 1)[0] + "/postgres"


def _dsn_for(name: str) -> str:
    return DSN.rsplit("/", 1)[0] + "/" + name


def _drop(name: str) -> None:
    with psycopg.connect(_admin(), autocommit=True) as c:
        c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                  "WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        c.execute(f'DROP DATABASE IF EXISTS "{name}"')


@pytest.fixture(scope="module")
def migrated_template():
    """A fully migrated database nothing stays connected to, cloned per test."""
    name = f"meshy_rbgate_tpl_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    with psycopg.connect(_admin(), autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    try:
        with psycopg.connect(_dsn_for(name)) as conn:
            schema_sets.apply_all(conn, verbose=False)
            schema_sets.assert_schema_complete(conn)
        yield name
    finally:
        _drop(name)


@pytest.fixture()
def in_service(migrated_template):
    """A database in service: every set applied, ledgers populated."""
    name = f"meshy_rbgate_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    with psycopg.connect(_admin(), autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}" TEMPLATE "{migrated_template}"')
    try:
        yield _dsn_for(name)
    finally:
        _drop(name)


@pytest.fixture()
def fresh():
    name = f"meshy_rbgate_fresh_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    with psycopg.connect(_admin(), autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    try:
        yield _dsn_for(name)
    finally:
        _drop(name)


def _divergence_copy(tmp_path: Path, extra: dict[str, bytes]) -> Path:
    """sql_meshychat/ copied byte for byte (so its checksums match the ledger), plus probes."""
    src = next(s.sql_dir for s in schema_sets.SETS if s.name == DIVERGENCE)
    dst = tmp_path / "sql_meshychat"
    shutil.copytree(src, dst)
    for rel, body in extra.items():
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        (dst / rel).write_bytes(body)
    return dst


def _use(monkeypatch, sql_dir: Path) -> None:
    sets = tuple(dataclasses.replace(s, sql_dir=sql_dir) if s.name == DIVERGENCE else s
                 for s in schema_sets.SETS)
    monkeypatch.setattr(schema_sets, "SETS", sets)


def _use_base(monkeypatch, sql_dir: Path) -> None:
    sets = tuple(dataclasses.replace(s, sql_dir=sql_dir) if s.name == "base" else s
                 for s in schema_sets.SETS)
    monkeypatch.setattr(schema_sets, "SETS", sets)


def _exists(dsn: str, table: str) -> bool:
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()[0]


def _ledger(dsn: str) -> list[int]:
    with psycopg.connect(dsn) as c:
        return [r[0] for r in c.execute("SELECT version FROM meshychat_migrations "
                                        "ORDER BY version").fetchall()]


def _main(*args: str) -> int:
    try:
        return sqlmigrate.main(list(args))
    except Exception as exc:  # a refusal may arrive as an exception; either is "not 0"
        print(f"main raised {type(exc).__name__}: {exc}")
        return -1


# ------------------------------------------------------------------------------- the gate

def test_a_pending_migration_without_a_down_script_is_refused_on_a_database_in_service(
        in_service, tmp_path, monkeypatch, capsys):
    _use(monkeypatch, _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999}))
    rc = _main("--dsn", in_service)
    out = capsys.readouterr()
    assert rc != 0, "a migration with no way back was applied to a database in service"
    assert not _exists(in_service, "rollback_probe_999"), "the refusal must apply nothing"
    assert 999 not in _ledger(in_service)
    assert "999" in out.out + out.err, "the refusal must name the version"

    # The same refusal on the in-process path the test provisioning and tools use.
    with psycopg.connect(in_service) as conn, pytest.raises(Exception) as refused:
        schema_sets.apply_all(conn, verbose=False)
    assert "999" in str(refused.value)

    # Positive control, one file apart: with its down script the same migration applies.
    (tmp_path / "sql_meshychat" / "down").mkdir(exist_ok=True)
    (tmp_path / "sql_meshychat" / "down" / "999_rollback_probe_down.sql").write_bytes(
        PROBE_999_DOWN)
    assert _main("--dsn", in_service) == 0
    assert _exists(in_service, "rollback_probe_999") and 999 in _ledger(in_service)


def test_the_single_set_path_is_gated_too(in_service, tmp_path, capsys):
    sql_dir = _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999})
    rc = _main("--dsn", in_service, "--sql-dir", str(sql_dir), "--ledger", "meshychat_migrations")
    assert rc != 0 and not _exists(in_service, "rollback_probe_999")
    (sql_dir / "down").mkdir(exist_ok=True)
    (sql_dir / "down" / "999_rollback_probe_down.sql").write_bytes(PROBE_999_DOWN)
    assert _main("--dsn", in_service, "--sql-dir", str(sql_dir),
                 "--ledger", "meshychat_migrations") == 0                    # control
    assert _exists(in_service, "rollback_probe_999")


def test_a_fresh_database_needs_no_down_script(fresh, tmp_path, monkeypatch):
    """Control on the gate's scope: the fresh-install path (README step 1) must not need
    one, because the way back from a fresh install is to drop the database."""
    _use(monkeypatch, _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999}))
    assert _main("--dsn", fresh) == 0
    assert _exists(fresh, "rollback_probe_999")


def test_check_says_whether_the_deploy_would_be_refused(in_service, tmp_path, monkeypatch,
                                                        capsys):
    _use(monkeypatch, _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999}))
    assert _main("--dsn", in_service, "--check") == 1
    out = capsys.readouterr().out
    assert "refused" in out.lower() and "999" in out, out
    assert not _exists(in_service, "rollback_probe_999"), "--check applies nothing"


@pytest.mark.parametrize("change", ["removed", "crlf"])
@pytest.mark.parametrize("single", [False, True], ids=["every set", "one set"])
def test_check_judges_what_it_prepared_and_a_change_after_that_is_refused(in_service, tmp_path, monkeypatch, capsys,
                                                                         change, single):
    """Codex on #701: --check read the files again for its display, so with the only pending file removed after the
    check it printed REFUSED and still returned 0, and a file rewritten with CRLF made it raise before the gate spoke."""
    sql_dir = _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999})
    (sql_dir / "down").mkdir(exist_ok=True)
    (sql_dir / "down" / "999_rollback_probe_down.sql").write_bytes(PROBE_999_DOWN)
    args = ["--sql-dir", str(sql_dir), "--ledger", "meshychat_migrations"] if single else []
    if not single:
        _use(monkeypatch, sql_dir)
    assert _main("--dsn", in_service, "--check", *args) == 1, "control: 999 is pending, so 1"
    assert "ALLOWED" in capsys.readouterr().out, "control: with its down script the gate allows it"
    real, probe = sqlmigrate.prepare, sql_dir / "999_rollback_probe.sql"

    def then_changed(conn, **kw):
        ready = real(conn, **kw)
        if Path(kw.get("sql_dir", "")) == sql_dir:
            probe.unlink() if change == "removed" else probe.write_bytes(PROBE_999.replace(b"\n", b"\r\n"))
        return ready
    monkeypatch.setattr(sqlmigrate, "prepare", then_changed)
    assert _main("--dsn", in_service, "--check", *args) == 1
    out = capsys.readouterr()
    assert "REFUSED" in out.out and "main raised" not in out.out, out
    assert not _exists(in_service, "rollback_probe_999"), "--check applies nothing"


@pytest.mark.parametrize("change", ["removed", "crlf"])
@pytest.mark.parametrize("single", [False, True], ids=["every set", "one set"])
def test_check_refuses_when_an_applied_file_changes_after_it_was_checked(in_service, tmp_path, monkeypatch, capsys,
                                                                       change, single):
    """Codex on #701: the gate compared only the pending files, so an already-applied file rewritten or removed after
    the check still read "ALLOWED: nothing is pending", and --check returned 0."""
    sql_dir = _divergence_copy(tmp_path, {})
    args = ["--sql-dir", str(sql_dir), "--ledger", "meshychat_migrations"] if single else []
    if not single:
        _use(monkeypatch, sql_dir)
    assert _main("--dsn", in_service, "--check", *args) == 0, "control: nothing is pending"
    assert "ALLOWED" in capsys.readouterr().out
    applied_file = sorted(sql_dir.glob("*.sql"))[-1]
    real = sqlmigrate.prepare

    def then_changed(conn, **kw):
        ready = real(conn, **kw)
        if Path(kw.get("sql_dir", "")) == sql_dir:
            if change == "removed":
                applied_file.unlink()
            else:
                applied_file.write_bytes(applied_file.read_bytes().replace(b"\n", b"\r\n"))
        return ready
    monkeypatch.setattr(sqlmigrate, "prepare", then_changed)
    assert _main("--dsn", in_service, "--check", *args) == 1
    out = capsys.readouterr()
    assert "REFUSED" in out.out and "main raised" not in out.out, out


def test_a_single_set_check_on_a_ledger_that_isnt_there_creates_nothing(in_service, tmp_path):
    """Codex on #701: the single-set display read the ledger with creation on, so --check made the table."""
    (tmp_path / "empty").mkdir()
    _main("--dsn", in_service, "--check", "--sql-dir", str(tmp_path / "empty"), "--ledger", "probe_absent_ledger")
    assert not _exists(in_service, "probe_absent_ledger")


# ------------------------------------------------------------------------ the backup path

def _pg_bin() -> str | None:
    base = os.environ.get("MESHY_PG_BIN")
    if base:
        return base if any((Path(base) / n).exists() for n in ("pg_dump", "pg_dump.exe")) \
            else None
    found = shutil.which("pg_dump")
    return str(Path(found).parent) if found else None


def _backup(dsn: str, out: Path) -> Path:
    if _pg_bin() is None:
        msg = "pg_dump not found (MESHY_PG_BIN or PATH): the backup path cannot be exercised"
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail(msg)
        pytest.skip(msg)
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run([sys.executable, "-m", "tools.backup", "backup", "--dsn", dsn,
                           "--out", str(out), "--pg-bin", _pg_bin()],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr
    return Path(json.loads(proc.stdout.strip().splitlines()[-1])["manifest"])


def test_a_verified_backup_at_the_current_schema_is_a_way_back(in_service, tmp_path,
                                                               monkeypatch):
    stale = _backup(in_service, tmp_path / "bk1")

    # The schema moves on (998 has a down script, so it may), after the first backup.
    _use(monkeypatch, _divergence_copy(tmp_path / "a", {
        "998_rollback_probe.sql": PROBE_998, "down/998_rollback_probe_down.sql": PROBE_998_DOWN}))
    assert _main("--dsn", in_service) == 0

    # 999 has no down script: refused without a backup, and with one taken BEFORE 998.
    _use(monkeypatch, _divergence_copy(tmp_path / "b", {
        "998_rollback_probe.sql": PROBE_998, "down/998_rollback_probe_down.sql": PROBE_998_DOWN,
        "999_rollback_probe.sql": PROBE_999}))
    assert _main("--dsn", in_service) != 0
    assert _main("--dsn", in_service, "--rollback-backup", str(stale)) != 0, (
        "a backup taken at another schema is not a way back to this one")
    assert not _exists(in_service, "rollback_probe_999")

    # A backup whose dump changed is not a way back either.
    current = _backup(in_service, tmp_path / "bk2")
    dump = current.parent / json.loads(current.read_text("utf-8"))["dump_file"]
    original = dump.read_bytes()
    dump.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    assert _main("--dsn", in_service, "--rollback-backup", str(current)) != 0
    dump.write_bytes(original)

    # Control: the same backup, intact, taken at this schema, opens the gate.
    assert _main("--dsn", in_service, "--rollback-backup", str(current)) == 0
    assert _exists(in_service, "rollback_probe_999")


# ---------------------------------------------------------------------- rolling back

def _newest_without_down_script() -> int:
    """The newest version of the real divergence set with no down script: `--rollback-to`
    can go no lower. It was 017 at this file's base (8caac46); fin/skill-frames' 018 made it
    018 (integ/r10), and 020 and 021 above it both have down scripts. Read from the files, so
    a later landing moves it here and not in each test."""
    from apps.core import rollback
    div = next(s for s in schema_sets.SETS if s.name == DIVERGENCE)
    return max(v for v, _d, p, _c in sqlmigrate.discover(div.sql_dir)
               if rollback.down_script(p) is None)


def test_rollback_to_runs_the_down_scripts_newest_first(in_service, tmp_path, monkeypatch):
    _use(monkeypatch, _divergence_copy(tmp_path, {
        "998_rollback_probe.sql": PROBE_998, "down/998_rollback_probe_down.sql": PROBE_998_DOWN,
        "999_rollback_probe.sql": PROBE_999, "down/999_rollback_probe_down.sql": PROBE_999_DOWN}))
    assert _main("--dsn", in_service) == 0
    assert {998, 999} <= set(_ledger(in_service))

    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:998", "--check") == 0
    assert _exists(in_service, "rollback_probe_999"), "--check undoes nothing"

    floor = _newest_without_down_script()
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:{floor}") == 0
    assert not _exists(in_service, "rollback_probe_998")
    assert not _exists(in_service, "rollback_probe_999")
    assert max(_ledger(in_service)) == floor
    assert _main("--dsn", in_service) == 0, "and the migrations apply again"
    assert _exists(in_service, "rollback_probe_999")


def test_rollback_to_accepts_the_base_set_legacy_alias(in_service, capsys):
    assert _main("--dsn", in_service, "--rollback-to", "upstream:999", "--check") == 0
    output = capsys.readouterr()
    assert output.err == (
        'DEPRECATED: set name "upstream" is now "base"; the old name still works and will '
        "be removed in a later release\n"
    )
    assert "base: would undo nothing (newest first)" in output.out


def test_rollback_to_refuses_an_unknown_set_name_with_the_valid_names(in_service, capsys):
    with pytest.raises(SystemExit):
        sqlmigrate.main(["--dsn", in_service, "--rollback-to", "missing:999", "--check"])
    assert "valid names: ['base', 'meshychat']" in capsys.readouterr().err


def test_base_set_still_has_its_gate_and_down_script_rules(in_service, tmp_path, monkeypatch):
    """The base set has no floor rule, but its pending migrations still need a way back."""
    from apps.core import rollback

    base = schema_sets.resolve_set_name("base")
    assert base.name not in rollback.DOWN_REQUIRED_FROM
    assert rollback.missing_required_down_scripts(base) == []

    copied = tmp_path / "sql"
    shutil.copytree(base.sql_dir, copied)
    (copied / "999_base_rollback_probe.sql").write_bytes(PROBE_999)
    _use_base(monkeypatch, copied)
    with psycopg.connect(in_service) as conn:
        verdict = rollback.gate(conn)
    assert not verdict.allowed
    assert verdict.pending["base"] == [999]
    assert verdict.without_down["base"] == [999]


def test_rollback_refuses_the_whole_range_when_one_version_has_no_down_script(
        in_service, tmp_path, monkeypatch):
    """The real state at 8caac46: 014 has a down script and 017 does not, so rolling the
    divergence set back to 013 must refuse BEFORE running any down script. 998 (with a down
    script) sits above the gap, so a rollback that ran until it hit the gap would have
    undone 998 first: the refusal has to come from the check, not from the crash."""
    _use(monkeypatch, _divergence_copy(tmp_path, {
        "998_rollback_probe.sql": PROBE_998, "down/998_rollback_probe_down.sql": PROBE_998_DOWN}))
    assert _main("--dsn", in_service) == 0
    before = _ledger(in_service)
    assert {14, 17, 998} <= set(before), "control: all three are applied"
    rc = _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:13")
    assert rc != 0
    assert _ledger(in_service) == before, "nothing may be undone when the range has a gap"
    assert _exists(in_service, "rollback_probe_998")
    with psycopg.connect(in_service) as c:
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = "
                         "'shared_memory' AND column_name = 'signed_bytes'").fetchone()[0] == 1


# ------------------------------------------------------ down scripts outside a transaction
#
# Found on 29 Nov 2026 while reviewing two index migrations: rollback.py chose autocommit when the words INDEX
# CONCURRENTLY were anywhere in a down script, comments included. It then switched while its ledger read's transaction
# was still open, which psycopg refuses. So no such rollback could run, and no test ran one. These use the real command.

TABLE_998 = b"CREATE TABLE rollback_probe_998 (x int);\n"
TABLE_998_DOWN = b"DROP TABLE rollback_probe_998;\n"
INDEX = "rollback_probe_idx"
MAKE = b"CREATE INDEX CONCURRENTLY rollback_probe_idx ON rollback_probe_998 (x);\n"
DROP = b"DROP INDEX CONCURRENTLY IF EXISTS rollback_probe_idx;\n"
NO_TXN = b"-- no-transaction\n"


def _probes(tmp_path: Path, up_998: bytes, up_999: bytes, down_999: bytes, down_998: bytes = TABLE_998_DOWN) -> Path:
    return _divergence_copy(tmp_path, {
        "998_rollback_probe.sql": up_998, "down/998_rollback_probe_down.sql": down_998,
        "999_rollback_probe.sql": up_999, "down/999_rollback_probe_down.sql": down_999})


def _valid(dsn: str) -> bool | None:
    """Whether the probe index is there and valid; None when it isn't there."""
    with psycopg.connect(dsn) as c:
        row = c.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)", (INDEX,)).fetchone()
        return row[0] if row else None


def _run_sql(dsn: str, sql: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(sql)


@pytest.mark.parametrize("up_998, up_999, down_999, before", [
    (TABLE_998, NO_TXN + MAKE, NO_TXN + b"-- Undoes 999.\n" + DROP, None),                                  # its undo drops an index
    (TABLE_998 + MAKE.replace(b" CONCURRENTLY", b""), NO_TXN + DROP, NO_TXN + MAKE, True),      # its undo builds one
], ids=["drop", "create"])
def test_a_down_script_outside_a_transaction_really_runs_and_the_migration_applies_again(
        in_service, tmp_path, monkeypatch, up_998, up_999, down_999, before):
    _use(monkeypatch, _probes(tmp_path, up_998, up_999, down_999))
    assert _main("--dsn", in_service) == 0
    after = _valid(in_service)
    assert after != before, "control: 999 changed the index"
    for _ in range(2):                                   # there and back, twice
        assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:998") == 0
        assert _valid(in_service) == before and max(_ledger(in_service)) == 998
        assert _main("--dsn", in_service) == 0
        assert _valid(in_service) == after and max(_ledger(in_service)) == 999
    # Both kinds in one run: 999 outside a transaction, then 998 inside one.
    floor = _newest_without_down_script()
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:{floor}") == 0
    assert not _exists(in_service, "rollback_probe_998") and max(_ledger(in_service)) == floor


def test_a_comment_never_decides_how_a_down_script_runs(in_service, tmp_path, monkeypatch):
    """The words in a comment used to be enough to choose autocommit. This script is still one transaction with its
    ledger row: when its second statement fails, its first one is undone too."""
    comment = b"-- No INDEX CONCURRENTLY here.\n"
    d = _probes(tmp_path, TABLE_998, PROBE_999, comment + PROBE_999_DOWN + b"SELECT 1 / 0;\n")
    _use(monkeypatch, d)
    assert _main("--dsn", in_service) == 0
    before = _ledger(in_service)
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:998") != 0
    assert _exists(in_service, "rollback_probe_999") and _ledger(in_service) == before
    (d / "down" / "999_rollback_probe_down.sql").write_bytes(comment + PROBE_999_DOWN)
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:998") == 0, "CONTROL: without the failure it runs"
    assert not _exists(in_service, "rollback_probe_999") and max(_ledger(in_service)) == 998


@pytest.mark.parametrize("check", [False, True])
def test_one_script_that_can_not_be_run_refuses_the_whole_range_before_anything_is_undone(
        in_service, tmp_path, monkeypatch, capsys, check):
    """999 would be undone first and could be. 998's script can't be run, and only a check of the whole range sees that in time."""
    d = _probes(tmp_path, TABLE_998, PROBE_999, PROBE_999_DOWN)
    _use(monkeypatch, d)
    assert _main("--dsn", in_service) == 0
    # Only now, because the gate would have refused 998 with this down script.
    (d / "down" / "998_rollback_probe_down.sql").write_bytes(b"DROP INDEX CONCURRENTLY IF EXISTS x;\n" + TABLE_998_DOWN)
    before = _ledger(in_service)
    capsys.readouterr()
    floor = _newest_without_down_script()
    args = ("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:{floor}")
    assert _main(*args, *(["--check"] if check else [])) == 1, "with --check too, so the plan shows it beforehand"
    said = capsys.readouterr().err
    assert "REFUSED" in said and "998_rollback_probe_down.sql" in said and "999_rollback_probe_down.sql" not in said
    assert _ledger(in_service) == before and _exists(in_service, "rollback_probe_999")


def test_a_run_that_stopped_before_its_ledger_row_can_be_run_again_after_a_drop_but_not_after_a_create(
        in_service, tmp_path, monkeypatch):
    """Outside a transaction, the index can change and the ledger row can stay. Here the index is changed by hand first."""
    d = _probes(tmp_path, TABLE_998, NO_TXN + MAKE, NO_TXN + DROP)
    _use(monkeypatch, d)
    assert _main("--dsn", in_service) == 0
    _run_sql(in_service, f"DROP INDEX {INDEX}")
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:998") == 0, "IF EXISTS: it finishes the job"
    assert max(_ledger(in_service)) == 998

    assert _main("--dsn", in_service) == 0 and _valid(in_service) is True
    (d / "down" / "999_rollback_probe_down.sql").write_bytes(NO_TXN + MAKE)
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:998") != 0, "the index is there: someone must look"
    assert max(_ledger(in_service)) == 999 and _valid(in_service) is True, "nothing was recorded or changed"


def test_an_ordinary_script_after_one_outside_a_transaction_is_still_one_transaction_with_its_ledger_row(
        in_service, tmp_path, monkeypatch):
    """If autocommit stayed on after 999, 998's table would be gone while its ledger row stayed. Its ledger row can't be
    deleted here, in a separate call from its SQL, so only a transaction around both can bring the table back."""
    _use(monkeypatch, _probes(tmp_path, TABLE_998, NO_TXN + MAKE, NO_TXN + DROP))
    assert _main("--dsn", in_service) == 0
    _run_sql(in_service, "CREATE FUNCTION rollback_probe_refuse() RETURNS trigger LANGUAGE plpgsql AS "
                         "$$ BEGIN RAISE EXCEPTION 'probe: 998 stays'; END $$")
    _run_sql(in_service, "CREATE TRIGGER rollback_probe_refuse BEFORE DELETE ON meshychat_migrations FOR EACH ROW "
                         "WHEN (OLD.version = 998) EXECUTE FUNCTION rollback_probe_refuse()")
    floor = _newest_without_down_script()
    args = ("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:{floor}")
    assert _main(*args) != 0
    assert _valid(in_service) is None and max(_ledger(in_service)) == 998, "control: 999 ran, outside a transaction"
    assert _exists(in_service, "rollback_probe_998"), "998's table came back with its ledger row"
    _run_sql(in_service, "DROP TRIGGER rollback_probe_refuse ON meshychat_migrations")
    assert _main(*args) == 0, "CONTROL: without the trigger it runs"
    assert not _exists(in_service, "rollback_probe_998") and max(_ledger(in_service)) == floor


@pytest.mark.parametrize("gap", [b" ", b" /* why */ ", b" -- why\n "])
def test_a_create_can_not_take_an_invalid_index_for_the_restored_one(in_service, tmp_path, monkeypatch, capsys, gap):
    """With IF NOT EXISTS, PostgreSQL would skip the build and the version would be recorded as undone. A comment
    before IF must not hide it."""
    d = _probes(tmp_path, TABLE_998, PROBE_999, NO_TXN + MAKE)
    _use(monkeypatch, d)
    assert _main("--dsn", in_service) == 0
    _run_sql(in_service, "INSERT INTO rollback_probe_998 VALUES (1), (1)")
    with pytest.raises(psycopg.errors.UniqueViolation):
        _run_sql(in_service, MAKE.decode().replace("CREATE INDEX", "CREATE UNIQUE INDEX"))
    assert _valid(in_service) is False, "control: a failed build left an invalid index"
    args = ("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:998")
    assert _main(*args) != 0, "without IF NOT EXISTS, PostgreSQL itself refuses"
    assert max(_ledger(in_service)) == 999 and _valid(in_service) is False

    hidden = MAKE.replace(b"CONCURRENTLY ", b"CONCURRENTLY" + gap + b"IF NOT EXISTS ")
    (d / "down" / "999_rollback_probe_down.sql").write_bytes(NO_TXN + hidden)
    capsys.readouterr()
    assert _main(*args) == 1
    assert "REFUSED" in capsys.readouterr().err
    assert max(_ledger(in_service)) == 999 and _valid(in_service) is False
    _run_sql(in_service, hidden.decode())
    assert _valid(in_service) is False, "CONTROL: PostgreSQL accepts that statement, and does nothing"


def test_a_down_script_that_goes_away_is_named_in_the_refusal(in_service, tmp_path, monkeypatch, capsys):
    from apps.core import rollback
    _use(monkeypatch, _probes(tmp_path, TABLE_998, PROBE_999, PROBE_999_DOWN))
    assert _main("--dsn", in_service) == 0
    before, real = _ledger(in_service), rollback.down_script

    def found_then_gone(path):
        down = real(path)
        if down is not None and down.name.startswith("999_"):
            down.unlink()
        return down

    monkeypatch.setattr(rollback, "down_script", found_then_gone)
    capsys.readouterr()
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:998") == 1
    said = capsys.readouterr().err
    assert "REFUSED" in said and "999_rollback_probe_down.sql" in said
    assert _ledger(in_service) == before and _exists(in_service, "rollback_probe_999")


SETTING_OFF = b'SET U&"standard_conforming_str\\0069ngs" = off;\n'


@pytest.mark.parametrize("off", ["by the newer script", "for the database"])
@pytest.mark.parametrize("older, read", [
    (b"CREATE TABLE rollback_probe_text AS SELECT '\\n'::text AS t;\n", "SELECT t FROM rollback_probe_text"),
    (NO_TXN + b"CREATE INDEX CONCURRENTLY rollback_probe_idx ON rollback_probe_998 (x) WHERE x = '\\n';\n",
     "SELECT pg_get_expr(indpred, indrelid) FROM pg_index WHERE indexrelid = 'rollback_probe_idx'::regclass"),
], ids=["in a transaction", "outside one"])
def test_every_down_script_is_read_with_standard_strings(in_service, tmp_path, monkeypatch, older, read, off):
    """The check reads a backslash and an n as just that. With the setting off, PostgreSQL would read a line end."""
    with psycopg.connect(in_service, autocommit=True) as c:
        c.execute(SETTING_OFF)
        assert c.info.parameter_status("standard_conforming_strings") == "off", "control: that turns it off"
        assert c.execute("SELECT '\\n'").fetchone()[0] == "\n", "control: and it changes how strings are read"
    newest = max(_ledger(in_service))
    down_999 = PROBE_999_DOWN + (SETTING_OFF if off == "by the newer script" else b"")
    _use(monkeypatch, _probes(tmp_path, b"CREATE TABLE rollback_probe_998 (x text);\n", PROBE_999, down_999, older))
    assert _main("--dsn", in_service) == 0
    database = ("DO $$ BEGIN EXECUTE format('ALTER DATABASE %I {} standard_conforming_strings{}', "
                "current_database()); END $$")
    if off == "for the database":
        _run_sql(in_service, database.format("SET", " = off"))
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:{newest}") == 0
    assert max(_ledger(in_service)) == newest
    if off == "for the database":
        _run_sql(in_service, database.format("RESET", ""))
    with psycopg.connect(in_service) as c:
        got = c.execute(read).fetchone()[0]
    assert "\\n" in got and "\n" not in got, got


@pytest.mark.parametrize("works", [True, False])
@pytest.mark.parametrize("autocommit", [True, False])
def test_the_callers_own_string_setting_is_put_back(in_service, tmp_path, monkeypatch, autocommit, works):
    from apps.core import rollback
    _use(monkeypatch, _probes(tmp_path, TABLE_998, PROBE_999, NO_TXN + MAKE))
    assert _main("--dsn", in_service) == 0
    if not works:
        _run_sql(in_service, MAKE.decode())              # the index is there already, so the script fails
    target = next(s for s in schema_sets.SETS if s.name == DIVERGENCE)
    with psycopg.connect(in_service, autocommit=autocommit) as conn:
        conn.execute("SET standard_conforming_strings = off")
        conn.commit()
        if works:
            assert rollback.rollback(conn, target, 998) == [999]
        else:
            with pytest.raises(psycopg.errors.DuplicateTable):
                rollback.rollback(conn, target, 998)
        assert conn.autocommit is autocommit
        assert conn.info.parameter_status("standard_conforming_strings") == "off"
        assert conn.execute("SELECT '\\n'").fetchone()[0] == "\n"


def test_a_callers_set_local_does_not_become_its_session_setting(in_service, tmp_path, monkeypatch):
    from apps.core import rollback
    _use(monkeypatch, _probes(tmp_path, TABLE_998, PROBE_999, NO_TXN + MAKE))
    assert _main("--dsn", in_service) == 0
    target = next(s for s in schema_sets.SETS if s.name == DIVERGENCE)
    with psycopg.connect(in_service) as conn:
        conn.execute("SET LOCAL standard_conforming_strings = off")
        assert conn.info.parameter_status("standard_conforming_strings") == "off", "control: it's off in this transaction"
        assert rollback.rollback(conn, target, 998) == [999]
        assert conn.info.parameter_status("standard_conforming_strings") == "on"
        assert conn.execute("SELECT '\\n'").fetchone()[0] == "\\n"


@pytest.mark.parametrize("works, raised", [(True, psycopg.errors.QueryCanceled), (False, psycopg.errors.DuplicateTable)])
def test_a_setting_that_can_not_be_put_back_changes_nothing_else(in_service, tmp_path, monkeypatch, works, raised):
    """The caller's autocommit mode still comes back, and a script's own error is the one that goes on up."""
    from apps.core import rollback
    refused = []

    class Conn(psycopg.Connection):
        def execute(self, query, *args, **kwargs):
            if refused == [] and self.armed and query == "SET standard_conforming_strings = off":
                refused.append(query)
                raise psycopg.errors.QueryCanceled("probe: cancelled")
            return super().execute(query, *args, **kwargs)

    _use(monkeypatch, _probes(tmp_path, TABLE_998, PROBE_999, NO_TXN + MAKE))
    assert _main("--dsn", in_service) == 0
    if not works:
        _run_sql(in_service, MAKE.decode())              # the index is there already, so the script fails
    target = next(s for s in schema_sets.SETS if s.name == DIVERGENCE)
    with Conn.connect(in_service) as conn:
        conn.armed = False
        conn.execute("SET standard_conforming_strings = off")
        conn.commit()
        conn.armed = True
        with pytest.raises(raised):
            rollback.rollback(conn, target, 998)
        assert len(refused) == 1, "control: putting it back was tried, and it failed"
        assert conn.autocommit is False
    assert max(_ledger(in_service)) == (998 if works else 999)


def test_an_ordinary_script_is_one_transaction_on_an_autocommit_connection_too(in_service, tmp_path, monkeypatch):
    """Otherwise SET LOCAL would do nothing there, and the script and its ledger row would be committed one by one."""
    from apps.core import rollback
    d = _probes(tmp_path, TABLE_998, PROBE_999, PROBE_999_DOWN)
    _use(monkeypatch, d)
    assert _main("--dsn", in_service) == 0
    target = next(s for s in schema_sets.SETS if s.name == DIVERGENCE)
    _run_sql(in_service, "CREATE FUNCTION rollback_probe_refuse() RETURNS trigger LANGUAGE plpgsql AS "
                         "$$ BEGIN RAISE EXCEPTION 'probe: 999 stays'; END $$")
    _run_sql(in_service, "CREATE TRIGGER rollback_probe_refuse BEFORE DELETE ON meshychat_migrations FOR EACH ROW "
                         "WHEN (OLD.version = 999) EXECUTE FUNCTION rollback_probe_refuse()")
    with psycopg.connect(in_service, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="999 stays"):
            rollback.rollback(conn, target, 998)
        assert conn.autocommit is True, "the caller's mode is put back"
        assert _exists(in_service, "rollback_probe_999") and max(_ledger(in_service)) == 999
        conn.execute("DROP TRIGGER rollback_probe_refuse ON meshychat_migrations")
        assert rollback.rollback(conn, target, 998) == [999], "CONTROL: without the trigger it runs"
        assert conn.autocommit is True
    assert not _exists(in_service, "rollback_probe_999") and max(_ledger(in_service)) == 998


def test_the_gate_refuses_a_down_script_that_rollback_would_refuse(in_service, tmp_path, monkeypatch, capsys):
    """An ordinary down script with the first line copied from another one. It's there, but it's no way back."""
    from apps.core import rollback
    d = _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999,
                                    "down/999_rollback_probe_down.sql": NO_TXN + PROBE_999_DOWN})
    _use(monkeypatch, d)
    for args in ([], ["--check"]):
        capsys.readouterr()
        assert _main("--dsn", in_service, *args) != 0
        out = capsys.readouterr()
        said = out.out + out.err
        assert "REFUSED" in said and "999_rollback_probe_down.sql" in said and ONE in said
        assert not _exists(in_service, "rollback_probe_999") and 999 not in _ledger(in_service)

    # A backup that passes its checks is still a way back, and one that fails them isn't. The checks are tested above.
    for problem, allowed in (("too old", False), (None, True)):
        monkeypatch.setattr(rollback, "_backup_problem", lambda *_args, problem=problem: problem)
        with psycopg.connect(in_service) as conn:
            verdict = rollback.gate(conn, rollback_backup=tmp_path / "x.manifest.json")
        assert verdict.allowed is allowed and verdict.without_down == {DIVERGENCE: [999]}, verdict.line()
        assert "999_rollback_probe_down.sql" in verdict.line()

    (d / "down" / "999_rollback_probe_down.sql").write_bytes(PROBE_999_DOWN)
    with psycopg.connect(in_service) as conn:
        # The HQD deploy scripts look for these words (deploy/hqd/prod/test_deploycheck.ps1).
        assert rollback.gate(conn).line() == "roll-forward gate: ALLOWED: every pending migration has a down script"
    assert _main("--dsn", in_service) == 0, "CONTROL: without that line it applies"
    assert 999 in _ledger(in_service)


#: (SQL, how many statements it is). PostgreSQL returns one result for each.
SPLITS = [
    ("SELECT 1; SELECT 2", 2), ("SELECT 1;;\n;SELECT 2;", 2),
    ("SELECT 1 -- a\u2028; SELECT 2\n; SELECT 3", 2),                # U+2028 doesn't end a comment
    ("SELECT 1 -- ;\r; SELECT 2", 2),                                # a carriage return does
    ("SELECT 1 /* ; /* ; */ ; */; SELECT 2", 2), ("SELECT 4 /*/ ; */; SELECT 2", 2), ("SELECT 4 /**/; SELECT 2", 2),
    ("SELECT 1+--;\n1; SELECT 2", 2), ("SELECT 2*/*;*/3; SELECT 2", 2),
    ("SELECT ';'; SELECT ''';'", 2), ("SELECT 'a\\'; SELECT 2", 2), ("SELECT E'\\';'; SELECT 2", 2),
    ("SELECT e'\\\\'; SELECT E'a'';'", 2),
    ("SELECT E'a'\n'\\';'; SELECT 2", 2),                            # the second part is an E'' string too
    ("SELECT E'a' -- b\n -- c\n '\\';'; SELECT 2", 2), ("SELECT 'a'\n';\\'; SELECT 2", 2),
    ("SELECT N';', B'01', X'1F', U&';\\0041'; SELECT 2", 2), ("SELECT date'2026-11-29'; SELECT 2", 2),
    ('SELECT 1 AS "a;""b; "; SELECT 2', 2), ('SELECT 1 AS "--"; SELECT 2 AS "/*"', 2), ('SELECT 1 AS U&"a;"; SELECT 2', 2),
    ("SELECT $$;'$$; SELECT 2", 2), ("SELECT $a$;$$;$b$;$a$; SELECT 2", 2), ("SELECT $a$ $b$a$; SELECT 2", 2),
    ("SELECT 1 AS a$b$; SELECT 2 AS c$b$", 2),                       # no dollar quote starts inside a word
    ("SELECT 1 AS \u00e9$a$; SELECT 2 AS b$a$", 2), ("SELECT $\u00e9$;$\u00e9$; SELECT 2", 2),
    ("SELECT 1 AS x\u2028y; SELECT 2", 2),                           # U+2028 is a letter to PostgreSQL
]


@pytest.mark.parametrize("sql, count", SPLITS)
def test_statements_are_split_where_a_real_server_splits_them(in_service, sql, count):
    from apps.core import sqltokens
    with psycopg.connect(in_service, autocommit=True) as c:
        cur = c.execute(sql)
        results = 1
        while cur.nextset():
            results += 1
    assert results == count, "control: what PostgreSQL did"
    assert len(sqltokens.statements(sqltokens.tokens(sql))) == count


CONCURRENT = "CONCURRENTLY can't run in a transaction"
MARKER = "must be exactly the first line"
ONE = "exactly one statement"
OPTIONS = "a REINDEX has options that can't be checked"
HIDDEN = [b"DROP INDEX /* reason */ CONCURRENTLY IF EXISTS x;\n", b"DROP INDEX -- reason\nCONCURRENTLY IF EXISTS x;\n",
          b"DROP INDEX/* a /* b */ c */CONCURRENTLY IF EXISTS x;\n", b"REINDEX (CONCURRENTLY) TABLE meshychat_migrations;\n",
          b"REINDEX (VERBOSE, CONCURRENTLY TRUE) TABLE meshychat_migrations;\n"]
HIDDEN_OPTIONS = [b'REINDEX ("concurrently" TRUE) TABLE meshychat_migrations;\n',
                  b'REINDEX (VERBOSE FALSE, /* ) */ "concurrently") TABLE meshychat_migrations;\n',
                  b'REINDEX (U&"\\0063oncurrently") TABLE meshychat_migrations;\n']


@pytest.mark.parametrize("sql, why", [*[(sql, CONCURRENT) for sql in HIDDEN], *[(sql, OPTIONS) for sql in HIDDEN_OPTIONS]])
def test_what_a_real_server_refuses_in_a_transaction_is_refused_beforehand(in_service, tmp_path, sql, why):
    from apps.core import rollback
    with psycopg.connect(in_service) as c, pytest.raises(psycopg.errors.ActiveSqlTransaction):
        c.execute("SELECT 1")
        c.execute(sql.decode())
    path = tmp_path / "999_x_down.sql"
    path.write_bytes(sql)
    with pytest.raises(ValueError, match=why):
        rollback.down_plan(path)


# The wrong first lines are tried on an ordinary script too, so only the check of that line can refuse it.
@pytest.mark.parametrize("body, why", [
    *[(sql, CONCURRENT) for sql in [DROP, b"-- a comment\n" + DROP, MAKE, PROBE_999_DOWN + DROP,
                                    b"REFRESH MATERIALIZED VIEW CONCURRENTLY m; DROP INDEX CONCURRENTLY view;\n"]],
    *[(first + sql, MARKER) for sql in (PROBE_999_DOWN, DROP) for first in [
        b"-- a comment\n" + NO_TXN, b" " + NO_TXN, b"\n" + NO_TXN, b"--no-transaction\n", b"-- NO-TRANSACTION\n",
        b"-- no-transaction \n", b"-- no-transaction: because\n", NO_TXN + NO_TXN, b"SELECT 1; -- no-transaction\n"]],
    *[(b"\xef\xbb\xbf" + sql, "byte order mark") for sql in (NO_TXN + PROBE_999_DOWN, NO_TXN + DROP, PROBE_999_DOWN)],
    *[(sql, "carriage return") for sql in (NO_TXN.replace(b"\n", b"\r") + DROP, NO_TXN + DROP + b"\r", PROBE_999_DOWN + b"\r")],
    *[(NO_TXN + sql, ONE) for sql in [
        b"", b"-- nothing else\n", b";;\n", b"DROP TABLE t;\n", DROP + DROP, DROP + b"SELECT 1;\n",
        DROP + b"DELETE FROM meshychat_migrations WHERE version = 999;\n", DROP.replace(b"IF EXISTS ", b""),
        DROP.replace(b"rollback_probe_idx", b""), MAKE.replace(b"CONCURRENTLY", b"CONCURRENTLY IF NOT EXISTS"),
        MAKE.replace(b"CONCURRENTLY", b"CONCURRENTLY/**/IF NOT EXISTS"),
        MAKE.replace(b"CONCURRENTLY", b"CONCURRENTLY -- x\nIF NOT EXISTS"), MAKE.replace(b"rollback_probe_idx ", b""),
        b"CREATE INDEX x ON t (x);\n", b"REINDEX INDEX CONCURRENTLY x;\n",
        b"SELECT 1 /* DROP INDEX CONCURRENTLY IF EXISTS x */;\n", b"SELECT 'DROP INDEX CONCURRENTLY IF EXISTS x';\n",
        # Codex's case: to PostgreSQL, only SELECT 1 is left.
        "-- a\u2028DROP INDEX CONCURRENTLY IF EXISTS x;\n/*\n-- */ SELECT 1;\n".encode()]],
    *[(sql, "is not closed") for sql in (b"SELECT 'a;\n", b"SELECT E'\\';\n", b'SELECT "a;\n', b"/* /* */\n", b"SELECT $a$ $$;\n")],
    *[(sql, OPTIONS) for sql in (b"REINDEX (VERBOSE 1) TABLE t;\n", b'REINDEX (TABLESPACE "x") TABLE t;\n', b"REINDEX (VERBOSE;\n")],
    *[(sql, "vertical tab") for sql in (NO_TXN + DROP.replace(b"INDEX ", b"INDEX\v"), PROBE_999_DOWN + b"\v")],
    (b"SELECT 1;\0", "NUL"), (b"\xff\xfe", "decode"),
])
def test_a_down_script_that_is_not_exactly_right_is_refused(tmp_path, body, why):
    from apps.core import rollback
    path = tmp_path / "999_x_down.sql"
    path.write_bytes(body)
    with pytest.raises(ValueError, match=why):
        rollback.down_plan(path)


@pytest.mark.parametrize("body, outside", [
    (PROBE_999_DOWN, False), (b"-- INDEX CONCURRENTLY\n" + PROBE_999_DOWN, False), (b"", False),
    (b"SELECT 'DROP INDEX CONCURRENTLY x';\n", False), (b'SELECT 1 AS "concurrently";\n', False),
    (b"DO $$ BEGIN RAISE NOTICE 'INDEX CONCURRENTLY; -- no-transaction'; END $$;\n", False),
    (b"REFRESH MATERIALIZED /* x */ VIEW CONCURRENTLY m;\n", False),
    (b"REINDEX (VERBOSE, VERBOSE FALSE) TABLE t;\nREINDEX TABLE \"concurrently\";\n", False),
    (b"SET standard_conforming_strings = off;\n", False),    # it can't reach another script: each one sets it first
    (NO_TXN + DROP, True), ((NO_TXN + DROP).replace(b"\n", b"\r\n"), True), (NO_TXN + DROP.rstrip(b";\n"), True),
    (NO_TXN + b"-- why; and when\n\n" + DROP.lower(), True), (NO_TXN + MAKE, True),
    (NO_TXN + MAKE.replace(b"CREATE INDEX", b"CREATE UNIQUE\n INDEX"), True),
    (NO_TXN + b'DROP INDEX CONCURRENTLY IF EXISTS "idx;archive";\n', True),
    (NO_TXN + b"DROP /* why; */ INDEX -- when;\n CONCURRENTLY IF EXISTS x;;\n", True),
    (NO_TXN + b'CREATE INDEX CONCURRENTLY "if" ON t (x);\n', True),
    (NO_TXN + b"CREATE INDEX CONCURRENTLY x ON t (x) WHERE y <> 'IF NOT EXISTS; ';\n", True),
])
def test_only_the_first_line_chooses_how_a_down_script_runs(tmp_path, body, outside):
    from apps.core import rollback
    path = tmp_path / "999_x_down.sql"
    path.write_bytes(body)
    text, chosen = rollback.down_plan(path)
    assert chosen is outside and text == body.decode().replace("\r\n", "\n")


def test_every_down_script_we_have_can_be_run():
    from apps.core import rollback
    scripts = _down_scripts()
    assert len(scripts) >= 45, "control: they were found"
    for _set_name, _version, down in scripts:
        rollback.down_plan(down)


# ------------------------------------------------------ migrations outside a transaction
#
# The same rule as for down scripts (apps/core/migrationscript.py). Before it, the words CREATE INDEX CONCURRENTLY
# anywhere in a migration made it run outside a transaction, and a DROP INDEX CONCURRENTLY never did.

def _refuse_row(dsn: str, ledger: str, version: int) -> None:
    _run_sql(dsn, "CREATE OR REPLACE FUNCTION forward_probe_refuse() RETURNS trigger LANGUAGE plpgsql AS "
                  "$$ BEGIN RAISE EXCEPTION 'probe: no ledger row'; END $$")
    _run_sql(dsn, f"CREATE TRIGGER forward_probe_refuse BEFORE INSERT ON {ledger} FOR EACH ROW "
                  f"WHEN (NEW.version = {version}) EXECUTE FUNCTION forward_probe_refuse()")


def _allow_row(dsn: str, ledger: str) -> None:
    _run_sql(dsn, f"DROP TRIGGER forward_probe_refuse ON {ledger}")


def test_a_comment_never_decides_how_a_migration_runs(in_service, tmp_path, monkeypatch):
    """When its ledger row can't be written, its table must go too. With the comment, it used to stay."""
    _use(monkeypatch, _probes(tmp_path, TABLE_998, b"-- No CREATE INDEX CONCURRENTLY here.\n" + PROBE_999, PROBE_999_DOWN))
    _refuse_row(in_service, "meshychat_migrations", 999)
    assert _main("--dsn", in_service) != 0
    assert max(_ledger(in_service)) == 998, "control: 998 was applied, so 999 was reached"
    assert not _exists(in_service, "rollback_probe_999")
    _allow_row(in_service, "meshychat_migrations")
    assert _main("--dsn", in_service) == 0, "CONTROL: with its row allowed, it applies"
    assert _exists(in_service, "rollback_probe_999") and max(_ledger(in_service)) == 999


def test_a_drop_that_stopped_before_its_ledger_row_can_be_run_again(in_service, tmp_path, monkeypatch):
    plain = MAKE.replace(b" CONCURRENTLY", b"")
    _use(monkeypatch, _probes(tmp_path, TABLE_998 + plain, NO_TXN + DROP, NO_TXN + MAKE))
    _refuse_row(in_service, "meshychat_migrations", 999)
    assert _main("--dsn", in_service) != 0
    assert _valid(in_service) is None and max(_ledger(in_service)) == 998, "the index is gone, the row isn't there"
    _allow_row(in_service, "meshychat_migrations")
    assert _main("--dsn", in_service) == 0, "IF EXISTS: it finishes the job"
    assert max(_ledger(in_service)) == 999


def test_a_create_that_stopped_before_its_ledger_row_stops_at_its_index(in_service, tmp_path, monkeypatch):
    _use(monkeypatch, _probes(tmp_path, TABLE_998, NO_TXN + MAKE, NO_TXN + DROP))
    _refuse_row(in_service, "meshychat_migrations", 999)
    assert _main("--dsn", in_service) != 0
    assert _valid(in_service) is True and max(_ledger(in_service)) == 998, "the index is there, its row isn't"
    _allow_row(in_service, "meshychat_migrations")
    assert _main("--dsn", in_service) != 0, "someone must look at that index first"
    assert _valid(in_service) is True and max(_ledger(in_service)) == 998, "nothing was recorded or changed"
    _run_sql(in_service, f"DROP INDEX {INDEX}")
    assert _main("--dsn", in_service) == 0, "CONTROL: without it, the migration applies"
    assert _valid(in_service) is True and max(_ledger(in_service)) == 999


def test_one_bad_migration_in_the_second_set_leaves_the_first_set_unapplied(in_service, tmp_path, monkeypatch, capsys):
    base = schema_sets.resolve_set_name("base")
    assert [s.name for s in schema_sets.SETS] == ["base", DIVERGENCE], "control: the bad file is in the second set"
    copied = tmp_path / "sql"
    shutil.copytree(base.sql_dir, copied)
    (copied / "down").mkdir(exist_ok=True)
    (copied / "999_base_probe.sql").write_bytes(PROBE_999)
    (copied / "down" / "999_base_probe_down.sql").write_bytes(PROBE_999_DOWN)
    _use_base(monkeypatch, copied)
    d = _probes(tmp_path, TABLE_998, MAKE, NO_TXN + DROP)               # its first line is missing
    _use(monkeypatch, d)
    before = _ledger(in_service)

    def nothing_was_applied():
        assert not _exists(in_service, "rollback_probe_999") and not _exists(in_service, "rollback_probe_998")
        assert _ledger(in_service) == before

    for args in ([], ["--check"]):
        capsys.readouterr()
        assert _main("--dsn", in_service, *args) == 1
        out = capsys.readouterr()
        assert "REFUSED, nothing applied" in out.err and "999_rollback_probe.sql" in out.err
        assert "ALLOWED" not in out.out + out.err, "a deploy script must not find the gate's go-ahead"
        nothing_was_applied()
    with psycopg.connect(in_service) as conn, pytest.raises(migrationscript.MigrationRefused):
        schema_sets.apply_all(conn, verbose=False, gate_checked=True)
    nothing_was_applied()

    (d / "999_rollback_probe.sql").write_bytes(NO_TXN + MAKE)
    assert _main("--dsn", in_service) == 0, "CONTROL: with its first line, all of them apply"
    assert _exists(in_service, "rollback_probe_999") and _valid(in_service) is True
    assert max(_ledger(in_service)) == 999


@pytest.mark.parametrize("works", [True, False])
@pytest.mark.parametrize("autocommit", [True, False])
def test_migrate_puts_the_callers_own_settings_back(in_service, tmp_path, autocommit, works):
    up = MAKE if works else MAKE.replace(b"rollback_probe_998", b"no_such_table")
    d = _probes(tmp_path, TABLE_998, NO_TXN + up, NO_TXN + DROP)
    with psycopg.connect(in_service, autocommit=autocommit) as conn:
        conn.execute("SET standard_conforming_strings = off")
        conn.commit()
        if works:
            summary = sqlmigrate.migrate(conn, sql_dir=d, ledger="meshychat_migrations", verbose=False)
            assert summary["versions"] == [998, 999]
        else:
            with pytest.raises(psycopg.errors.UndefinedTable):
                sqlmigrate.migrate(conn, sql_dir=d, ledger="meshychat_migrations", verbose=False)
        assert conn.autocommit is autocommit
        assert conn.info.parameter_status("standard_conforming_strings") == "off"
        assert conn.execute("SELECT '\\n'").fetchone()[0] == "\n"
    assert max(_ledger(in_service)) == (999 if works else 998)


def test_every_migration_is_read_with_standard_strings(in_service, tmp_path, monkeypatch):
    _use(monkeypatch, _probes(tmp_path, TABLE_998 + SETTING_OFF,
                              b"CREATE TABLE rollback_probe_text AS SELECT '\\n'::text AS t;\n", b"DROP TABLE rollback_probe_text;\n"))
    assert _main("--dsn", in_service) == 0
    with psycopg.connect(in_service) as c:
        assert c.execute("SELECT t FROM rollback_probe_text").fetchone()[0] == "\\n", "a backslash and an n"


@pytest.mark.parametrize("entry", ["main", "apply_all"])
def test_a_file_replaced_after_every_set_was_checked_does_not_run(in_service, tmp_path, monkeypatch, entry):
    """The second set's file is replaced once the first set is applied. What was checked still runs, and is recorded."""
    base = schema_sets.resolve_set_name("base")
    copied = tmp_path / "sql"
    shutil.copytree(base.sql_dir, copied)
    (copied / "down").mkdir(exist_ok=True)
    (copied / "999_base_probe.sql").write_bytes(b"CREATE TABLE rollback_probe_base (x int);\n")
    (copied / "down" / "999_base_probe_down.sql").write_bytes(b"DROP TABLE rollback_probe_base;\n")
    _use_base(monkeypatch, copied)
    d = _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999, "down/999_rollback_probe_down.sql": PROBE_999_DOWN})
    _use(monkeypatch, d)
    real, replaced = psycopg.connect, []

    class Cursor(psycopg.Cursor):
        """Replaces the second set's file when the first set's new migration runs, so this also works on older code."""
        def execute(self, query, *args, **kwargs):
            result = super().execute(query, *args, **kwargs)
            if not replaced and str(query).startswith("CREATE TABLE rollback_probe_base"):
                replaced.append(True)
                (d / "999_rollback_probe.sql").write_bytes(b"CREATE TABLE rollback_probe_replaced (x int);\n")
            return result

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: real(*args, cursor_factory=Cursor, **kwargs))
    if entry == "main":
        assert _main("--dsn", in_service) == 0
    else:
        with psycopg.connect(in_service) as conn:
            schema_sets.apply_all(conn, verbose=False)
    assert replaced and _exists(in_service, "rollback_probe_base"), "control: it was replaced when the first set ran"
    assert _exists(in_service, "rollback_probe_999") and not _exists(in_service, "rollback_probe_replaced")
    with psycopg.connect(in_service) as c:
        recorded = c.execute("SELECT checksum FROM meshychat_migrations WHERE version = 999").fetchone()[0]
    assert bytes(recorded) == hashlib.sha384(PROBE_999).digest()


@pytest.mark.parametrize("change", ["removed", "replaced", "added", "ledger"])
@pytest.mark.parametrize("entry", ["main", "one set", "apply_all"])
def test_the_gate_decides_about_exactly_what_will_be_applied(in_service, tmp_path, monkeypatch, capsys, entry, change):
    """Something changes after the migrations are read, before the gate looks. With the only pending file removed, the
    gate used to say that nothing was pending, and the file was still applied, with no way back."""
    from apps.core import rollback
    files = {"999_rollback_probe.sql": PROBE_999}
    if change != "removed":
        files["down/999_rollback_probe_down.sql"] = PROBE_999_DOWN
    d = _divergence_copy(tmp_path, files)
    _use(monkeypatch, d)
    real, changed = sqlmigrate.prepare, []

    def prepare_then_change(conn, **kwargs):
        ready = real(conn, **kwargs)
        if not changed and ready.ledger == "meshychat_migrations":
            changed.append([version for version, *_ in ready.todo])
            if change == "removed":
                (d / "999_rollback_probe.sql").unlink()
            elif change == "replaced":
                (d / "999_rollback_probe.sql").write_bytes(PROBE_999 + b"-- changed\n")
            elif change == "added":
                (d / "998_rollback_probe.sql").write_bytes(TABLE_998)
                (d / "down" / "998_rollback_probe_down.sql").write_bytes(TABLE_998_DOWN)
            else:
                _run_sql(in_service, "INSERT INTO meshychat_migrations (version, description, success, checksum, "
                                     "execution_time) VALUES (997, 'another run', true, ''::bytea, 0)")
        return ready

    monkeypatch.setattr(sqlmigrate, "prepare", prepare_then_change)

    def run():
        if entry == "apply_all":
            with psycopg.connect(in_service) as conn:
                schema_sets.apply_all(conn, verbose=False)
            return 0
        return _main("--dsn", in_service, *(
            ["--sql-dir", str(d), "--ledger", "meshychat_migrations"] if entry == "one set" else []))

    capsys.readouterr()
    if entry == "apply_all":
        with pytest.raises(rollback.RollForwardRefused, match="changed after the migrations were checked"):
            run()
    else:
        assert run() == 1
        out = capsys.readouterr()
        assert "REFUSED, nothing applied" in out.err and "changed after the migrations were checked" in out.err
        assert "ALLOWED" not in out.out + out.err
    assert changed == [[999]], "control: 999 was what would have been applied"
    assert not _exists(in_service, "rollback_probe_999") and not _exists(in_service, "rollback_probe_998")
    assert not {998, 999} & set(_ledger(in_service))
    assert run() == 0, "CONTROL: when nothing changes, it applies what is there"
    assert _exists(in_service, "rollback_probe_999") is (change != "removed")


def test_the_gate_refuses_plans_of_other_sets(in_service):
    from apps.core import rollback
    with psycopg.connect(in_service) as conn:
        prepared = schema_sets.prepare_all(conn)
        assert rollback.gate(conn, prepared=prepared).allowed, "control"
        for wrong in (prepared[:1], prepared[::-1], []):
            assert "not those of these sets" in rollback.gate(conn, prepared=wrong).reason


def test_migrate_itself_checks_every_file_before_the_first_one_runs(in_service, tmp_path):
    """Called directly, so no other check can refuse the second file."""
    hidden = MAKE.replace(b"CONCURRENTLY", b"CONCURRENTLY IF NOT EXISTS")
    d = _probes(tmp_path, TABLE_998, NO_TXN + hidden, NO_TXN + DROP)
    before = _ledger(in_service)
    with psycopg.connect(in_service) as conn, pytest.raises(migrationscript.MigrationRefused, match="999_rollback_probe.sql"):
        sqlmigrate.migrate(conn, sql_dir=d, ledger="meshychat_migrations", verbose=False)
    assert not _exists(in_service, "rollback_probe_998") and _ledger(in_service) == before
    (d / "999_rollback_probe.sql").write_bytes(NO_TXN + MAKE)
    with psycopg.connect(in_service) as conn:
        assert sqlmigrate.migrate(conn, sql_dir=d, ledger="meshychat_migrations", verbose=False)["versions"] == [998, 999]


def test_nothing_is_applied_when_the_ledger_changed_after_the_check(in_service, tmp_path):
    d = _divergence_copy(tmp_path, {"998_rollback_probe.sql": TABLE_998})
    with psycopg.connect(in_service) as conn:
        ready = sqlmigrate.prepare(conn, sql_dir=d, ledger="meshychat_migrations")
        assert [version for version, *_ in ready.todo] == [998], "control: it was pending"
        _run_sql(in_service, "INSERT INTO meshychat_migrations (version, description, success, checksum, execution_time) "
                             "VALUES (997, 'another run', true, ''::bytea, 0)")
        with pytest.raises(migrationscript.MigrationRefused, match="the ledger changed"):
            sqlmigrate.apply_prepared(conn, ready, verbose=False)
    assert not _exists(in_service, "rollback_probe_998") and max(_ledger(in_service)) == 997


def test_an_ordinary_migration_keeps_the_callers_open_transaction(in_service, tmp_path):
    """What the caller did in it is undone, or committed, together with the migration."""
    d = _divergence_copy(tmp_path, {"998_rollback_probe.sql": TABLE_998})
    staged = "CREATE TABLE rollback_probe_staged (x int)"
    _refuse_row(in_service, "meshychat_migrations", 998)
    with psycopg.connect(in_service) as conn:
        conn.execute(staged)
        with pytest.raises(psycopg.errors.RaiseException, match="no ledger row"):
            sqlmigrate.migrate(conn, sql_dir=d, ledger="meshychat_migrations", verbose=False)
    assert not _exists(in_service, "rollback_probe_staged") and not _exists(in_service, "rollback_probe_998")
    _allow_row(in_service, "meshychat_migrations")
    with psycopg.connect(in_service) as conn:
        conn.execute(staged)
        sqlmigrate.migrate(conn, sql_dir=d, ledger="meshychat_migrations", verbose=False)
        conn.rollback()
    assert _exists(in_service, "rollback_probe_staged") and _exists(in_service, "rollback_probe_998"), "committed together"


def test_a_first_migration_that_fails_leaves_no_ledger_table(fresh, tmp_path):
    (tmp_path / "001_bad.sql").write_bytes(b"SELECT 1 / 0;\n")
    with psycopg.connect(fresh) as conn, pytest.raises(psycopg.errors.DivisionByZero):
        sqlmigrate.migrate(conn, sql_dir=tmp_path, ledger="probe_migrations", verbose=False)
    assert not _exists(fresh, "probe_migrations")
    (tmp_path / "001_bad.sql").write_bytes(b"SELECT 1;\n")
    with psycopg.connect(fresh) as conn:
        sqlmigrate.migrate(conn, sql_dir=tmp_path, ledger="probe_migrations", verbose=False)
    assert _exists(fresh, "probe_migrations"), "CONTROL: one that works does"


def test_105_is_one_transaction_with_its_ledger_row_on_a_new_database(fresh):
    """Only its comments name CREATE INDEX CONCURRENTLY. That made it run outside a transaction."""
    base = schema_sets.resolve_set_name("base")

    def migrate(upto):
        with psycopg.connect(fresh) as conn:
            versions = sqlmigrate.migrate(conn, sql_dir=base.sql_dir, ledger=base.ledger, verbose=False, upto=upto)["versions"]
            return versions, conn.execute("SHOW lock_timeout").fetchone()[0]

    def state():
        with psycopg.connect(fresh) as c:
            return c.execute("SELECT to_regprocedure('meshy_jsonb_values_text(jsonb)') IS NOT NULL, "
                             f"EXISTS (SELECT 1 FROM {base.ledger} WHERE version = 105)").fetchone()

    assert migrate(104)[0][-1] == 104 and state() == (False, False)
    _refuse_row(fresh, base.ledger, 105)
    with pytest.raises(psycopg.errors.RaiseException, match="no ledger row"):
        migrate(105)
    assert state() == (False, False), "its function went with its ledger row"
    _allow_row(fresh, base.ledger)
    assert migrate(105) == ([105], "5s"), "its SET lock_timeout still lasts for the connection, as before"
    assert state() == (True, True)
    assert migrate(106)[0] == [106], "and 106 still builds its index"


# ------------------------------------------------------------------ the down scripts

def _catalog(dsn: str, keep: set[str]) -> dict[str, list]:
    """The schema as the catalog states it, one list per kind, minus kept tables. An
    instrument independent of the scripts: nothing here reads a .sql file.

    It reads every kind a migration here can change (review 2026-09-25, finding 1: column
    ACLs, a trigger's enabled state, view definitions, types, rules, comments, default and
    schema privileges, owners and storage options were not read, so a down script that left
    one of them changed passed). ROUND_TRIP_BLIND_SPOTS below holds a probe for each."""
    q = {
        # First column of every kind: the TABLE the row belongs to (an index's table, not
        # the index), so a kept table takes its indexes and policies with it by identity
        # rather than by a name prefix Postgres may have truncated.
        "relations": "SELECT coalesce(t.relname, c.relname), c.relname, c.relkind, "
                     "c.relrowsecurity, c.relforcerowsecurity, coalesce(c.relacl::text,''), "
                     "c.relowner::regrole::text, c.relpersistence, "
                     "coalesce(c.reloptions::text,''), c.relreplident "
                     "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                     "LEFT JOIN pg_index i ON i.indexrelid=c.oid "
                     "LEFT JOIN pg_class t ON t.oid=i.indrelid WHERE n.nspname='public'",
        "columns": "SELECT table_name, column_name, data_type, is_nullable, "
                   "coalesce(column_default,''), coalesce(is_generated,'') "
                   "FROM information_schema.columns WHERE table_schema='public'",
        # pg_attribute.attacl: GRANT <privilege> (column) is invisible to relacl.
        "column_acls": "SELECT c.relname, a.attname, a.attacl::text FROM pg_attribute a "
                       "JOIN pg_class c ON c.oid=a.attrelid "
                       "WHERE c.relnamespace='public'::regnamespace AND a.attacl IS NOT NULL",
        "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
                       "FROM pg_constraint WHERE connamespace='public'::regnamespace",
        "indexes": "SELECT tablename, indexname, indexdef FROM pg_indexes "
                   "WHERE schemaname='public'",
        # tgenabled: pg_get_triggerdef leaves out whether the trigger fires (ALTER TABLE ...
        # DISABLE TRIGGER), which is the whole of what a guard trigger is for.
        "triggers": "SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid), tgenabled "
                    "FROM pg_trigger WHERE NOT tgisinternal",
        "policies": "SELECT tablename, policyname, permissive, roles::text, cmd, "
                    "coalesce(qual,''), coalesce(with_check,'') FROM pg_policies",
        "views": "SELECT c.relname, c.relkind, pg_get_viewdef(c.oid) FROM pg_class c "
                 "WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('v','m')",
        "rules": "SELECT tablename, rulename, definition FROM pg_rules "
                 "WHERE schemaname='public'",
        "functions": "SELECT p.proname, pg_get_function_identity_arguments(p.oid), "
                     "md5(pg_get_functiondef(p.oid)), coalesce(p.proacl::text,''), "
                     "p.proowner::regrole::text "
                     "FROM pg_proc p WHERE p.pronamespace='public'::regnamespace "
                     "AND p.prokind IN ('f','p')",
        # Enums, domains, ranges, base types. A table's row type and every array type come
        # and go with what they belong to; a standalone composite type is in "relations".
        "types": "SELECT t.typname, t.typtype, t.typowner::regrole::text, "
                 "coalesce(t.typacl::text,''), format_type(t.typbasetype, t.typtypmod), "
                 "t.typnotnull, coalesce(t.typdefault,''), "
                 "coalesce((SELECT string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder) "
                 "FROM pg_enum e WHERE e.enumtypid=t.oid),'') FROM pg_type t "
                 "WHERE t.typnamespace='public'::regnamespace "
                 "AND t.typtype IN ('b','d','e','r','m') AND t.typcategory <> 'A'",
        # Comments on anything user-made: the table's name first where it is a relation.
        "comments": "SELECT CASE WHEN d.classoid='pg_class'::regclass "
                    "THEN d.objoid::regclass::text ELSE '' END, "
                    "pg_describe_object(d.classoid, d.objoid, d.objsubid), d.description "
                    "FROM pg_description d WHERE d.objoid >= 16384",
        "default_acls": "SELECT defaclrole::regrole::text, defaclnamespace::text, "
                        "defaclobjtype, defaclacl::text FROM pg_default_acl",
        "schemas": "SELECT nspname, nspowner::regrole::text, coalesce(nspacl::text,'') "
                   "FROM pg_namespace WHERE left(nspname, 3) <> 'pg_' "
                   "AND nspname <> 'information_schema'",
        "extensions": "SELECT extname, extversion, extnamespace::regnamespace::text "
                      "FROM pg_extension",
    }
    out: dict[str, list] = {}
    with psycopg.connect(dsn) as c:
        for kind, sql in q.items():
            rows = [tuple(str(x) for x in r) for r in c.execute(sql).fetchall()]
            rows = [r for r in rows if r[0].removeprefix("public.") not in keep]
            out[kind] = sorted(rows)
    return out


def _down_scripts() -> list[tuple[str, int, Path]]:
    """Paired by file name here, not by the gate's own lookup, so a lookup that finds
    nothing cannot make the round-trip test below vacuous."""
    found = []
    for s in schema_sets.SETS:
        for version, _d, path, _c in sqlmigrate.discover(s.sql_dir):
            down = s.sql_dir / "down" / f"{path.stem}_down.sql"
            if down.is_file():
                found.append((s.name, version, down))
    return found


def test_there_is_a_down_script_to_hold_to_its_claim():
    """Control for the parametrised test below: it must not pass by finding nothing."""
    assert (DIVERGENCE, 14) in [(s, v) for s, v, _ in _down_scripts()]


#: What a down script's header may no longer say since the rollback gate: sqlmigrate HAS a
#: down step (`--rollback-to`, apps/core/rollback.py), and it runs the script.
_STALE_DOWN_CLAIMS = ("has no down step", "nothing runs it but an operator or tests")


def _down_header(path: Path) -> str:
    """The leading comment block, as one line of text (the claims wrap across lines)."""
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("--"):
            break
        lines.append(line[2:].strip())
    return " ".join(" ".join(lines).split())


def test_every_down_script_header_says_the_rollback_gate_runs_it():
    """Operator decision 2026-09-25, item 5: 014's, 020's and 021's headers were written before
    the rollback gate and said sqlmigrate has no down step and nothing but an operator runs
    them; `sqlmigrate.py --rollback-to` runs them now. Every down script's header names
    `--rollback-to` and makes neither stale claim. CONTROL: the stale claims are found in the
    text they came from (a header that joins its wrapped lines)."""
    downs = sorted((ROOT / "sql_meshychat" / "down").glob("*_down.sql"))
    assert len(downs) >= 4, downs
    stale = {p.name: [c for c in _STALE_DOWN_CLAIMS if c in _down_header(p)] for p in downs}
    assert {k: v for k, v in stale.items() if v} == {}, stale
    assert [p.name for p in downs if "--rollback-to" not in _down_header(p)] == []
    control = ("-- NOT A MIGRATION. It lives outside (apps/core/sqlmigrate.py\n"
               "-- globs *.sql in that directory only and has no down step), and nothing runs "
               "it but an\n-- operator or tests.\n")
    joined = " ".join(" ".join(l[2:].strip() for l in control.splitlines()).split())
    assert all(c in joined for c in _STALE_DOWN_CLAIMS), joined


def test_a_header_that_names_the_rollback_gate_beside_an_operator_is_not_stale(tmp_path):
    """Review of fin/post-r10, finding 2: main's 015 and 019 down scripts (integ/r11) say
    "nothing runs it but an operator, `sqlmigrate.py --rollback-to ...` or
    tests/test_rollback_gate.py's round trip", which is true, and the stale-claim scan
    flagged it on the merged tree because its phrase stopped at "an operator". The stale
    claim is the operator-or-tests one that leaves the gate out. The header below is 015's,
    verbatim (origin/main 6d70836). CONTROL: 014's pre-gate header, verbatim (6663950),
    is still flagged."""
    true_015 = (
        "-- DOWN SCRIPT for sql_meshychat/015_namespace_permission_predicate.sql (divergence"
        " 040, slice\n"
        "-- 3; written at its integration, integ/r11).\n"
        "--\n"
        "-- NOT A MIGRATION. It lives outside sql_meshychat/'s migrate set"
        " (apps/core/sqlmigrate.py\n"
        "-- globs *.sql in that directory only), and nothing runs it but an operator,"
        " `sqlmigrate.py\n"
        "-- --rollback-to meshychat:14` (apps/core/rollback.py) or"
        " tests/test_rollback_gate.py's round\n"
        "-- trip.\n"
        "\n"
        "SET LOCAL lock_timeout = '5s';\n")
    stale_014 = (
        "-- NOT A MIGRATION. It lives outside sql_meshychat/'s migrate set"
        " (apps/core/sqlmigrate.py\n"
        "-- globs *.sql in that directory only and has no down step), and nothing runs it"
        " but an\n"
        "-- operator or tests/test_signed_bytes_down.py. Design section 4.3.\n")
    t = tmp_path / "015_x_down.sql"
    t.write_text(true_015, encoding="utf-8")
    assert [c for c in _STALE_DOWN_CLAIMS if c in _down_header(t)] == []
    assert "--rollback-to" in _down_header(t)
    t.write_text(stale_014, encoding="utf-8")
    assert [c for c in _STALE_DOWN_CLAIMS if c in _down_header(t)] == list(_STALE_DOWN_CLAIMS)


def test_every_down_script_pairs_with_a_migration():
    from apps.core import rollback
    for s in schema_sets.SETS:
        down_dir = s.sql_dir / "down"
        ups = {p.stem for _v, _d, p, _c in sqlmigrate.discover(s.sql_dir)}
        for f in sorted(down_dir.glob("*.sql")) if down_dir.is_dir() else []:
            assert f.name.endswith("_down.sql"), f"{f}: a down script is <stem>_down.sql"
            assert f.name[:-len("_down.sql")] in ups, f"{f}: no migration named {f.stem}"
            assert rollback.down_script(s.sql_dir / (f.name[:-len("_down.sql")] + ".sql")) == f


@pytest.mark.parametrize("set_name,version,down", _down_scripts(),
                         ids=lambda v: str(v) if not isinstance(v, Path) else v.name)
def test_every_down_script_restores_the_schema_its_migration_found(set_name, version, down,
                                                                  fresh):
    _assert_round_trip(set_name, version, down, fresh)


def _assert_round_trip(set_name: str, version: int, down: Path, fresh: str) -> None:
    """Apply everything below `version`, then `version`, then its down script: the catalog
    must be what the migration found (minus what KEEPS names), and the migration must apply
    again. Reads schema_sets.SETS at call time, so a test can point a set at a copy."""
    from apps.core import rollback
    keep = rollback.kept_tables(down)
    with psycopg.connect(fresh) as conn:
        for s in schema_sets.SETS:
            if s.name == set_name:
                sqlmigrate.migrate(conn, sql_dir=s.sql_dir, ledger=s.ledger, verbose=False,
                                   upto=version - 1)
                target = s
                break
            sqlmigrate.migrate(conn, sql_dir=s.sql_dir, ledger=s.ledger, verbose=False)
    before = _catalog(fresh, keep)
    # KEEPS exempts only what the migration CREATED: a table the migration found is part of
    # the schema the down script must give back, columns, indexes, policies and all.
    found = {r[0] for r in _catalog(fresh, set())["relations"]}
    already = sorted(keep & found)
    assert not already, (
        f"{down.name}: `-- KEEPS:` names {already}, which existed before the migration ran; "
        "KEEPS may name only a table the migration created, or it hides that table's every "
        "column, index, trigger and policy from this test")
    with psycopg.connect(fresh) as conn:
        summary = sqlmigrate.migrate(conn, sql_dir=target.sql_dir, ledger=target.ledger,
                                     verbose=False, upto=version)
    assert summary["versions"] == [version]
    applied = _catalog(fresh, keep)
    assert applied != before, "control: the migration changed the catalog"
    with psycopg.connect(fresh) as conn:
        undone = rollback.rollback(conn, target, version - 1)
    assert undone == [version]
    after = _catalog(fresh, keep)
    for kind in before:
        assert after[kind] == before[kind], (
            f"{down.name} does not restore {kind}: "
            f"extra {sorted(set(after[kind]) - set(before[kind]))[:5]}, "
            f"missing {sorted(set(before[kind]) - set(after[kind]))[:5]}")
    with psycopg.connect(fresh) as conn:            # and the round trip closes
        again = sqlmigrate.migrate(conn, sql_dir=target.sql_dir, ledger=target.ledger,
                                   verbose=False, upto=version)
    assert again["versions"] == [version]


# ------------------------- every NEW migration ships a down script (operator, 2026-09-25)
#
# OPERATOR DECISION 2026-09-25: from sql_meshychat/020 on, every migration ships a down script,
# and the round trip above holds it to the catalog. The rule is keyed on the FILE, not the
# number (review finding 6): a migration needs a down script unless its stem is one of the
# frozen rollback.NO_DOWN_SCRIPT_ALLOWED (main's 001-014 and 017, and 015/016/018/019, in flight
# on branches when the operator decided). A migration without one fails here; one with a down
# script is parametrised into the round trip by construction (_down_scripts pairs every
# migration that has one), and the test checks that it was.

def test_every_migration_from_the_floor_has_a_down_script_the_round_trip_holds():
    from apps.core import rollback
    assert rollback.DOWN_REQUIRED_FROM == {DIVERGENCE: 20}, "the operator's floor is 020"
    held = {(s, v) for s, v, _ in _down_scripts()}
    for s in schema_sets.SETS:
        missing = rollback.missing_required_down_scripts(s)
        assert not missing, (
            f"{s.name}: {missing} need a down script {s.sql_dir.name}/down/<stem>_down.sql "
            f"(every migration numbered {rollback.DOWN_REQUIRED_FROM.get(s.name)} or higher "
            "ships one; README 'A deploy refuses to roll forward without a way back')")
        allowed = rollback.NO_DOWN_SCRIPT_ALLOWED.get(s.name, frozenset())
        in_rule = s.name in rollback.DOWN_REQUIRED_FROM
        for v, _d, p, _c in sqlmigrate.discover(s.sql_dir) if in_rule else []:
            if p.stem not in allowed:
                assert (s.name, v) in held, f"{s.name}:{v} is not in the round trip"


def test_the_files_allowed_no_down_script_are_frozen_below_the_floor():
    """The exemption is a closed list of files that existed when the operator decided: every
    one numbered below 020, each named once, and none of them a file main does not know
    except the four then in flight. A new entry fails here (ship a down script instead)."""
    from apps.core import rollback
    allowed = rollback.NO_DOWN_SCRIPT_ALLOWED
    assert set(allowed) == {DIVERGENCE}
    stems = allowed[DIVERGENCE]
    assert len(stems) == 19, "frozen 2026-09-25: 001-019, one file each; add nothing"
    assert sorted(int(s[:3]) for s in stems) == list(range(1, 20))
    on_disk = {p.stem for _v, _d, p, _c in sqlmigrate.discover(
        next(s.sql_dir for s in schema_sets.SETS if s.name == DIVERGENCE))}
    in_flight = {"015_namespace_permission_predicate", "016_hub_connections_presence",
                 "018_skill_call_notify_triggers", "019_capability_revocation"}
    assert stems - on_disk <= in_flight, sorted(stems - on_disk - in_flight)


def test_the_rule_names_a_migration_without_a_down_script_whatever_its_number(tmp_path):
    """Positive control for the test above, on a set of probes (no database): a frozen file
    needs no down script, a NEW file below the floor (019_b) or above it (021_d) is named,
    020 with one passes, and a set outside the rule is never asked."""
    from apps.core import rollback
    d = tmp_path / "sql_meshychat"
    (d / "down").mkdir(parents=True)
    for name in ("001_write_side_ownership.sql", "018_skill_call_notify_triggers.sql",
                 "019_b.sql", "020_c.sql", "021_d.sql"):
        (d / name).write_bytes(b"SELECT 1;\n")
    (d / "down" / "020_c_down.sql").write_bytes(b"SELECT 1;\n")
    div = next(s for s in schema_sets.SETS if s.name == DIVERGENCE)
    assert rollback.missing_required_down_scripts(dataclasses.replace(div, sql_dir=d)) \
        == [19, 21]
    (d / "down" / "021_d_down.sql").write_bytes(b"SELECT 1;\n")
    (d / "down" / "019_b_down.sql").write_bytes(b"SELECT 1;\n")
    assert rollback.missing_required_down_scripts(dataclasses.replace(div, sql_dir=d)) == []
    (d / "down" / "020_c_down.sql").unlink()
    assert rollback.missing_required_down_scripts(dataclasses.replace(div, sql_dir=d)) == [20]
    other = next(s for s in schema_sets.SETS if s.name != DIVERGENCE)
    assert rollback.missing_required_down_scripts(dataclasses.replace(other, sql_dir=d)) == []


def test_a_new_migration_below_the_floor_needs_a_down_script_too(tmp_path):
    """Review 2026-09-25, finding 6: the floor was a NUMBER, and a new migration could take a
    free number below it (sqlmigrate applies pending migrations out of order) and ship
    without a down script. The rule is keyed on the FILE: a migration needs a down script
    unless it is one of the files named when the operator decided.

    Since integ/r11 no number below the floor is free (fin/biscuit's 015 and 019 landed), so
    the new file below it takes 015's number in a copy that leaves 015's file out, as a branch
    renumbering onto a gap would: the number is one the list names, the file is not."""
    from apps.core import rollback
    div = next(s for s in schema_sets.SETS if s.name == DIVERGENCE)
    # 020 itself is taken since integ/r9 (020_grants_list_indexes, which has a down script),
    # so the file above the floor takes the next free number instead (022 on integ/r10).
    above = max(v for v, _d, _p, _c in sqlmigrate.discover(div.sql_dir)) + 1
    assert above > rollback.DOWN_REQUIRED_FROM[DIVERGENCE]
    d = _divergence_copy(tmp_path, {"015_new_feature.sql": b"SELECT 1;\n",
                                    f"{above:03d}_new_feature.sql": b"SELECT 1;\n"})
    for gone in ("015_namespace_permission_predicate.sql",
                 "down/015_namespace_permission_predicate_down.sql"):
        (d / gone).unlink(missing_ok=True)
    assert "015_namespace_permission_predicate" in rollback.NO_DOWN_SCRIPT_ALLOWED[DIVERGENCE]
    assert rollback.missing_required_down_scripts(dataclasses.replace(div, sql_dir=d)) \
        == [15, above]
    (d / "down" / "015_new_feature_down.sql").write_bytes(b"SELECT 1;\n")      # control
    assert rollback.missing_required_down_scripts(dataclasses.replace(div, sql_dir=d)) \
        == [above]


PROBE_900 = (b"CREATE TABLE rollback_probe_900 (x int);\n"
             b"CREATE INDEX rollback_probe_900_x ON rollback_probe_900 (x);\n")


def test_the_round_trip_refuses_a_down_script_that_does_not_restore_the_schema(
        fresh, tmp_path, monkeypatch):
    """Positive control for the round trip: a probe migration whose down script drops the
    index and leaves the table fails it, naming the relation; the same probe with a down
    script that drops the table passes (the control one file apart)."""
    bad = b"DROP INDEX rollback_probe_900_x;\n"
    sql_dir = _divergence_copy(tmp_path, {"900_rollback_probe.sql": PROBE_900,
                                          "down/900_rollback_probe_down.sql": bad})
    _use(monkeypatch, sql_dir)
    down = sql_dir / "down" / "900_rollback_probe_down.sql"
    with pytest.raises(AssertionError) as refused:
        _assert_round_trip(DIVERGENCE, 900, down, fresh)
    assert "does not restore relations" in str(refused.value), refused.value
    assert "rollback_probe_900" in str(refused.value)


def test_the_round_trip_accepts_a_down_script_that_restores_the_schema(
        fresh, tmp_path, monkeypatch):
    sql_dir = _divergence_copy(tmp_path, {
        "900_rollback_probe.sql": PROBE_900,
        "down/900_rollback_probe_down.sql": b"DROP TABLE rollback_probe_900;\n"})
    _use(monkeypatch, sql_dir)
    _assert_round_trip(DIVERGENCE, 900, sql_dir / "down" / "900_rollback_probe_down.sql", fresh)


# Review 2026-09-25, finding 1: the `applied != before` control needs only ONE visible change,
# so a migration that makes a visible change AND one the catalog did not read, with a down
# script that undoes only the visible one, passed. Each probe below is exactly that shape:
# CREATE TABLE (visible, undone by the down script) plus one change of a kind `_catalog` must
# read (never undone). `setup` is an earlier probe migration, applied below 900, that makes the
# object the invisible change alters. A change that CREATES something is written the idempotent
# way (IF NOT EXISTS, OR REPLACE, DROP IF EXISTS first), as a careful migration would be, so the
# final re-apply cannot catch it by accident. The round trip must refuse every one, naming the
# kind of catalog row the down script failed to give back.
ROUND_TRIP_BLIND_SPOTS = {
    "trigger_disabled": (None, "triggers",
                         "ALTER TABLE shared_memory DISABLE TRIGGER "
                         "shared_memory_mesh_single_writer_trg;"),
    "column_grant": (None, "column_acls", "GRANT UPDATE (display_name) ON peers TO PUBLIC;"),
    "view_definition": ("CREATE VIEW rollback_probe_v AS SELECT 1 AS x;", "views",
                        "CREATE OR REPLACE VIEW rollback_probe_v AS SELECT 2 AS x;"),
    "enum_type": (None, "types", "DROP TYPE IF EXISTS rollback_probe_e; "
                                 "CREATE TYPE rollback_probe_e AS ENUM ('a', 'b');"),
    "domain": (None, "types", "DROP DOMAIN IF EXISTS rollback_probe_d; "
                              "CREATE DOMAIN rollback_probe_d AS int NOT NULL;"),
    "owner": ("CREATE TYPE rollback_probe_c AS (a int);", "relations",
              "ALTER TYPE rollback_probe_c OWNER TO meshy_app;"),
    "default_acl": (None, "default_acls",
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO PUBLIC;"),
    "comment": (None, "comments", "COMMENT ON TABLE peers IS 'rollback probe';"),
    "schema_acl": (None, "schemas", "GRANT CREATE ON SCHEMA public TO PUBLIC;"),
    "new_schema": (None, "schemas", "CREATE SCHEMA IF NOT EXISTS rollback_probe_s;"),
    "rule": (None, "rules", "CREATE OR REPLACE RULE rollback_probe_r AS ON INSERT TO peers "
                            "WHERE false DO INSTEAD NOTHING;"),
    "storage_option": (None, "relations", "ALTER TABLE peers SET (fillfactor = 70);"),
}


@pytest.mark.parametrize("probe", sorted(ROUND_TRIP_BLIND_SPOTS))
def test_the_round_trip_refuses_a_down_script_that_leaves_a_change_it_cannot_see_by_name(
        probe, fresh, tmp_path, monkeypatch):
    setup, kind, invisible = ROUND_TRIP_BLIND_SPOTS[probe]
    extra = {"900_rollback_probe.sql": b"CREATE TABLE rollback_probe_900 (x int);\n"
                                       + invisible.encode() + b"\n",
             "down/900_rollback_probe_down.sql": b"DROP TABLE rollback_probe_900;\n"}
    if setup:
        extra["899_rollback_probe_setup.sql"] = setup.encode() + b"\n"
    sql_dir = _divergence_copy(tmp_path, extra)
    _use(monkeypatch, sql_dir)
    with pytest.raises(AssertionError) as refused:
        _assert_round_trip(DIVERGENCE, 900, sql_dir / "down" / "900_rollback_probe_down.sql",
                           fresh)
    assert f"does not restore {kind}" in str(refused.value), refused.value


# ------------------------------------------- the backup path: THIS database, and its age

_ABSENT = object()


def _identity(dsn: str) -> tuple:
    """(name, database oid, cluster system_identifier, the server's clock), read here with
    SQL of this test's own, not through the module under test.

    The clock comes back in UTC: in the server's TimeZone, "now minus 23 h" is wall-clock
    arithmetic and spans 24 real hours across a clock change."""
    with psycopg.connect(dsn) as c:
        name, oid, sysid, now = c.execute(
            "SELECT current_database(), d.oid::bigint, s.system_identifier::text, "
            "clock_timestamp() FROM pg_database d, pg_control_system() s "
            "WHERE d.datname = current_database()").fetchone()
    return name, oid, sysid, now.astimezone(dt.timezone.utc)


def _hand_manifest(dsn: str, out: Path, **override) -> Path:
    """A manifest of THIS database written by hand, with a stand-in dump the gate hashes.
    Each test changes one field of it; everything else is this database's truth."""
    from apps.core import backup_manifest as bm
    out.mkdir(parents=True, exist_ok=True)
    dump = out / "hand.dump"
    dump.write_bytes(b"a stand-in; the gate checks its size and sha256 only\n")
    name, oid, sysid, now = _identity(dsn)
    with psycopg.connect(dsn) as c:
        ledgers = bm.ledgers(c)
    m = {"format": bm.FORMAT, "database": name, "database_oid": int(oid),
         "system_identifier": sysid,
         "created_at": (now - dt.timedelta(minutes=1)).isoformat(),
         "dump_file": dump.name, "dump_bytes": dump.stat().st_size,
         "dump_sha256": hashlib.sha256(dump.read_bytes()).hexdigest(),
         "tables": {}, "ledgers": ledgers}
    for k, v in override.items():
        if v is _ABSENT:
            m.pop(k)
        else:
            m[k] = v
    path = out / "hand.manifest.json"
    path.write_text(json.dumps(m), encoding="utf-8")
    return path


def _gate_line(dsn: str, manifest: Path | None) -> str:
    """The verdict line; an exception is reported as such, never as a refusal."""
    from apps.core import rollback
    try:
        with psycopg.connect(dsn) as conn:
            return rollback.gate(conn, rollback_backup=manifest).line()
    except Exception as exc:
        return f"RAISED {type(exc).__name__}: {exc}"


def test_a_hand_manifest_of_this_database_opens_the_gate(in_service, tmp_path, monkeypatch):
    """Control for the refusals below: the manifest they each change one field of is
    accepted as written, so each refusal is that field's."""
    _use(monkeypatch, _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999}))
    without = _gate_line(in_service, None)
    assert "REFUSED" in without and "999" in without, without     # control: 999 needs a way back
    line = _gate_line(in_service, _hand_manifest(in_service, tmp_path / "m"))
    assert "ALLOWED" in line, line
    _n, _o, _s, now = _identity(in_service)
    near = _gate_line(in_service, _hand_manifest(
        in_service, tmp_path / "near",
        created_at=(now - dt.timedelta(hours=23)).isoformat()))
    assert "ALLOWED" in near, f"23 h old is inside the 24 h bound: {near}"


def _refusal_cases(now: dt.datetime, name: str, oid: int, sysid: str) -> dict[str, dict]:
    """case: (the one field changed, a phrase the refusal must give as its reason)"""
    return {
        "another-name": ({"database": name + "_elsewhere"}, "not of"),
        "another-oid": ({"database_oid": oid + 1}, "another database"),
        "another-cluster": ({"system_identifier": str(int(sysid) ^ 1)}, "another cluster"),
        "no-oid": ({"database_oid": _ABSENT}, "records no database_oid"),
        "no-cluster": ({"system_identifier": _ABSENT}, "records no system_identifier"),
        "over-24h": ({"created_at": (now - dt.timedelta(hours=25)).isoformat()}, "bound"),
        "in-the-future": ({"created_at": (now + dt.timedelta(days=1)).isoformat()},
                          "in the future"),
        "no-timezone": ({"created_at": (now - dt.timedelta(minutes=1))
                         .replace(tzinfo=None).isoformat()}, "no timezone"),
        "unparseable": ({"created_at": "yesterday"}, "does not parse"),
    }


@pytest.mark.parametrize("case", list(_refusal_cases(
    dt.datetime.now(dt.timezone.utc), "x", 1, "1")))
def test_the_backup_path_refuses_a_manifest_not_of_this_database_or_not_recent(
        case, in_service, tmp_path, monkeypatch):
    """The name alone does not say which database a backup is of (a database dropped and
    re-created, a restore, another server's meshy_django at the same release), and a
    created_at in the future, without a timezone, or over the bound is not a backup of the
    last 24 hours. Each is a REFUSED verdict, never a traceback."""
    _use(monkeypatch, _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999}))
    name, oid, sysid, now = _identity(in_service)
    override, reason = _refusal_cases(now, name, int(oid), sysid)[case]
    line = _gate_line(in_service, _hand_manifest(in_service, tmp_path / "m", **override))
    assert line.startswith("roll-forward gate: REFUSED"), f"{case}: {line}"
    assert reason in line, f"{case}: refused, but not for the reason under test: {line}"


def test_a_backup_of_a_database_since_dropped_and_recreated_is_not_a_way_back(
        in_service, migrated_template, tmp_path, monkeypatch):
    """End to end with the real tool: back up X with a row in it, drop X, re-create it at
    the same schema (so the name and every ledger match), and offer the old backup as the
    way back for a migration with no down script."""
    def users() -> int:
        with psycopg.connect(in_service) as c:
            return c.execute("SELECT count(*) FROM dashboard_users").fetchone()[0]

    n0 = users()
    with psycopg.connect(in_service) as c:
        c.execute("INSERT INTO dashboard_users (id, email, plane, trust_group_id) "
                  "VALUES (%s, %s, 'dev', %s)",
                  (uuid.uuid4(), f"rb-{uuid.uuid4().hex[:8]}@example.test", uuid.uuid4()))
        c.commit()
    old = _backup(in_service, tmp_path / "old")

    name = in_service.rsplit("/", 1)[1]
    _drop(name)
    with psycopg.connect(_admin(), autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}" TEMPLATE "{migrated_template}"')
    assert users() == n0, "control: the re-created database does not hold the backed-up row"

    _use(monkeypatch, _divergence_copy(tmp_path, {"999_rollback_probe.sql": PROBE_999}))
    assert _main("--dsn", in_service, "--rollback-backup", str(old)) != 0, (
        "a backup of the database that was dropped is not a way back for this one")
    assert not _exists(in_service, "rollback_probe_999")

    # Control: a backup of THIS database opens the gate.
    new = _backup(in_service, tmp_path / "new")
    assert _main("--dsn", in_service, "--rollback-backup", str(new)) == 0
    assert _exists(in_service, "rollback_probe_999")


# ------------------------------------------------------------ rolling back: drift

def test_rollback_refuses_versions_applied_from_different_files(in_service, tmp_path,
                                                                monkeypatch, capsys):
    """A version whose file on disk is not the file that was applied has a down script
    written for something else; nothing may be undone."""
    d = _divergence_copy(tmp_path, {
        "998_rollback_probe.sql": PROBE_998, "down/998_rollback_probe_down.sql": PROBE_998_DOWN})
    _use(monkeypatch, d)
    assert _main("--dsn", in_service) == 0
    before = _ledger(in_service)
    assert 998 in before, "control: 998 is applied"

    (d / "998_rollback_probe.sql").write_bytes(PROBE_998 + b"-- edited after it was applied\n")
    capsys.readouterr()
    floor = _newest_without_down_script()
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:{floor}") != 0
    assert "998" in capsys.readouterr().err
    assert _ledger(in_service) == before and _exists(in_service, "rollback_probe_998"), (
        "nothing may be undone when a version was applied from another file")

    # Control: the file as it was applied rolls back.
    (d / "998_rollback_probe.sql").write_bytes(PROBE_998)
    assert _main("--dsn", in_service, "--rollback-to", f"{DIVERGENCE}:{floor}") == 0
    assert not _exists(in_service, "rollback_probe_998")


def test_060_declines_rollback_reapply_and_backfill_on_isolated_db(in_service):
    """Populated round-trip for sql_meshychat/060 on an isolated cloned database (never shared MESHY_TEST_DSN)."""
    from apps.mesh import graph, projection
    from tests.test_mesh_graphread import _grant, _mesh_claimant, _peer, _row

    with psycopg.connect(in_service) as conn:
        claimant = _mesh_claimant(conn)
        asker = _peer(conn, "rb60-asker-" + uuid.uuid4().hex[:6])
        recip = _peer(conn, "rb60-recip-" + uuid.uuid4().hex[:6])
        for p in (asker, recip):
            _grant(conn, "shared/mesh-chat", p, claimant, permission="write")
        t0 = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)
        ask = _row(conn, {**asker, "label": asker["name"]},
                   {"to": [recip["name"]], "thread_id": "rb60", "requires_ack": True,
                    "type": "question", "body": "take?"}, created_at=t0)
        _row(conn, {**recip, "label": recip["name"]},
             {"to": [asker["name"]], "thread_id": "rb60", "type": "note",
              "declines": [ask["key"]], "body": "no"}, created_at=t0 + dt.timedelta(minutes=1))
        conn.commit()
        projection.rebuild(conn)
        conn.commit()
        assert len(graph.owed_acks(conn, [recip["name"]], keys=[ask["key"]], states=["declined"])) == 1

    try:
        assert _main("--dsn", in_service, "--rollback-to", "meshychat:59") == 0
        with psycopg.connect(in_service) as conn:
            assert conn.execute("SELECT count(*) FROM mesh_edges WHERE edge_type = 'declines'").fetchone()[0] == 0
    finally:
        assert _main("--dsn", in_service) == 0

    with psycopg.connect(in_service) as conn:
        rep = projection.backfill(conn, types=("declines",))
        conn.commit()
        assert rep.edges_written >= 1
        owed_after = graph.owed_acks(conn, [recip["name"]], keys=[ask["key"]], states=["declined"])
        assert len(owed_after) == 1 and owed_after[0].state == "declined"


def test_065s_rollback_gives_back_a_limit_set_by_hand_before_it(fresh):
    """#702 review (Codex, 1 Dec 2026): production got gin_pending_list_limit = 512 on mesh_ctx_lexical_terms by hand
    before 065 ran. Rolling 065 back must give back what 065 found, 512, not the server default that caused the ctx
    job's timeouts, and still remove ledger row 65. The round trip from the default is the parametrised test above."""
    from apps.core import rollback
    target = next(s for s in schema_sets.SETS if s.name == DIVERGENCE)
    with psycopg.connect(fresh) as conn:
        for s in schema_sets.SETS:
            if s.name == DIVERGENCE:
                break
            sqlmigrate.migrate(conn, sql_dir=s.sql_dir, ledger=s.ledger, verbose=False)
        sqlmigrate.migrate(conn, sql_dir=target.sql_dir, ledger=target.ledger, verbose=False, upto=64)
    with psycopg.connect(fresh) as conn:
        conn.execute("ALTER INDEX mesh_ctx_lexical_terms SET (gin_pending_list_limit = 512)")

    def state():
        with psycopg.connect(fresh) as conn:
            opts, note = conn.execute(
                "SELECT reloptions, obj_description(oid, 'pg_class') FROM pg_class "
                "WHERE oid = 'mesh_ctx_lexical_terms'::regclass").fetchone()
            rows = conn.execute("SELECT count(*) FROM meshychat_migrations WHERE version = 65").fetchone()[0]
        return opts, note, rows

    assert state() == (["gin_pending_list_limit=512"], None, 0), "CONTROL: the limit set by hand, 065 not applied"
    with psycopg.connect(fresh) as conn:
        assert sqlmigrate.migrate(conn, sql_dir=target.sql_dir, ledger=target.ledger, verbose=False,
                                  upto=65)["versions"] == [65]
    assert state() == (["gin_pending_list_limit=512"], "065 found gin_pending_list_limit=512", 1)
    with psycopg.connect(fresh) as conn:
        assert rollback.rollback(conn, target, 64) == [65]
    assert state() == (["gin_pending_list_limit=512"], None, 0)


def test_an_interrupted_066_build_leaves_its_index_and_a_retry_records_nothing(fresh):
    """#703 review (Codex, 1 Dec 2026): rehearse 066's failure on a disposable database. CREATE INDEX CONCURRENTLY
    commits the new index's catalog entry before it waits for the table's writers; here a writer holds the table, the
    build's lock_timeout fires during that wait, and an INVALID index of the name is left. The real runner's retry must
    then stop on the name (no IF NOT EXISTS) and record nothing: version 66 absent, the index left as it was."""
    target = next(s for s in schema_sets.SETS if s.name == DIVERGENCE)
    with psycopg.connect(fresh) as conn:
        for s in schema_sets.SETS:
            if s.name == DIVERGENCE:
                break
            sqlmigrate.migrate(conn, sql_dir=s.sql_dir, ledger=s.ledger, verbose=False)
        sqlmigrate.migrate(conn, sql_dir=target.sql_dir, ledger=target.ledger, verbose=False, upto=65)
    text = (target.sql_dir / "066_skill_calls_mesh_reads_idx.sql").read_text(encoding="utf-8")
    build = text[text.index("\nCREATE INDEX CONCURRENTLY") + 1:]

    def index_state():
        with psycopg.connect(fresh) as conn:
            row = conn.execute("SELECT i.indisvalid FROM pg_index i "
                               "WHERE i.indexrelid = to_regclass('public.skill_calls_mesh_reads_idx')").fetchone()
            rows = conn.execute("SELECT count(*) FROM meshychat_migrations WHERE version = 66").fetchone()[0]
        return (row[0] if row else None), rows

    assert index_state() == (None, 0), "CONTROL: no index of the name and no row 66 before the attempt"
    with psycopg.connect(fresh) as writer, psycopg.connect(fresh, autocommit=True) as builder:
        writer.execute("LOCK TABLE skill_calls IN ROW EXCLUSIVE MODE")       # an open transaction that writes the table
        builder.execute("SET lock_timeout = '1s'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            builder.execute(build)
        writer.rollback()
    assert index_state() == (False, 0), "the interrupted build leaves an INVALID index and no ledger row"
    with psycopg.connect(fresh) as conn:                                      # not autocommit, as the migrator's command
        with pytest.raises(psycopg.errors.DuplicateTable):
            sqlmigrate.migrate(conn, sql_dir=target.sql_dir, ledger=target.ledger, verbose=False, upto=66)
        conn.rollback()
    assert index_state() == (False, 0), "the retry stops on the name, records nothing and leaves the index as it was"
