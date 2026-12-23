"""How a migration or a down script is checked, and how it runs: one rule for both directions.

Only an exact first line, `-- no-transaction`, makes a file run outside a transaction. It must then hold one statement
alone: DROP INDEX CONCURRENTLY IF EXISTS, or CREATE [UNIQUE] INDEX CONCURRENTLY with a name and without IF NOT EXISTS
(which could accept an INVALID index). Every other file is one transaction with its ledger row. Until 29 Nov 2026,
sqlmigrate.py decided from the words CREATE INDEX CONCURRENTLY anywhere in a migration, comments included, and it never
saw a DROP. Files are read by the rules of PostgreSQL's scanner (apps/core/sqltokens.py). apps/core/rollback.py states
the assumption and the limits of these checks. They apply to migrations too.

A FILE OUTSIDE A TRANSACTION CAN STOP BEFORE ITS LEDGER ROW. A DROP can then be run again. A CREATE stops at the index
that is there, and someone must check that it's valid first. The five files in OLD_CREATES are older than this rule.
They say IF NOT EXISTS, so running one again can accept an INVALID index, as it always could. They can't be changed:
the ledger holds their checksums.

A MIGRATION MAY NOT START OR END A TRANSACTION ITSELF: its changes could be committed without its ledger row. Only the
three old files in OLD_TRANSACTIONS may, and they run as they always did.

LIMITS:
  * each of those three commits its own changes before its ledger row is written. If the row then can't be written, the
    changes stay and the version is still listed as missing;
  * a new migration with a function body in BEGIN ATOMIC ... END is refused: the body's semicolons split it, so its END
    looks like the end of a transaction. Use a $$ body instead. This can only refuse a migration, never let one through.
"""
from __future__ import annotations

import contextlib
import hashlib
import re
from pathlib import Path

from apps.core import sqltokens

NO_TXN_LINE = "-- no-transaction"
_NO_TXN_COMMENT = re.compile(r"--\s*no-transaction\b", re.I)

#: The only files that may create an index with IF NOT EXISTS: (the set's ledger, version, file name, SHA-384). FROZEN:
#: a new or changed file must follow the rule. The SHA-384 is the checksum the ledger records.
OLD_CREATES = frozenset({
    ("_sqlx_migrations", 92, "092_skill_calls_read_result_prune_idx.sql",
     "5c09023a470250e72915e280b9ac109f54e77f57a5253bbf17debe1f86d85cf5f0643e2a4b7b917f15dfe45a514e3536"),
    ("_sqlx_migrations", 95, "095_invocation_frames_chain_allow_idx.sql",
     "92bc0977429d326882274710eef3e6f226438b3289bdedeac65b0a88d86575aab5b619ea228a2e0117560e6dfd8ea441"),
    ("_sqlx_migrations", 101, "101_skill_calls_created_at_idx.sql",
     "eadcd470c0eea5c0ca10409f44a7c22385f61b7bd7491425d05e542ae1b320cbce347f913caf22f9d9fb01f221227769"),
    ("_sqlx_migrations", 106, "106_shared_memory_value_trgm_index.sql",
     "6f7efba3cb282341c02c118c8fc1f5355d1d08af464d5fa9a9cd3ca3cb4434deca2db620ae427d0d0d9f261eab026fef"),
    ("meshychat_migrations", 28, "028_list_result_prune_index.sql",
     "16acdf57a48b1677490d61a17898e560126293b668b55c6b249ee02b43ca1503144bf8b6cf7d080e2f00ad6d5a54f434"),
})


#: The only migrations that may hold their own BEGIN and COMMIT, in the same form. FROZEN too.
OLD_TRANSACTIONS = frozenset({
    ("meshychat_migrations", 1, "001_write_side_ownership.sql",
     "ea940c4ed72821169cbd21baba00f717fab58b113e4bddb460702d1e0ccde3e0d51246d0d29ea0ee0e328255ba364fea"),
    ("meshychat_migrations", 12, "012_write_policies_bound_and_frame_retention.sql",
     "f84b942ca6664dbef0c729b17d9580e263ce3712e672de5160a8a4f0e920d4544b4b6b94fdaa5ba9b71859208b376394"),
    ("meshychat_migrations", 46, "046_p2_meshychat_names.sql",
     "61b3f3c2b1b37c226483c72be52ad631a6f73807e769b9c1864c44b9da42122c55bf8c8a60882d1ee5c696b9ddbf0197"),
})


