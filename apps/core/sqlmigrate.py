"""Apply the project's SQL migration files and record their checksums in the migration ledger.

The schema contains 32 row-level-security policies over 12 tables, 26 triggers enforcing
invariants the application cannot bypass, 58 partial indexes, 14 PL/pgSQL functions, a
generated column, and a `REVOKE UPDATE, DELETE` that makes one table append-only. Applying
the migration files directly keeps that schema definition in one place and makes each
applied change checkable.

LEDGER FORMAT: rows in `_sqlx_migrations` use the required ledger shape and SHA-384 over
each file's bytes. The stable format lets migration tooling verify what ran and detect
changed files without reconstructing the schema from application models.

CRLF: files are read as BYTES and never newline-translated. That is the whole reason
`.gitattributes` pins these paths to LF.
"""
from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# Running this file AS A SCRIPT (the invocation README.md documents) puts apps/core on
# sys.path, not the repository root, so `from apps.core import schema_sets` in main()
# raises ModuleNotFoundError. The test suite never saw it because it calls main() in
# process, where pytest has already put the root on the path: the tests exercised the
# FUNCTION while the documentation exercised the ENTRY POINT. Measured 2026-09-21 on a
# pristine checkout of 0ee46bd.
if __package__ in (None, ""):  # script execution only; a normal import is untouched
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

SQL_DIR = Path(__file__).resolve().parent.parent.parent / "sql"
NAME_RE = re.compile(r"^(\d+)_(.+)\.sql$")

# A migration file runs in one transaction with its ledger row. CREATE and DROP INDEX CONCURRENTLY can't run
# inside one, so a file that needs either has `-- no-transaction` as its first line (apps/core/migrationscript.py).
from apps.core import migrationscript  # noqa: E402  (after the path fix above)

LEDGER = "_sqlx_migrations"

CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS {ledger} (
    version BIGINT PRIMARY KEY,
    description TEXT NOT NULL,
    installed_on TIMESTAMPTZ NOT NULL DEFAULT now(),
    success BOOLEAN NOT NULL,
    checksum BYTEA NOT NULL,
    execution_time BIGINT NOT NULL
)
"""


def discover(sql_dir: Path = SQL_DIR):
    """[(version, description, path, sha384_bytes)] ordered by version.

    Refuses two files that claim one version. Two branches each take "the next number"
    and both are right until they merge; 2026-09-21 produced four such collisions in one
    day on the divergence NUMBERS, and the migration numbers are one fetch away from the
    same fate. Without this check the pair would be discovered, sorted, and the second
    file's SQL would RUN before the ledger's PRIMARY KEY refused its row, so the refusal
    would arrive as a constraint error naming a table nobody edited. This is the seam every
    apply path crosses (migrate, schema_sets.pending, the test-database provisioning), so
    the refusal is early, named, and carries the next free number.
    """
    named = []
    for path in sorted(sql_dir.glob("*.sql")):
        m = NAME_RE.match(path.name)
        if not m:
            raise ValueError(f"migration filename does not parse: {path.name}")
        named.append((int(m.group(1)), m.group(2).replace("_", " "), path))
    if not named:
        raise ValueError(f"no migrations found in {sql_dir}")
    seen: dict[int, Path] = {}
    for version, _description, path in named:
        if version in seen:
            raise ValueError(
                f"two migrations claim version {version}: {seen[version].name} and "
                f"{path.name}. Renumber the one that landed second; the next free version "
                f"in {sql_dir.name} is {max(v for v, _, _ in named) + 1}."
            )
        seen[version] = path
    out = []
    for version, description, path in named:
        raw = path.read_bytes()                      # bytes: never newline-translated
        if b"\r\n" in raw:
            raise ValueError(
                f"{path.name} contains CRLF. Applying it would checksum differently from "
                "an LF-recorded database and crash-loop the server. Check .gitattributes."
            )
        out.append((version, description, path, hashlib.sha384(raw).digest()))
    return out


def applied(conn, ledger: str = LEDGER, *, create_if_missing: bool = True) -> dict[int, bytes]:
    """Rows already applied, from the named ledger.

    Divergences get their OWN ledger. Sharing `_sqlx_migrations` means a divergence numbered
    001 collides with the `sql` set's 001, caught by the checksum guard. A separate table
    keeps `_sqlx_migrations` byte-for-byte unchanged.

    `create_if_missing=False` makes this READ ONLY, which is what a caller that is only
    ASKING needs. Creating the ledger is a migrator action requiring CREATE on the schema,
    and the application role deliberately does not have it, so a read-only caller running
    as that role got `permission denied for schema public` out of a function whose entire
    job was to answer a question. Measured 2026-09-21 by running `manage.py run_jobs`,
    which checks schema completeness before its first tick. A missing ledger then reports
    as "nothing applied", which is the truthful answer rather than an error.
    """
    if not ledger.replace("_", "").isalnum():
        raise ValueError(f"unsafe ledger name: {ledger!r}")
    with conn.cursor() as cur:
        if create_if_missing:
            cur.execute(CREATE_TABLE.format(ledger=ledger))
        else:
            cur.execute("SELECT to_regclass(%s)", (ledger,))
            if cur.fetchone()[0] is None:
                return {}
        cur.execute(f"SELECT version, checksum FROM {ledger} WHERE success")
        return {int(v): bytes(c) for v, c in cur.fetchall()}


def up_plans(plan, done, ledger: str, upto: int | None = None) -> dict[int, tuple[str, bool]]:
    """{version: (its text, whether it runs outside a transaction)} for every pending migration in `plan`. All of them
    are read and checked here, before any runs. Raises MigrationRefused, naming each one that can't be run."""
    plans: dict[int, tuple[str, bool]] = {}
    cannot: list[str] = []
    for version, _description, path, checksum in plan:
        if version in done or (upto is not None and version > upto):
            continue
        try:
            plans[version] = migrationscript.up_plan(path, ledger=ledger, version=version, checksum=checksum)
        except (OSError, ValueError) as exc:                 # a UnicodeDecodeError is a ValueError
            cannot.append(f"{path.name} ({exc})")
    if cannot:
        raise migrationscript.MigrationRefused(f"{ledger}: these migrations can't be run: {'; '.join(cannot)}")
    return plans


def check_pending(conn, *, sql_dir: Path = SQL_DIR, ledger: str = LEDGER) -> None:
    """Raise MigrationRefused if a pending migration in this set can't be run. Only reads."""
    up_plans(discover(sql_dir), applied(conn, ledger, create_if_missing=False), ledger)


@dataclass(frozen=True)
class Prepared:
    """One set's pending migrations, read and checked. `apply_prepared` runs exactly this and never reads the files again."""
    ledger: str
    done: dict[int, bytes]
    total: int
    todo: tuple[tuple[int, str, bytes, str, bool], ...]      #: (version, description, checksum, text, outside a transaction)
    pending: tuple[tuple[int, Path, bytes], ...]             #: (version, file, checksum) of the same ones, for the gate
    #: (version, file, checksum) of EVERY file found, applied ones too: the gate refuses if any of them changed after the
    #: check (Codex on #701), not only the pending ones.
    files: tuple[tuple[int, Path, bytes], ...] = ()


def prepare(conn, *, sql_dir: Path = SQL_DIR, ledger: str = LEDGER, upto: int | None = None) -> Prepared:
    """Read and check one set's pending migrations. Only reads. Raises MigrationRefused, also for files that can't be
    read and for checksum drift, so a caller reports a named refusal instead of a traceback (Codex on #701)."""
    done = applied(conn, ledger, create_if_missing=False)
    try:
        plan = discover(sql_dir)
    except (OSError, ValueError) as exc:                     # a UnicodeDecodeError is a ValueError
        raise migrationscript.MigrationRefused(
            f"{ledger}: its migration files can't be read ({type(exc).__name__}: {exc})") from exc
    drift = [v for v, _, _, c in plan if v in done and done[v] != c]
    if drift:
        raise migrationscript.MigrationRefused(
            f"checksum drift on already-applied migrations {drift}: the files on disk are "
            "not the files this database was built from. Refusing to continue."
        )
    plans = up_plans(plan, done, ledger, upto)
    return Prepared(ledger, done, len(plan), tuple(
        (version, description, checksum, *plans[version])
        for version, description, _path, checksum in plan if version in plans), tuple(
        (version, path, checksum) for version, _description, path, checksum in plan if version in plans),
        tuple((version, path, checksum) for version, _description, path, checksum in plan))


