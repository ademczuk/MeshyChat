"""SQL text as PostgreSQL's own scanner reads it: just enough to check a script before it runs.

A check that matches SQL with patterns and Python's line rules can approve one thing while PostgreSQL runs another: a
comment can stand between two keywords, U+2028 doesn't end a `--` comment in PostgreSQL, and a ";" can be in quotes
(Codex on #698). These rules follow PostgreSQL's scan.l. tests/test_rollback_gate.py compares them with a real server.

It assumes standard_conforming_strings = on. migrationscript.py sets it before each script. A vertical tab outside quotes and
comments is refused: PostgreSQL 16 doesn't count it as white space, and later versions may.
"""
from __future__ import annotations

import re
from typing import NamedTuple

_SPACE = " \t\n\r\f"
# PostgreSQL counts every byte above 127 as a letter, and so every non-ASCII character, spaces such as U+2028 included.
_LETTER = r"(?:[A-Za-z_]|[^\x00-\x7f])"
_WORD = re.compile(_LETTER + r"(?:[A-Za-z0-9_$]|[^\x00-\x7f])*")
_DOLLAR = re.compile(r"\$(?:" + _LETTER + r"(?:[A-Za-z0-9_]|[^\x00-\x7f])*)?\$")
_LINE_COMMENT = re.compile(r"--[^\n\r]*")
_BLOCK_EDGE = re.compile(r"/\*|\*/")
#: What may stand between two parts of one string: white space with a line end in it, and line comments.
#: A line comment runs to the line end, so there can be only one before it. Repeating that part could take for ever.
_CONTINUES = re.compile(r"[ \t\f]*(?:--[^\n\r]*)?[\n\r](?:[ \t\n\r\f]|--[^\n\r]*[\n\r])*'")


class Token(NamedTuple):
    kind: str       #: word (unquoted), quoted (an identifier in double quotes), string, comment, or other
    text: str       #: a word in lower case (ASCII letters only, as PostgreSQL does for keywords); else as written
    start: int


def _ascii_lower(text: str) -> str:
    # Not str.lower(): it can turn a non-ASCII character into an ASCII letter.
    return "".join(c.lower() if c.isascii() else c for c in text)


def _string_end(sql: str, quote: int, escapes: bool) -> int:
    """Just after the string whose first quote is at `quote`. In an E'' string a backslash escapes the next character,
    also in a part that continues it on another line."""
    i = quote + 1
    while i < len(sql):
        if escapes and sql[i] == "\\":
            i += 2
        elif sql[i] != "'":
            i += 1
        elif sql.startswith("''", i):
            i += 2
        else:
            more = _CONTINUES.match(sql, i + 1)
            if not more:
                return i + 1
            i = more.end()
    raise ValueError("a string is not closed")


def tokens(sql: str) -> list[Token]:
    """Every token of `sql`, line and block comments included. Raises ValueError if something isn't closed, on a
    NUL, or on a vertical tab outside quotes and comments."""
    if "\0" in sql:
        raise ValueError("it holds a NUL")
    out: list[Token] = []
    i = 0
    while i < len(sql):
        start, kind = i, "other"
        if sql[i] in _SPACE:
            i += 1
            continue
        if sql[i] == "\v":
            raise ValueError("it holds a vertical tab outside quotes and comments")
        if comment := _LINE_COMMENT.match(sql, i):
            kind, i = "comment", comment.end()
        elif sql.startswith("/*", i):
            kind, depth, i = "comment", 1, i + 2
            while depth:                                     # block comments nest
                edge = _BLOCK_EDGE.search(sql, i)
                if not edge:
                    raise ValueError("a block comment is not closed")
                depth += 1 if edge.group() == "/*" else -1
                i = edge.end()
        elif sql[i] == "'":
            kind, i = "string", _string_end(sql, i, escapes=False)
        elif sql[i] in "eE" and sql.startswith("'", i + 1):
            kind, i = "string", _string_end(sql, i + 1, escapes=True)
        elif sql[i] == '"':
            kind, i = "quoted", i + 1
            while True:
                end = sql.find('"', i)
                if end < 0:
                    raise ValueError("a quoted identifier is not closed")
                i = end + 1
                if not sql.startswith('"', i):
                    break
                i += 1                                       # a doubled quote is part of the name
        elif tag := _DOLLAR.match(sql, i):
            end = sql.find(tag.group(), tag.end())
            if end < 0:
                raise ValueError("a dollar-quoted string is not closed")
            kind, i = "string", end + len(tag.group())
        elif word := _WORD.match(sql, i):                    # it takes any "$" in it, so a$b$ starts no dollar quote
            kind, i = "word", word.end()
        else:
            i += 1
        text = sql[start:i]
        out.append(Token(kind, _ascii_lower(text) if kind == "word" else text, start))
    return out


def statements(found: list[Token]) -> list[list[Token]]:
    """The tokens without comments, split at each ";" outside quotes. Empty statements are left out."""
    out: list[list[Token]] = [[]]
    for token in found:
        if token.kind == "other" and token.text == ";":
            out.append([])
        elif token.kind != "comment":
            out[-1].append(token)
    return [s for s in out if s]