class MigrationRefused(RuntimeError):
    """A pending migration can't be run as it is written, or its ledger changed after the check. It is raised before any
    migration of that set runs."""


def _words(statement: list[sqltokens.Token]) -> list[str]:
    """Its unquoted words in lower case, with "" for anything else: a quoted name or a string is never a keyword."""
    return [t.text if t.kind == "word" else "" for t in statement]


def _is_one_index_statement(words: list[str], if_not_exists: bool = False) -> bool:
    """DROP INDEX CONCURRENTLY IF EXISTS <name>, or CREATE [UNIQUE] INDEX CONCURRENTLY <name>. Only for a file in
    OLD_CREATES (`if_not_exists`) may the CREATE say IF NOT EXISTS."""
    if words[:5] == ["drop", "index", "concurrently", "if", "exists"]:
        return len(words) > 5
    if words[:2] == ["create", "unique"]:
        words = words[:1] + words[2:]
    if if_not_exists and words[:6] == ["create", "index", "concurrently", "if", "not", "exists"]:
        words = words[:3] + words[6:]
    # ON comes straight after when the index has no name. An index really named if or on must be quoted here.
    return words[:3] == ["create", "index", "concurrently"] and len(words) > 3 and words[3] not in ("if", "on")


def _unclear_reindex(statement: list[sqltokens.Token]) -> bool:
    """A REINDEX whose option list holds more than plain words and commas. PostgreSQL also takes an option's name in
    quotes, as in REINDEX ("concurrently") TABLE t, and a quoted word is not a keyword in `_words`."""
    if [t.text for t in statement[:2]] != ["reindex", "("]:
        return False
    for token in statement[2:]:
        if token[:2] == ("other", ")"):
            return False
        if token.kind != "word" and token[:2] != ("other", ","):
            return True
    return True                                              # the list is never closed


def script_plan(raw: bytes, *, if_not_exists: bool = False) -> tuple[str, bool]:
    """(the script's text, whether it runs outside a transaction). Raises ValueError with the reason when it can't be run.
    What is checked is exactly the text that is returned, and PostgreSQL's own rules decide what it says."""
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("it starts with a byte order mark")
    body = raw.decode("utf-8").replace("\r\n", "\n")
    if "\r" in body:
        raise ValueError("it holds a carriage return without a line feed")
    found = sqltokens.tokens(body)
    outside = body.split("\n", 1)[0] == NO_TXN_LINE
    if sum(1 for t in found if t.kind == "comment" and _NO_TXN_COMMENT.match(t.text)) != int(outside):
        raise ValueError(f"{NO_TXN_LINE!r} must be exactly the first line, and be there only once")
    each = sqltokens.statements(found)
    if outside:
        if len(each) != 1 or not _is_one_index_statement(_words(each[0]), if_not_exists):
            raise ValueError("outside a transaction, it must hold exactly one statement: DROP INDEX CONCURRENTLY IF EXISTS, "
                             "or CREATE [UNIQUE] INDEX CONCURRENTLY with a name and without IF NOT EXISTS")
        return body, True
    for statement in each:
        if _unclear_reindex(statement):
            raise ValueError("a REINDEX has options that can't be checked. Use plain words only, without quotes or numbers")
        if _needs_no_transaction(statement):
            raise ValueError(f"CONCURRENTLY can't run in a transaction, and the first line is not {NO_TXN_LINE!r}")
    return body, False


