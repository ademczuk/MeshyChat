"""apps/core/sqltokens.py reads SQL text as PostgreSQL's scanner does. No database here: tests/test_rollback_gate.py
compares how it splits statements with a real server.

Run:  .venv/Scripts/python.exe -m pytest tests/test_sqltokens.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from apps.core.sqltokens import statements, tokens  # noqa: E402


def _kinds(sql: str) -> list[tuple[str, str]]:
    return [(t.kind, t.text) for t in tokens(sql)]


@pytest.mark.parametrize("sql, expected", [
    ("", []), (" \t\r\n\f", []), ("'\v' -- \v\n\"\v\"", [("string", "'\v'"), ("comment", "-- \v"), ("quoted", '"\v"')]),
    ("DROP/* a */Index", [("word", "drop"), ("comment", "/* a */"), ("word", "index")]),
    ("a -- b\u2028;\nc", [("word", "a"), ("comment", "-- b\u2028;"), ("word", "c")]),
    ("a -- b\rc", [("word", "a"), ("comment", "-- b"), ("word", "c")]),
    ("/* a /* b */ ; */;", [("comment", "/* a /* b */ ; */"), ("other", ";")]),
    ('"a;""b";', [("quoted", '"a;""b"'), ("other", ";")]),
    ("'a\\';", [("string", "'a\\'"), ("other", ";")]),
    ("E'a\\';';", [("string", "E'a\\';'"), ("other", ";")]),
    ("E'a'\n'\\';';", [("string", "E'a'\n'\\';'"), ("other", ";")]),
    ("'a' 'b'", [("string", "'a'"), ("string", "'b'")]),
    ("somee'a\\'", [("word", "somee"), ("string", "'a\\'")]),
    ("$a$;$$;$a$;", [("string", "$a$;$$;$a$"), ("other", ";")]),
    ("a$b$ c", [("word", "a$b$"), ("word", "c")]),
    ("$1", [("other", "$"), ("other", "1")]),
    ("\ufeffa", [("word", "\ufeffa")]),
    ("\u212aEY", [("word", "\u212aey")]),       # the Kelvin sign is not a k
])
def test_tokens(sql, expected):
    assert _kinds(sql) == expected


def test_each_token_is_where_it_says():
    sql = "SELECT /* x */ 'a;' AS \"b\"; -- end"
    for t in tokens(sql):
        assert sql[t.start:].lower().startswith(t.text.lower())


def test_statements_leave_out_comments_and_empty_ones():
    found = statements(tokens("-- a\n; ;SELECT ';' /* ; */; ;x"))
    assert [[t.text for t in s] for s in found] == [["select", "';'"], ["x"]]


@pytest.mark.parametrize("sql", ["'", "'a''", "E'\\'", "E'\\", '"', '"a""', "/*", "/* /* */", "$$", "$a$ $$", "'a'\n'b"])
def test_anything_not_closed_is_refused(sql):
    with pytest.raises(ValueError, match="is not closed"):
        tokens(sql)


@pytest.mark.parametrize("sql", ["\v", "a\vb", "'a'\v\n'b'", "'a'\n\v'b'"])
def test_a_vertical_tab_outside_quotes_and_comments_is_refused(sql):
    with pytest.raises(ValueError, match="vertical tab"):
        tokens(sql)


def test_a_nul_is_refused():
    with pytest.raises(ValueError, match="NUL"):
        tokens("a\0b")


def test_a_long_line_of_dashes_after_a_string_does_not_take_for_ever():
    """A repeated comment pattern tried every way to cut the dashes up, so this never ended."""
    line = "-" * 5000
    assert _kinds(f"'a' {line}\nb") == [("string", "'a'"), ("comment", line), ("word", "b")]