def apply_prepared(conn, ready: Prepared, *, verbose: bool = True) -> dict:
    """Apply what `prepare` read. Returns a summary. Refuses if the ledger has changed since then."""
    import time

    if applied(conn, ready.ledger) != ready.done:
        raise migrationscript.MigrationRefused(
            f"{ready.ledger}: the ledger changed after the migrations were checked, so none in this set was applied")
    ran = []
    for version, description, checksum, body, outside in ready.todo:
        started = time.monotonic()
        with migrationscript.running(conn, outside, keep_open=True) as cur:
            cur.execute(body)
            cur.execute(
                f"INSERT INTO {ready.ledger} (version, description, success, checksum, execution_time) "
                "VALUES (%s, %s, true, %s, %s)",
                (version, description, checksum, int((time.monotonic() - started) * 1e9)),
            )
        ran.append(version)
        if verbose:
            print(f"  applied {version:>3} {description}{' [no-txn]' if outside else ''}", flush=True)
    return {"already_applied": len(ready.done), "applied_now": len(ran), "total": ready.total, "versions": ran}


def migrate(conn, *, sql_dir: Path = SQL_DIR, verbose: bool = True, ledger: str = LEDGER,
            upto: int | None = None) -> dict:
    """Apply what is missing. Returns a summary. Raises on checksum drift.

    This is the UNGATED primitive: it applies whatever is pending without asking whether
    there is a way back. Deploys go through `schema_sets.apply_all` or `main()`, which ask
    apps/core/rollback.py first. `upto` stops after that version (the down-script round
    trip in tests/test_rollback_gate.py builds a database to the version before one).
    """
    return apply_prepared(conn, prepare(conn, sql_dir=sql_dir, ledger=ledger, upto=upto), verbose=verbose)


