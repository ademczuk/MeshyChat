"""tools/backup/pgbackup.py reads pg_dump's major version from its --version line, whatever a packager appends.

No database and no PostgreSQL binaries: subprocess and the connection are stand-ins.
Run:  .venv/Scripts/python.exe -m pytest tests/test_pgbackup_tool_version.py -q
"""
from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tools.backup import pgbackup  # noqa: E402


@pytest.mark.parametrize("line, major", [
    ("pg_dump (PostgreSQL) 17.2", 17),
    ("pg_dump (PostgreSQL) 17.2 (Homebrew)", 17),                 # the case the last-token read refused
    ("pg_dump (PostgreSQL) 16.4 (Ubuntu 16.4-1.pgdg22.04+1)", 16),
    ("pg_dump (PostgreSQL) 15.5 (Debian 15.5-1.pgdg120+1)", 15),
    ("pg_dump (PostgreSQL) 18beta1", 18),
    ("pg_dump 17.0", 17),                                         # no "(PostgreSQL)": the first number
], ids=["plain", "homebrew", "ubuntu", "debian", "beta", "no-product-name"])
def test_the_major_version_is_read_whatever_follows_it(line, major):
    assert pgbackup._tool_major(line) == major


def test_a_line_with_no_version_is_refused():
    with pytest.raises(pgbackup.Refused):
        pgbackup._tool_major("pg_dump (PostgreSQL)")


class _Conn:
    def __init__(self, num):
        self.num = num

    def execute(self, sql):
        assert sql == "SHOW server_version_num"
        return types.SimpleNamespace(fetchone=lambda: (str(self.num),))


def _tool(monkeypatch, line, returncode=0, stderr=""):
    # the real return type, so a field the code reads (returncode) can't be missing from the stand-in
    monkeypatch.setattr(pgbackup, "subprocess", types.SimpleNamespace(
        run=lambda args, **k: subprocess.CompletedProcess(args, returncode, line + "\n" if line else "", stderr)))


def test_a_packager_note_no_longer_refuses_a_current_pg_dump(monkeypatch):
    _tool(monkeypatch, "pg_dump (PostgreSQL) 17.2 (Homebrew)")
    assert pgbackup._check_tool_version("pg_dump", _Conn(170004)) == "pg_dump (PostgreSQL) 17.2 (Homebrew)"


def test_an_older_pg_dump_is_still_refused(monkeypatch):
    _tool(monkeypatch, "pg_dump (PostgreSQL) 16.4 (Homebrew)")
    with pytest.raises(pgbackup.Refused, match="older than the server"):
        pgbackup._check_tool_version("pg_dump", _Conn(170004))


@pytest.mark.parametrize("stdout, stderr, reason", [
    ("", "PostgreSQL version 17 is not installed\n", "is not installed"),   # a wrapper's error, not a version
    ("pg_dump (PostgreSQL) 17.2\n", "warning: cannot load libpq\n", "cannot load libpq"),
], ids=["wrapper-error", "version-but-failed"])
def test_a_failed_version_probe_is_refused_even_when_it_prints_a_number(monkeypatch, stdout, stderr, reason):
    _tool(monkeypatch, stdout.strip(), returncode=1, stderr=stderr)
    with pytest.raises(pgbackup.Refused, match=r"--version failed \(exit 1\)") as e:
        pgbackup._check_tool_version("pg_dump", _Conn(170004))
    assert e.value.code == 3
    assert reason in str(e.value), "the refusal must carry the tool's own reason, from stderr too"