def _needs_no_transaction(statement: list[sqltokens.Token]) -> bool:
    """Is a CONCURRENTLY here one that PostgreSQL refuses in a transaction? Only where a command takes it as an option,
    read by the command's own positions: CREATE [UNIQUE] INDEX CONCURRENTLY, DROP INDEX CONCURRENTLY, REINDEX with
    CONCURRENTLY after its kind or a CONCURRENTLY option that isn't false, and ALTER ... DETACH PARTITION ... CONCURRENTLY.
    The same word anywhere else is a name, as in CREATE VIEW v AS SELECT 1 AS concurrently, which used to be refused
    because the word was counted anywhere (Codex on #700 and #701). REFRESH MATERIALIZED VIEW CONCURRENTLY runs in a
    transaction. Where it isn't clear, it is refused: an index or a partition really named concurrently has to be quoted."""
    words = _words(statement)
    if "concurrently" not in words:
        return False
    if words[0] == "create":
        # A CREATE SCHEMA holds its elements, each starting with CREATE (a reserved word, so never a bare name): only an
        # element that is itself CREATE [UNIQUE] INDEX CONCURRENTLY counts (Codex on #701).
        starts = [i for i, w in enumerate(words) if w == "create"] if words[1:2] == ["schema"] else [0]
        for i in starts:
            rest = words[i + 2:] if words[i + 1:i + 2] == ["unique"] else words[i + 1:]
            if rest[:2] == ["index", "concurrently"]:
                return True
        return False
    if words[0] == "drop":
        return words[1:3] == ["index", "concurrently"]
    if words[0] == "reindex":
        return _reindex_concurrently(statement)
    if words[0] == "alter":
        return _alter_detaches_concurrently(statement)
    return False


def _alter_detaches_concurrently(statement: list[sqltokens.Token]) -> bool:
    """ALTER TABLE [IF EXISTS] [ONLY] <relation> [*] DETACH PARTITION <partition> CONCURRENTLY, read by its structure:
    DETACH PARTITION only in the action position after the relation, and CONCURRENTLY as the statement's last word. Words
    named detach or partition elsewhere, as in ADD COLUMN detach partition COLLATE public.concurrently, are names
    (Codex on #701, third round). A relation that can't be read this way is judged as before: refused if it says
    DETACH and ends with CONCURRENTLY."""
    words = _words(statement)
    if words[:2] != ["alter", "table"]:
        return False
    i = 2
    if words[i:i + 2] == ["if", "exists"]:
        i += 2
    if words[i:i + 1] == ["only"]:
        i += 1
    unclear = words[-1] == "concurrently" and "detach" in words
    # The relation: ONLY may put it in parentheses. A name part, then any number of . name part.
    paren = words[i - 1:i] == ["only"] and i < len(statement) and statement[i][:2] == ("other", "(")
    end = _name_end(statement, i + 1 if paren else i)
    if end is None:
        return unclear
    i = end
    while i < len(statement) and statement[i][:2] == ("other", ".") and (end := _name_end(statement, i + 1)) is not None:
        i = end
    if paren:
        if i >= len(statement) or statement[i][:2] != ("other", ")"):
            return unclear
        i += 1
    if i < len(statement) and statement[i][:2] == ("other", "*"):
        i += 1
    if i >= len(statement) or statement[i].kind != "word":
        return unclear                                       # no action word after the name (u & "x"): not read
    return words[i:i + 2] == ["detach", "partition"] and words[-1] == "concurrently"


def _name_end(statement: list[sqltokens.Token], i: int) -> int | None:
    """Where the name part that starts at token i ends: a word, a quoted name, or a Unicode-escaped name U&"..."
    (written with no spaces, so three touching tokens) with an optional UESCAPE '<c>'. None when there is no name part
    at i (Codex on #701: U&"ta\\0062le" was read as the name U, stopping at &)."""
    if i >= len(statement):
        return None
    t = statement[i]
    if (t[:2] == ("word", "u") and i + 2 < len(statement) and statement[i + 1][:2] == ("other", "&")
            and statement[i + 2].kind == "quoted"
            and statement[i + 1].start == t.start + 1 and statement[i + 2].start == t.start + 2):
        i += 3
        if i + 1 < len(statement) and statement[i][:2] == ("word", "uescape") and statement[i + 1].kind == "string":
            i += 2
        return i
    return i + 1 if t.kind in ("word", "quoted") else None