def main(argv=None) -> int:
    import argparse
    import psycopg

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dsn", required=True)
    # Default None, not SQL_DIR/LEDGER: the default has to be distinguishable from an
    # operator naming one set explicitly, because with neither flag this command now
    # applies EVERY declared set. Before 2026-09-21 it applied `sql/` and reported OK,
    # leaving the divergence set unapplied and the write side of RLS open. See
    # apps/core/schema_sets.py for the measurement.
    ap.add_argument("--sql-dir", type=Path, default=None)
    ap.add_argument("--check", action="store_true", help="report only; apply nothing")
    ap.add_argument("--ledger", default=None, help="ledger table (divergences use their own)")
    # E03: the deploy refuses to roll forward without a way back (apps/core/rollback.py).
    ap.add_argument("--rollback-backup", type=Path, default=None, metavar="MANIFEST",
                    help="a tools/backup manifest of THIS database at its current schema, "
                         "taken within 24 h: the way back for pending migrations that have "
                         "no down script")
    ap.add_argument("--rollback-to", default=None, metavar="SET:VERSION",
                    help="run the down scripts of every applied version above VERSION in "
                         "SET, newest first; with --check, print the plan only")
    a = ap.parse_args(argv)
    # The same rule applied() enforces, checked before any connection (Codex on #701).
    if a.ledger is not None and not a.ledger.replace("_", "").isalnum():
        ap.error(f"--ledger {a.ledger!r}: unsafe ledger name")

    # Importing here rather than at module scope keeps sqlmigrate.py importable by the
    # bootstrap path without dragging in the set declaration, which imports this module.
    from apps.core import rollback, schema_sets

    single = a.sql_dir is not None or a.ledger is not None
    sql_dir = a.sql_dir or SQL_DIR
    ledger = a.ledger or LEDGER
    if single:
        named = [s for s in schema_sets.SETS if s.ledger == ledger]
        only = schema_sets.MigrationSet(name=named[0].name if named else sql_dir.name,
                                        sql_dir=sql_dir, ledger=ledger, why="named on the CLI")

    # A rollback target is checked before any connection. An empty or malformed one must never fall through to an
    # apply, and a digit that int() can't read must be a usage error, not a traceback (Codex on #701).
    target = target_version = None
    if a.rollback_to is not None:
        set_name, _, version = a.rollback_to.partition(":")
        try:
            target = schema_sets.resolve_set_name(set_name)
        except ValueError as exc:
            ap.error(f"--rollback-to {a.rollback_to!r}: {exc}")
        if not re.fullmatch(r"[0-9]+", version):
            ap.error(f"--rollback-to {a.rollback_to!r}: expected SET:VERSION")
        try:
            target_version = int(version)
        except ValueError as exc:                            # more digits than Python converts (Codex on #701)
            ap.error(f"--rollback-to {a.rollback_to!r}: {exc}")

    with psycopg.connect(a.dsn) as conn:
        if target is not None:
            try:
                undone = rollback.rollback(conn, target, target_version, dry_run=a.check)
            except rollback.RollbackRefused as exc:
                print(f"REFUSED: {exc}", file=sys.stderr)
                return 1
            verb = "would undo" if a.check else "undone"
            print(f"{target.name}: {verb} {undone or 'nothing'} (newest first)")
            return 0
        try:
            # --check reads and checks exactly as an apply would, and the gate below judges that (Codex on #700).
            if single:
                prepared = [prepare(conn, sql_dir=sql_dir, ledger=ledger)]
            else:
                prepared = schema_sets.prepare_all(conn)
        except migrationscript.MigrationRefused as exc:
            # With --check too, and before the gate's line: the HQD deploy scripts look for its ALLOWED text.
            print(f"REFUSED, nothing applied. {exc}", file=sys.stderr)
            return 1
        if a.check:
            # Shown from what was prepared, never read again, and never written: a file replaced or gone since then
            # is the gate's to judge, and the exit code follows its verdict (Codex on #701).
            missing: list[int] = []
            if single:
                ready = prepared[0]
                missing = [t[0] for t in ready.todo]
                print(f"on disk {ready.total}, applied {len(ready.done)}, missing {len(missing)}: {missing[:10]}")
                verdict = rollback.gate(conn, [only], rollback_backup=a.rollback_backup, prepared=prepared)
            else:
                for s, ready in zip(schema_sets.SETS, prepared):
                    versions = [t[0] for t in ready.todo]
                    missing += versions
                    print(f"{s.name}: {len(versions)} missing {versions[:10]}")
                verdict = rollback.gate(conn, rollback_backup=a.rollback_backup, prepared=prepared)
            print(verdict.line())
            return 0 if verdict.allowed and not missing else 1
        try:
            verdict = rollback.require(conn, [only] if single else None,
                                       rollback_backup=a.rollback_backup, prepared=prepared)
        except rollback.RollForwardRefused as exc:
            print(f"REFUSED, nothing applied. {exc}", file=sys.stderr)
            return 1
        print(verdict.line())
        try:
            if single:
                summary = apply_prepared(conn, prepared[0])
            else:
                summaries = schema_sets.apply_all(conn, rollback_backup=a.rollback_backup,
                                                  gate_checked=True, prepared=prepared)
        except migrationscript.MigrationRefused as exc:
            # The ledger changed between the gate and the apply (Codex on #701). The message names the set; sets
            # before it in SETS were applied, and it and those after it were not.
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 1
        if single:
            print(f"OK: {summary['applied_now']} applied, {summary['already_applied']} already there, "
                  f"{summary['total']} total")
            return 0
        applied_now = sum(s["applied_now"] for s in summaries.values())
        total = sum(s["total"] for s in summaries.values())
        print(f"OK: {applied_now} applied, {total - applied_now} already there, {total} total "
              f"across {len(summaries)} sets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