def _reindex_concurrently(statement: list[sqltokens.Token]) -> bool:
    """REINDEX [ ( option [, ...] ) ] kind [ CONCURRENTLY ] name. An option is a word and an optional value: CONCURRENTLY
    counts unless its value is false, off or no. _unclear_reindex has already refused anything but plain words and commas
    in the list."""
    rest = statement[1:]
    concurrently = False
    if rest and rest[0][:2] == ("other", "("):
        options, current, i = [], [], 1
        while i < len(rest) and rest[i][:2] != ("other", ")"):
            if rest[i][:2] == ("other", ","):
                options.append(current)
                current = []
            else:
                current.append(rest[i].text)
            i += 1
        options.append(current)
        for option in options:
            if option and option[0] == "concurrently":
                concurrently = len(option) == 1 or option[1] not in ("false", "off", "no")
        rest = rest[i + 1:]
    return concurrently or _words(rest)[1:2] == ["concurrently"]


def starts_or_ends_a_transaction(body: str) -> bool:
    """Does any statement of this script start or end a transaction itself? Then it could be committed apart from its
    ledger row: for a migration, applied without being recorded; for a down script, undone while the ledger still says
    applied."""
    return any(_is_transaction_statement(s) for s in sqltokens.statements(sqltokens.tokens(body)))


def _is_transaction_statement(statement: list[sqltokens.Token]) -> bool:
    """BEGIN, COMMIT, ROLLBACK (also TO a savepoint), END, ABORT, START TRANSACTION or PREPARE TRANSACTION. The semicolons
    in a BEGIN ATOMIC body split it, so its END looks like one too, and such a migration is refused."""
    words = _words(statement)
    return (words[0] in ("begin", "commit", "rollback", "end", "abort")
            or words[:2] in (["start", "transaction"], ["prepare", "transaction"]))


def up_plan(path: Path, *, ledger: str, version: int, checksum: bytes) -> tuple[str, bool]:
    """`script_plan` for a migration. `checksum` is what its ledger row will hold, so it must be of these same bytes."""
    raw = path.read_bytes()
    if hashlib.sha384(raw).digest() != checksum:
        raise ValueError("it changed after its checksum was taken")
    this_file = (ledger, version, path.name, checksum.hex())
    body, outside = script_plan(raw, if_not_exists=this_file in OLD_CREATES)
    if this_file not in OLD_TRANSACTIONS and starts_or_ends_a_transaction(body):
        raise ValueError("it starts or ends a transaction itself, so it could be committed without its ledger row")
    return body, outside


@contextlib.contextmanager
def running(conn, outside: bool, *, keep_open: bool = False):
    """A cursor for one script and its ledger row, in that script's mode. The caller's own settings come back afterwards.

    Inside a transaction, both are committed together, or neither is. Outside one, each is committed by itself.
    An open transaction is committed first. With `keep_open` (migrations), it isn't if the script can run in it, so
    what the caller did there is committed or undone with the script."""
    old, old_strings, done = conn.autocommit, None, False
    try:
        # psycopg won't switch to autocommit while a transaction is open, and reading the ledger opens one on a
        # normal connection.
        stays_open = keep_open and not outside and not old
        if conn.info.transaction_status != 0 and not stays_open:
            conn.commit()
        # Any other script is always one transaction with its ledger row, also on an autocommit connection.
        if conn.autocommit != outside:                       # psycopg refuses even the same value in a transaction
            conn.autocommit = outside
        if outside:
            # The session's own value: a caller's SET LOCAL ended with the commit above.
            old_strings = conn.info.parameter_status("standard_conforming_strings")
        with conn.cursor() as cur:
            # A command of its own, because PostgreSQL reads the whole script before it runs any of it.
            cur.execute(f"SET {'' if outside else 'LOCAL '}standard_conforming_strings = on")
            yield cur
        if not outside:
            conn.commit()
        done = True
    except Exception:
        if not outside:
            conn.rollback()
        raise
    finally:
        try:
            # Outside a transaction, the SET stays on the caller's connection, so put the old value back if the
            # connection is still usable and idle (0). In a transaction, SET LOCAL has already ended.
            if old_strings == "off" and conn.info.transaction_status == 0:
                conn.execute("SET standard_conforming_strings = off")
        except Exception:
            if done:                                     # otherwise the script's own error goes on up
                raise
        finally:
            if conn.autocommit != old:
                conn.autocommit = old
