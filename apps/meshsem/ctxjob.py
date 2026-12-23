"""The transcript-context index (v1.1 step 6, PR B; docs/design/context-v1.1-transcript-ingest.md): a walk over committed
context MANIFESTS in commit order into mesh_ctx_chunks and mesh_ctx_vectors (sql_meshychat/047).

Registered in apps/jobs/registry.py as `ctx_embed_catch_up`. OFF unless MESHY_CONTEXT_INDEX is explicitly true: merging
this embeds nothing until the operator turns it on, and turning it off stops the walk where it is (nothing is deleted).

ONE TICK:
  0. Refuse to run when ctx_index_config names a namespace other than the server's context namespace
     (apps/context/validation.namespace): the trigger and the walker must agree on what they index.
  1. Sweep orphaned vectors (pxx point 1): a manifest row deleted outside the walker takes its chunk rows with it
     (ON DELETE CASCADE) and leaves their vectors behind; each tick deletes up to ORPHAN_SWEEP of them.
  2. Yield to the mail: when mesh_embed_catch_up is more than one tick behind, this tick does nothing else.
  3. (transaction) read up to MAX_MANIFESTS manifests after the watermark, by ctx_commit_order.seq, and each one's items.
  4. (no transaction) cut each manifest's items into turn-aware chunks (`turn_chunks`) and embed the chunks whose digest
     has no vector yet, on HQB's providers (providers.embed_in_space), outside any transaction.
  5. (one transaction PER MANIFEST) re-read the watermark FOR UPDATE and refuse if it moved (ConcurrentWalk), replace
     this batch's chunk rows (any earlier manifest of the same (src, gen, batch) too: only one manifest per batch can
     commit, frozen_outbox.py:108 plus E_CONTEXT_WRITE_ONCE, so that delete is a guard), write the new vectors, delete
     the vectors this batch's old rows left orphaned, and advance the watermark past exactly this seq.
  A TRANSIENT failure (no admitted provider, the deadline) never advances the watermark: the next tick retries the same
  manifest. A NON-TRANSIENT failure (a manifest or item that cannot be read as context.v1) counts an attempt on the
  stuck seq; at MAX_ATTEMPTS the dead-letter row and the watermark move commit TOGETHER, so the watermark never passes a
  manifest that is neither indexed nor dead-lettered.
  6. Replay: dead-letter rows an operator set to 'replay' are walked outside the watermark and set 'done' (or back to
     'dead' with one more attempt).

TURN-AWARE CHUNKS. A turn is a user_text item and every item after it up to the next user_text, in ordinal order, within
the batch (items before the batch's first user_text are a turn of their own). Its text is each item's `text` with a
header line "[<item kind>]", items joined by a blank line, deterministically, so a chunk's (first_ord, last_ord,
char_start, char_end) inside that turn text collapse it back to its exact items. Omitted items carry no text and are
skipped. The turn text is cut by graphtext.chunk_spans at CHUNK_CHARS with CHUNK_OVERLAP.

THE GATE. Every shared_memory writer stamps embed_policy 'forbidden'; with MESHY_EMBED_FORBIDDEN_ROWS closed no item's
text is embedded (store.forbidden_rows_open, the mail job's gate), and the walk still advances.

The vectors are never read by search here: step 7 adds the route. They are NOT in mesh_embeddings: search's in-process
index loads that table (100,000-vector ceiling) and F3 transcript volume would fill it (kxxx, pxx).
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import logging
import time

import psycopg
from psycopg.rows import dict_row

from apps.context import validation as ctx_validation
from apps.core import env, rls
from apps.jobs import step as job_step
from apps.jobs.result import TickResult

from . import graphtext, lexical, providers, spaces, store

log = logging.getLogger("meshychat.meshsem.ctxjob")

#: Manifests read per tick: the declared cost bound (B5).
MAX_MANIFESTS = 32
#: Texts per embed call (plus the space's canaries).
SUB_BATCH = 32
#: Chunks embedded per tick, across manifests.
EMBED_PER_TICK = 256
CHUNK_CHARS = 1500
CHUNK_OVERLAP = 200
#: A chunk's most UTF-8 bytes. The embedder's context is 2,048 tokens (llama-server --ctx-size/--ubatch-size 2048 on
#: embeddinggemma-300m), and ONE input over it is refused with HTTP 500 "input (N tokens) is too large", failing the whole
#: request. A token covers at least one byte, so bytes bound tokens from above whatever the script; 1,800 leaves room for
#: the document prompt and the special tokens. CHUNK_CHARS alone does not: 1,500 CJK or emoji characters are 3,000 to 6,000
#: bytes (measured 22 Nov 2026: mostly non-ASCII 1,500-character chunks were refused alone, which froze manifest 23828 and
#: everything behind it). ASCII text of 1,500 characters is 1,500 bytes and is never touched, so its digests do not change.
EMBED_MAX_BYTES = 1800
#: The smallest window the byte split falls back to: 64 characters are at most 256 bytes.
_MIN_SPLIT_CHARS = 64
#: Non-transient failures of one manifest before it is dead-lettered (design step 6.6).
MAX_ATTEMPTS = 5
#: Orphaned vectors deleted per sweep.
ORPHAN_SWEEP = 1000
#: The sweep runs at most this often per space (Codex on #386: not an anti-join over every vector on every tick). A
#: sweep that hits ORPHAN_SWEEP leaves the clock alone, so the backlog is worked off on the following ticks.
SWEEP_EVERY_S = 3600
#: A vector younger than this is never swept: it may be part of a manifest whose embedding spans ticks (the vectors a
#: deadline cut short are kept, Codex on #386), and its chunks are not written yet. The kept ones are ALSO spared past
#: it, while their manifest is unfinished (sql_meshychat/050, Codex on #389): ctx_index_state's kept_seqs and kept_at.
ORPHAN_GRACE_S = 3600
#: The mail embedder is "more than one tick behind" when its next run is this far overdue (its interval is 60 s).
MAIL_BEHIND_S = 120
#: The orphan sweep's own statement limit (ms), inside its own savepoint (_sweep_guarded). The sweep is housekeeping:
#: it must never stop the walk. On production from Sat 14 Nov 2026 (time withheld) its anti-join over mesh_ctx_vectors
#: (933k rows, 4.6 GB) ran into the job's 30 s statement timeout on every tick; the failure rolled back the tick
#: whole, swept_at with it, so the sweep was due again on the next tick and the walk never ran (6,114 manifests
#: behind on Thu 19 Nov). Now a sweep past this limit is rolled back alone, swept_at is set so it is tried again
#: only after SWEEP_EVERY_S, and the walk goes on.
SWEEP_TIMEOUT_MS = 8000
#: WHAT THE WINDOW BOUNDS (codex-bxxxxx-cli 3dd7bb, a decision, not an oversight): every housekeeping statement AFTER
#: the first is cut by the server at the window's end. The first statement (_OPEN_WINDOW: a settings read, no table,
#: no lock) and the savepoint commands themselves run under the caller's own limit. So the walk regains control within
#: the window plus a few utility round trips, not within a strict client-side wall-clock bound. A strict bound would
#: need a client-side cancel watchdog; it is not added, because the walk's own statements have no wall-clock cutoff
#: either (the job runner's body is synchronous, bounded only by its per-statement limit), and the failure this fixes
#: was a 30 s anti-join, not a slow utility command.
#: The cool-down mark's own limit (ms), for its statement and its lock wait (_mark_swept).
COOLDOWN_LIMIT_MS = 2000

_SELECT_MANIFESTS = (
    "SELECT o.seq, sm.id, sm.key, sm.value FROM ctx_commit_order o "
    "JOIN shared_memory sm ON sm.id = o.memory_id "
    "WHERE o.seq > %(after)s AND o.kind = 'write' AND sm.namespace = %(ns)s "
    # Dead-lettered in this space (dead or awaiting replay): replay is their only way back in, so a re-walk from the
    # start does not stall MAX_ATTEMPTS ticks on each old poison manifest (a reviewer on #386).
    "AND NOT EXISTS (SELECT 1 FROM ctx_dead_letter d WHERE d.space = %(space)s AND d.seq = o.seq "
    "AND d.state IN ('dead', 'replay')) "
    "ORDER BY o.seq ASC LIMIT %(limit)s"
)
_SELECT_ITEMS = ("SELECT key, value, embed_policy FROM shared_memory "
                 "WHERE namespace = %s AND key = ANY(%s) AND is_head")


def enabled() -> bool:
    """MESHY_CONTEXT_INDEX, explicitly true; anything else (unset, "0", a typo) reads OFF."""
    return env.env_flag("MESHY_CONTEXT_INDEX", "MESHY_CONTEXT_INDEX", default=False)


class ConcurrentWalk(RuntimeError):
    """The watermark moved between this tick's read and a write: another walker ran. Nothing of this manifest is written."""


class ConfigMismatch(RuntimeError):
    """ctx_index_config names another namespace than the server's context namespace."""


class Unreadable(ValueError):
    """A manifest or one of its items cannot be read as context.v1: a NON-transient failure."""


class ChunkRefused(Unreadable):
    """The embedder answers a canary-only call but refuses ONE chunk on its own (for example "input is too large"). A
    NON-transient failure of the manifest: it counts toward MAX_ATTEMPTS and dead-letters, so one chunk can never hold
    the watermark, and every manifest behind it, for good (manifest 23828, 20 to 22 Nov 2026: 79 ticks, none dead-lettered,
    because every refusal was read as an outage). The message names sizes and the provider's verdict, never the text."""


@dataclasses.dataclass(frozen=True)
class Chunk:
    chunk_no: int
    first_ord: int
    last_ord: int
    char_start: int
    char_end: int
    time_first: str
    time_last: str
    text: str


@dataclasses.dataclass(frozen=True)
class Report:
    space: str
    enabled: bool
    gate_open: bool
    manifests_read: int
    manifests_indexed: int
    chunks_written: int
    embedded: int
    reused: int
    dead_lettered: int
    replayed: int
    orphans_swept: int
    stopped: str | None
    more: bool
    #: What each embed provider did when the walk stopped on "provider_unavailable"
    #: (providers.EmbedUnavailable.attempts); empty otherwise.
    attempts: tuple = ()


# ------------------------------------------------------------------ the text rules (no database)

def _item_key(seat, src, gen, batch, ordinal) -> str:
    return f"ctx/{seat}/{src}/{int(gen):04d}/{int(batch):06d}/{int(ordinal):010d}"


def manifest_coordinates(value) -> tuple[str, str, int, int, list[int]]:
    """(seat, src, gen, batch, ordinals) of a stored manifest value, or Unreadable."""
    if not isinstance(value, dict) or value.get("kind") != "manifest":
        raise Unreadable("not a context.v1 manifest")
    try:
        seat, src = str(value["seat"]), str(value["src"])
        gen, batch = int(value["gen"]), int(value["batch"])
        ordinals = [int(entry[0]) for entry in value["items"]]
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise Unreadable(f"manifest field missing or malformed ({type(exc).__name__})") from None
    if ordinals != sorted(ordinals) or len(set(ordinals)) != len(ordinals):
        raise Unreadable("manifest ordinals are not strictly increasing")
    return seat, src, gen, batch, ordinals


def _instant(t: str) -> _dt.datetime:
    """An item's ISO-8601 time as an aware instant, for ordering (a trailing Z reads as UTC)."""
    v = _dt.datetime.fromisoformat(t[:-1] + "+00:00" if t.endswith("Z") else t)
    return v if v.tzinfo is not None else v.replace(tzinfo=_dt.timezone.utc)


def in_turn_text(v: dict) -> bool:
    """Whether an item is part of its turn's text. A hit's item_kinds (ctxsearch._texts) reads this same rule."""
    return v.get("item") != "omitted" and isinstance(v.get("text"), str) and bool(v["text"].strip())


def _fit_spans(text: str, start: int, end: int, overlap: int, max_bytes: int = EMBED_MAX_BYTES) -> list[tuple[int, int]]:
    """Spans (offsets into `text`) covering text[start:end], each within EMBED_MAX_BYTES of UTF-8. The span itself when
    it already fits, which is every ASCII chunk. Otherwise the span is re-cut with a smaller window, the same break rules
    (graphtext.chunk_spans), until every piece fits; at 64 characters it must."""
    piece = text[start:end]
    size = len(piece.encode("utf-8"))
    if size <= max_bytes:
        return [(start, end)]
    window = max(_MIN_SPLIT_CHARS, len(piece) * max_bytes // size)
    while True:
        spans = graphtext.chunk_spans(piece, max_chars=window, overlap=min(overlap, window // 4))
        if window <= _MIN_SPLIT_CHARS or all(len(piece[a:b].encode("utf-8")) <= max_bytes for a, b in spans):
            return [(start + a, start + b) for a, b in spans]
        window = max(_MIN_SPLIT_CHARS, window * 3 // 4)


def turn_chunks(items: list[dict], *, max_chars: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP,
                max_bytes: int | None = EMBED_MAX_BYTES) -> list[Chunk]:
    """Turn-aware chunks of one batch's items (dicts with ordinal, item, text, time; in any order). See the module doc.

    `max_bytes` is EMBED_MAX_BYTES for every NEW cut. `None` is the rule before it existed (character windows only): a
    chunk indexed under that rule keeps its stored spans, so the search that rebuilds a hit's text tries it too
    (ctxsearch._rebuild_manifest_group, Codex on #679)."""
    ordered = sorted(items, key=lambda v: int(v["ordinal"]))
    turns: list[list[dict]] = []
    for v in ordered:
        if not in_turn_text(v):
            continue
        if not turns or v.get("item") == "user_text":
            turns.append([])
        turns[-1].append(v)
    out: list[Chunk] = []
    for turn in turns:
        parts, ranges, pos = [], [], 0
        for v in turn:
            block = f"[{v.get('item')}]\n{v['text']}"
            if parts:
                pos += 2                                             # the blank line joining two items
            ranges.append((pos, pos + len(block), int(v["ordinal"]), str(v["time"])))
            parts.append(block)
            pos += len(block)
        text = "\n\n".join(parts)
        spans = graphtext.chunk_spans(text, max_chars=max_chars, overlap=overlap)
        if max_bytes is not None:
            spans = [s for a, b in spans for s in _fit_spans(text, a, b, overlap, max_bytes)]
        for start, end in spans:
            inside = [r for r in ranges if r[0] < end and r[1] > start]
            # The chunk spans the EARLIEST and LATEST of its items' times, not the first and last item's: times
            # inside a turn need not increase with the ordinal (pxx, Codex on #389/#390), and the `since`
            # filter and retention read these bounds. Text and provenance stay in ordinal order.
            times = [r[3] for r in inside]
            out.append(Chunk(chunk_no=len(out), first_ord=inside[0][2], last_ord=inside[-1][2],
                             char_start=start, char_end=end, time_first=min(times, key=_instant),
                             time_last=max(times, key=_instant),
                             text=text[start:end]))
    return out


def _gated(items: list[dict], gate: bool) -> list[dict]:
    """The items whose text may be embedded: all of them with the gate open, else none stamped 'forbidden'."""
    return [v for v in items if gate or v.get("_embed_policy") != "forbidden"]


def chunk_digest(space: spaces.Space, text: str) -> tuple[str, str]:
    """(prompted, sha256 of prompted): the digest is of the exact string embedded, as in embedjob."""
    prompted = space.document(text)
    return prompted, hashlib.sha256(prompted.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ the database steps

def _check_config(cur) -> str:
    cur.execute("SELECT namespace FROM ctx_index_config WHERE id = 1")
    row = cur.fetchone()
    want = ctx_validation.namespace()
    got = None if row is None else (row["namespace"] if isinstance(row, dict) else row[0])
    if got != want:
        raise ConfigMismatch(f"ctx_index_config names {got!r}, the server's context namespace is {want!r}: "
                             "the commit trigger and the walker would index different namespaces")
    return want


def _ensure_state(cur, space: spaces.Space) -> dict:
    cur.execute("INSERT INTO ctx_index_state (space) VALUES (%s) ON CONFLICT (space) DO NOTHING", (space.name,))
    cur.execute("SELECT * FROM ctx_index_state WHERE space = %s", (space.name,))
    return cur.fetchone()


def _space_lock(cur, space: spaces.Space) -> None:
    """One transaction-scoped lock per space, taken by the orphan sweep and by EVERY write transaction (main walk and
    replay), so the sweep can never delete a vector between a writer's check and its commit (pxx point 1).
    Key 1835233134, not the commit stamps' 1835233133, so the two families never share a slot."""
    cur.execute("SELECT pg_advisory_xact_lock(1835233134, hashtext(%s))", (space.name,))


class _SweepOutOfTime(Exception):
    """The sweep's share of the housekeeping window is spent before its next statement (_sweep_limit)."""


class _SweepSkipped(Exception):
    """The sweep cannot run safely now (its space lock is held by a writer); a later tick runs it. No cool-down mark."""


#: The exact primary message Postgres gives a statement cancelled by statement_timeout, in the C and English locales.
TIMEOUT_MESSAGE = "canceling statement due to statement timeout"
#: Housekeeping shorter than this is not started at all (nothing to mark: no maintenance SQL ran).
MIN_SWEEP_S = 0.5
#: A cool-down mark with less time than this left is not attempted; the sweep is then due again next tick.
MIN_MARK_MS = 200


def _sweep_limit(cur, until: float | None) -> None:
    """Before each sweep statement: the time left until `until` becomes that statement's limit, so the statements
    together stay inside one window (Codex on #667). Nothing when `until` is None; _SweepOutOfTime when nothing is
    left."""
    if until is None:
        return
    left_ms = int((until - _now()) * 1000)
    if left_ms <= 0:
        raise _SweepOutOfTime()
    cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(left_ms),))


def _locale_ok(lc_messages: str | None) -> bool:
    """Whether this session's server messages are in a locale whose statement-timeout text TIMEOUT_MESSAGE matches:
    C, POSIX or English. Postgres gives a statement timeout and an explicit cancel the same SQLSTATE 57014 and tells
    them apart only by the message (codex-bxxxxx-cli on #667), so with any other locale housekeeping is skipped."""
    lc = (lc_messages or "").strip().lower()
    return lc in ("c", "posix") or lc.startswith("c.") or lc.startswith("en")


def _statement_timed_out(exc: BaseException) -> bool:
    """A QueryCanceled raised by statement_timeout, not by an explicit cancel (the primary message, see _locale_ok)."""
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None)
    if primary:
        return primary.strip().lower() == TIMEOUT_MESSAGE
    return TIMEOUT_MESSAGE in str(exc).lower()


def _sweep_budget(deadline: float | None) -> float:
    """The whole housekeeping window in seconds (sweep AND its cool-down mark): SWEEP_TIMEOUT_MS, and never more than
    a third of the tick's time left, so two thirds stay reserved for the walk."""
    budget = SWEEP_TIMEOUT_MS / 1000.0
    if deadline is not None:
        budget = min(budget, max(0.0, deadline - _now()) / 3.0)
    return budget


#: The ONE statement of the housekeeping that runs before its window is in force: it reads the session's current
#: statement and lock limits and its message locale (a MATERIALIZED CTE, so it is evaluated before the outer target list
#: even if the planner could flatten a plain subquery, codex-kxxx-cli b6d9b4) and then sets the window as the
#: statement limit. It reads no table and takes no lock (codex-bxxxxx-cli 1d7241, codex-kxxx-cli 2b353d).
_OPEN_WINDOW = ("WITH w AS MATERIALIZED (SELECT current_setting('statement_timeout') AS was, "
                "current_setting('lock_timeout') AS was_lock, current_setting('lc_messages') AS lc) "
                "SELECT w.was, w.was_lock, w.lc, set_config('statement_timeout', %s, true) AS window FROM w")
#: Puts back exactly the limits _OPEN_WINDOW read (a caller's own session-level SETs included).
_RESTORE_LIMITS = "SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)"


def _sweep_guarded(conn, cur, space: spaces.Space, deadline: float | None = None) -> int:
    """The orphan sweep as optional housekeeping that can never take the walk's time (the note at SWEEP_TIMEOUT_MS).

    One window, _sweep_budget, and ONE housekeeping savepoint whose first statement (_OPEN_WINDOW, no table, no lock)
    reads the current limits and the message locale and sets the window as the statement limit, so the locale is known
    before anything can time out under the window and everything after runs under it (codex-bxxxxx-cli 1d7241,
    codex-kxxx-cli 2b353d). The sweep gets the window less COOLDOWN_LIMIT_MS, in a savepoint of
    its own, and gives up its space lock rather than wait for it (_SweepSkipped, no mark). A sweep that runs out of its
    share is rolled back alone and marked (_mark_swept). The limits come back as _OPEN_WINDOW read them (a caller's
    session-level SETs included) on the way out, or with the savepoint when it is rolled back. Nothing starts when the window is
    under MIN_SWEEP_S; a locale _statement_timed_out cannot read skips it; a statement timeout anywhere in the
    housekeeping rolls it back and the walk goes on; an explicit cancel, a lock timeout of the sweep and every other
    error stand."""
    window = _sweep_budget(deadline)
    if window < MIN_SWEEP_S:
        log.info("ctx orphan sweep for %s skipped: %.2f s of housekeeping window left", space.name, window)
        return 0
    start = _now()
    hk_until = start + window
    sweep_until = hk_until - COOLDOWN_LIMIT_MS / 1000.0
    if sweep_until - start < MIN_SWEEP_S:
        sweep_until = hk_until                      # too short to keep a mark reserve: the mark is then skipped
    try:
        with conn.transaction():
            cur.execute(_OPEN_WINDOW, (str(int(window * 1000)),))
            row = cur.fetchone()
            restore = (row["was"], row["was_lock"])
            if not _locale_ok(row["lc"]):
                log.warning("ctx orphan sweep for %s skipped: lc_messages %r is not C or English, so a statement "
                            "timeout cannot be told from a cancel", space.name, row["lc"])
                raise _SweepSkipped("unsupported locale")   # rolled back: the limits come back with no statement
            swept = _sweep_inner(conn, cur, space, start, sweep_until, hk_until)
            cur.execute(_RESTORE_LIMITS, restore)
        return swept
    except _SweepSkipped:
        return 0
    except psycopg.errors.QueryCanceled as exc:
        if not _statement_timed_out(exc):
            raise
        log.warning("ctx orphan sweep for %s: its housekeeping ran out of its %.1f s window and was rolled back; the "
                    "walk goes on", space.name, window)
        return 0


def _sweep_inner(conn, cur, space: spaces.Space, start: float, sweep_until: float, hk_until: float) -> int:
    """Inside the housekeeping savepoint: the sweep in its own savepoint, then the mark when it ran out of time."""
    try:
        with conn.transaction():
            return _sweep_orphans(cur, space, sweep_until)
    except _SweepSkipped as why:
        log.info("ctx orphan sweep for %s skipped: %s", space.name, why)
        return 0
    except _SweepOutOfTime:
        pass
    except psycopg.errors.QueryCanceled as exc:
        if not _statement_timed_out(exc):
            raise
    log.warning("ctx orphan sweep for %s ran out of its %.1f s and was rolled back; the walk goes on",
                space.name, sweep_until - start)
    _mark_swept(conn, cur, space, hk_until)
    return 0


def _mark_swept(conn, cur, space: spaces.Space, until: float) -> bool:
    """The cool-down mark after a sweep that ran out of time, inside what is left of the housekeeping window (at most
    COOLDOWN_LIMIT_MS) for its statement and its lock wait, in a savepoint of its own. Not attempted under MIN_MARK_MS.
    False (and a warning) when it is not written: the sweep is then due again on the next tick. The housekeeping
    savepoint around it puts the limits back."""
    left_ms = min(COOLDOWN_LIMIT_MS, int((until - _now()) * 1000))
    if left_ms < MIN_MARK_MS:
        log.warning("ctx orphan sweep for %s: no time left for its cool-down mark (%d ms); the sweep runs again next "
                    "tick", space.name, left_ms)
        return False
    try:
        with conn.transaction():
            cur.execute("SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                        (str(left_ms), str(left_ms)))
            cur.execute("INSERT INTO ctx_index_state (space, swept_at) VALUES (%s, now()) "
                        "ON CONFLICT (space) DO UPDATE SET swept_at = now()", (space.name,))
        return True
    except (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable) as exc:
        if isinstance(exc, psycopg.errors.QueryCanceled) and not _statement_timed_out(exc):
            raise
        log.warning("ctx orphan sweep for %s: its cool-down mark could not be written in %d ms (%s); the sweep runs "
                    "again next tick", space.name, left_ms, type(exc).__name__)
        return False


def _try_space_lock(cur, space: spaces.Space) -> bool:
    """_space_lock's lock, tried and never waited for: the optional sweep gives way to a writer holding it."""
    cur.execute("SELECT pg_try_advisory_xact_lock(1835233134, hashtext(%s)) AS got", (space.name,))
    return bool(cur.fetchone()["got"])


def _sweep_orphans(cur, space: spaces.Space, until: float | None = None) -> int:
    """Vectors (and their lexical terms, sql_meshychat/048) that no chunk occurrence names any more. Returns vectors.

    With `until` (a _now() time, from _sweep_guarded): a due check with no lock first, then the space lock TRIED, not
    waited for (a writer holds it: _SweepSkipped), then the due check again under the lock; every statement first gets
    the time left as its limit (_sweep_limit). Without `until` (direct calls): the space lock is waited for, as before.
    """
    _sweep_limit(cur, until)
    cur.execute("SELECT swept_at IS NULL OR swept_at <= now() - make_interval(secs => %s) AS due "
                "FROM ctx_index_state WHERE space = %s", (SWEEP_EVERY_S, space.name))
    first = cur.fetchone()
    if first is not None and not first["due"]:
        return 0
    if until is None:
        _space_lock(cur, space)
    else:
        _sweep_limit(cur, until)
        if not _try_space_lock(cur, space):
            raise _SweepSkipped("its space lock is held by a writer; a later tick sweeps")
    _sweep_limit(cur, until)
    cur.execute("INSERT INTO ctx_index_state (space) VALUES (%s) ON CONFLICT (space) DO NOTHING", (space.name,))
    _sweep_limit(cur, until)
    cur.execute("SELECT swept_at IS NULL OR swept_at <= now() - make_interval(secs => %s) AS due "
                "FROM ctx_index_state WHERE space = %s FOR UPDATE", (SWEEP_EVERY_S, space.name))
    if not cur.fetchone()["due"]:
        return 0
    # Unfinished manifests' kept vectors (sql_meshychat/050): every kept seq still to walk (above the watermark with its
    # commit-order row present, or a dead letter marked for replay) keeps the set alive, and the set spares everything
    # unreferenced since kept_at, whatever its age. Seqs written, dead-lettered or gone drop out here; an empty set clears.
    _sweep_limit(cur, until)
    cur.execute("SELECT s.kept_seqs, s.kept_at, ARRAY(SELECT k FROM unnest(s.kept_seqs) AS k WHERE "
                " (k > COALESCE(s.watermark_seq, 0) AND EXISTS (SELECT 1 FROM ctx_commit_order o WHERE o.seq = k)) "
                " OR EXISTS (SELECT 1 FROM ctx_dead_letter d WHERE d.space = s.space AND d.seq = k AND d.state = 'replay')"
                " ORDER BY k) AS live FROM ctx_index_state s WHERE s.space = %s", (space.name,))
    k = cur.fetchone()
    live = list(k["live"])
    spare = k["kept_at"] if live else None
    if k["kept_at"] is not None and not live:
        _sweep_limit(cur, until)
        cur.execute("UPDATE ctx_index_state SET kept_seqs = NULL, kept_at = NULL WHERE space = %s", (space.name,))
    elif live != sorted(k["kept_seqs"] or []):
        _sweep_limit(cur, until)
        cur.execute("UPDATE ctx_index_state SET kept_seqs = %s WHERE space = %s", (live, space.name))
    _sweep_limit(cur, until)
    cur.execute("DELETE FROM mesh_ctx_vectors v WHERE (v.space, v.text_sha256) IN ("
                " SELECT x.space, x.text_sha256 FROM mesh_ctx_vectors x WHERE x.space = %s AND NOT EXISTS ("
                "  SELECT 1 FROM mesh_ctx_chunks c WHERE c.space = x.space AND c.text_sha256 = x.text_sha256)"
                " AND x.created_at <= now() - make_interval(secs => %s)"
                " AND (%s::timestamptz IS NULL OR x.created_at < %s::timestamptz) LIMIT %s)",
                (space.name, ORPHAN_GRACE_S, spare, spare, ORPHAN_SWEEP))
    swept = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    # Lexical rows are written only with their chunks (never ahead, as kept vectors are), so they need no grace.
    _sweep_limit(cur, until)
    cur.execute("DELETE FROM mesh_ctx_lexical l WHERE (l.space, l.text_sha256) IN ("
                " SELECT x.space, x.text_sha256 FROM mesh_ctx_lexical x WHERE x.space = %s AND NOT EXISTS ("
                "  SELECT 1 FROM mesh_ctx_chunks c WHERE c.space = x.space AND c.text_sha256 = x.text_sha256)"
                " LIMIT %s)", (space.name, ORPHAN_SWEEP))
    lex = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    if swept < ORPHAN_SWEEP and lex < ORPHAN_SWEEP:
        _sweep_limit(cur, until)
        cur.execute("UPDATE ctx_index_state SET swept_at = now() WHERE space = %s", (space.name,))
    return swept


def _mail_behind(cur) -> bool:
    cur.execute("SELECT next_run_at < now() - make_interval(secs => %s) AS behind FROM background_job_leases "
                "WHERE job_name = 'mesh_embed_catch_up'", (MAIL_BEHIND_S,))
    row = cur.fetchone()
    return bool(row and (row["behind"] if isinstance(row, dict) else row[0]))


def _item_keys(manifest_value) -> list[str]:
    seat, src, gen, batch, ordinals = manifest_coordinates(manifest_value)
    return [_item_key(seat, src, gen, batch, o) for o in ordinals]


def _validated_item(row: dict) -> dict:
    """Validate one stored context.v1 item row (`value` + `embed_policy`), or raise Unreadable."""
    v = row["value"]
    if not isinstance(v, dict) or v.get("kind") != "item" or not isinstance(v.get("time"), str):
        raise Unreadable("an item is not a context.v1 item")
    # The validator binds these, but a row written around it must dead-letter, not fail the tick (pxx).
    if type(v.get("ordinal")) is not int:
        raise Unreadable("an item's ordinal is not an integer")
    try:
        _instant(v["time"])
    except ValueError as exc:
        raise Unreadable(f"an item's time is not ISO-8601: {exc}") from None
    return {**v, "_embed_policy": row["embed_policy"]}


def _load_items(cur, ns: str, manifest: dict) -> tuple[tuple, list[dict]]:
    """((seat, src, gen, batch), the item values with their embed_policy) or Unreadable."""
    seat, src, gen, batch, _ordinals = manifest_coordinates(manifest["value"])
    keys = _item_keys(manifest["value"])
    cur.execute(_SELECT_ITEMS, (ns, keys))
    found = {r["key"]: r for r in cur.fetchall()}
    missing = [k for k in keys if k not in found]
    if missing:
        raise Unreadable(f"{len(missing)} of the manifest's items are not stored")
    return (seat, src, gen, batch), [_validated_item(found[k]) for k in keys]


class VectorGone(RuntimeError):
    """A digest planned as reusable has no vector at write time (swept before this transaction took the space lock).
    TRANSIENT: nothing of the manifest is written and the watermark stays; the next tick re-plans and re-embeds it."""


def _write_manifest(cur, space: spaces.Space, ns: str, manifest: dict, coords: tuple, project, chunks: list[Chunk],
                    digests: list[str], vectors: dict[str, bytes]) -> tuple[int, int]:
    """One manifest's rows, in the caller's transaction, which already holds the space lock. Returns (chunks written,
    orphans removed). Re-checks, inside this transaction, that every planned item is still stored (pxx point
    2: an item deleted while the chunks were embedded must not be indexed) and that every digest it names has a
    vector (point 1)."""
    # The manifest row itself, FOR SHARE (a reviewer on #386): deleted, it is unreadable; no longer the head of its key,
    # a newer version of the batch exists (walked later, or already), so this older one writes nothing. A replay or a
    # re-walk of an old seq therefore never puts a superseded batch back over the current one, even when the current
    # version produced no chunks.
    cur.execute("SELECT is_head FROM shared_memory WHERE id = %s FOR SHARE", (manifest["id"],))
    row = cur.fetchone()
    if row is None:
        raise Unreadable("the manifest was deleted between planning and writing")
    if not row["is_head"]:
        return 0, 0
    keys = _item_keys(manifest["value"])
    # FOR SHARE, not a count (pxx point 1): the planned items stay locked until this transaction ends, so a
    # delete that starts after the check waits for the commit instead of slipping between the check and the write.
    cur.execute("SELECT key FROM shared_memory WHERE namespace = %s AND key = ANY(%s) AND is_head FOR SHARE",
                (ns, keys))
    if len(cur.fetchall()) != len(keys):
        raise Unreadable("the manifest's items changed between planning and writing")
    seat, src, gen, batch = coords
    # Bound to the seat too (Codex on #387): two seats with the same src, gen and batch never replace each other's.
    cur.execute("SELECT DISTINCT text_sha256 FROM mesh_ctx_chunks WHERE space = %s AND namespace = %s AND seat = %s "
                "AND src = %s AND gen = %s AND batch = %s", (space.name, ns, seat, src, gen, batch))
    old = {r["text_sha256"] for r in cur.fetchall()}
    cur.execute("DELETE FROM mesh_ctx_chunks WHERE space = %s AND namespace = %s AND seat = %s AND src = %s AND gen = %s "
                "AND batch = %s", (space.name, ns, seat, src, gen, batch))
    for sha, raw in vectors.items():
        cur.execute("INSERT INTO mesh_ctx_vectors (space, text_sha256, dim, vector) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (space, text_sha256) DO NOTHING", (space.name, sha, space.dims, raw))
    wanted = sorted(set(digests))
    if wanted:
        cur.execute("SELECT text_sha256 FROM mesh_ctx_vectors WHERE space = %s AND text_sha256 = ANY(%s)",
                    (space.name, wanted))
        present = {r["text_sha256"] for r in cur.fetchall()}
        if present != set(wanted):
            raise VectorGone(f"{len(set(wanted) - present)} planned vector(s) were swept before the write")
    # The lexical arm's terms, one row per digest, of the chunk's text (not the prompt), as the vectors are shared.
    seen_lex: set[str] = set()
    for ch, sha in zip(chunks, digests):
        if sha in seen_lex:
            continue
        seen_lex.add(sha)
        lexemes, tfs = lexical.terms(ch.text)
        cur.execute("INSERT INTO mesh_ctx_lexical (space, text_sha256, derivation, lexemes, tfs) VALUES (%s, %s, %s, "
                    "%s, %s) ON CONFLICT (space, text_sha256) DO UPDATE SET derivation = EXCLUDED.derivation, "
                    "lexemes = EXCLUDED.lexemes, tfs = EXCLUDED.tfs WHERE mesh_ctx_lexical.derivation <> "
                    "EXCLUDED.derivation",
                    (space.name, sha, lexical.DERIVATION, lexemes, tfs))
    for ch, sha in zip(chunks, digests):
        cur.execute("INSERT INTO mesh_ctx_chunks (src_id, space, namespace, chunk_no, seat, src, gen, batch, project, "
                    "first_ord, last_ord, char_start, char_end, time_first, time_last, text_sha256) VALUES (%s, %s, %s, "
                    "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (manifest["id"], space.name, ns, ch.chunk_no, seat, src, gen, batch, project, ch.first_ord,
                     ch.last_ord, ch.char_start, ch.char_end, ch.time_first, ch.time_last, sha))
    # The newest INDEXED gen of this source (pxx point 2): recorded for every manifest, chunks or not, so a
    # newest gen made only of omissions retires the older gen from retrieval.
    cur.execute("INSERT INTO ctx_source_gen (space, namespace, seat, src, gen) VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (space, namespace, seat, src) DO UPDATE SET "
                "gen = GREATEST(ctx_source_gen.gen, EXCLUDED.gen), updated_at = now() RETURNING gen",
                (space.name, ns, seat, src, gen))
    newest = int(cur.fetchone()["gen"])
    # Only the newest indexed gen's rows stay `current` (sql_meshychat/051, pxx): keyed on the gen the upsert
    # LEAVES, so a manifest of an older gen written after a newer one was recorded has its own rows (just inserted,
    # DEFAULT true) flipped here too. Same transaction as the upsert and the chunk writes, under the space lock.
    cur.execute("UPDATE mesh_ctx_chunks SET current = false WHERE space = %s AND namespace = %s AND seat = %s "
                "AND src = %s AND gen < %s AND current", (space.name, ns, seat, src, newest))
    removed = 0
    gone = sorted(old - set(digests))
    if gone:
        cur.execute("DELETE FROM mesh_ctx_vectors v WHERE v.space = %s AND v.text_sha256 = ANY(%s) AND NOT EXISTS ("
                    " SELECT 1 FROM mesh_ctx_chunks c WHERE c.space = v.space AND c.text_sha256 = v.text_sha256)",
                    (space.name, gone))
        removed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        cur.execute("DELETE FROM mesh_ctx_lexical l WHERE l.space = %s AND l.text_sha256 = ANY(%s) AND NOT EXISTS ("
                    " SELECT 1 FROM mesh_ctx_chunks c WHERE c.space = l.space AND c.text_sha256 = l.text_sha256)",
                    (space.name, gone))
    return len(chunks), removed


def _dead_letter(cur, space: spaces.Space, manifest: dict, reason: str, attempts: int) -> None:
    cur.execute("INSERT INTO ctx_dead_letter (seq, memory_id, space, reason, attempts) VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (space, seq) DO UPDATE SET reason = EXCLUDED.reason, attempts = EXCLUDED.attempts, "
                "state = 'dead', at = now()", (manifest["seq"], manifest["id"], space.name, reason[:500], attempts))


def _reference(conn, space: spaces.Space, budget_s: float, attempts_out: list | None = None):
    """The space's reference canaries, recorded (write-once, store.record_reference) when none exists yet. Returns the
    STORED reference, so vectors embedded after this are admitted against what the space actually holds, whoever
    recorded it first. None when no provider is admitted; then `attempts_out`, when given, receives what each provider
    did (EmbedUnavailable.attempts), so the job's failure line can name it. Used by the main walk and by replay alike
    (pxx point 4: a replay with no main work must still be able to run)."""
    with rls.projection_writer(conn):
        with conn.cursor(row_factory=dict_row) as cur:
            store.ensure_state(cur, space)
            ref = store.reference_of(store.read_state(cur, space), space)
    if ref is not None:
        return ref
    try:
        got = providers.embed_in_space(space, [], None, budget_s=budget_s, record_if_unreferenced=True)
    except providers.EmbedUnavailable as unavailable:
        if attempts_out is not None:
            attempts_out.extend(unavailable.attempts)
        return None
    with rls.projection_writer(conn):
        with conn.cursor(row_factory=dict_row) as cur:
            return store.record_reference(cur, space, got.canary_vectors, got.provider_id)


#: The clock the embed loop checks its deadline against (a seam for tests; production is time.monotonic).
_now = time.monotonic


class _Deadline(RuntimeError):
    """The tick's deadline came between sub-batches. `vectors` holds those already embedded, which the caller keeps
    (`_keep_vectors`) so the next tick resumes instead of starting the manifest over (Codex on #386)."""

    def __init__(self, vectors: dict[str, bytes] | None = None):
        super().__init__("the tick's deadline came before the manifest was embedded")
        self.vectors = dict(vectors or {})


def _keep_vectors(conn, space: spaces.Space, vectors: dict[str, bytes], seq: int) -> None:
    """Store vectors a deadline cut short, ahead of their chunks, and mark manifest `seq` as holding kept work, so the
    sweep spares them until it is finished (sql_meshychat/050). Content-addressed and idempotent."""
    if not vectors:
        return
    with rls.projection_writer(conn):
        with conn.cursor() as cur:
            _space_lock(cur, space)
            for sha, raw in vectors.items():
                cur.execute("INSERT INTO mesh_ctx_vectors (space, text_sha256, dim, vector) VALUES (%s, %s, %s, %s) "
                            "ON CONFLICT (space, text_sha256) DO NOTHING", (space.name, sha, space.dims, raw))
            # now() is this transaction's start, so every vector inserted above has created_at >= kept_at. `seq` joins
            # the set of unfinished owners; it never replaces another (codex-pxx-cli round 2, P2-1).
            cur.execute("UPDATE ctx_index_state SET kept_seqs = CASE WHEN %s = ANY(COALESCE(kept_seqs, '{}')) "
                        "THEN kept_seqs ELSE array_append(COALESCE(kept_seqs, '{}'), %s) END, "
                        "kept_at = COALESCE(kept_at, now()) WHERE space = %s", (seq, seq, space.name))


def _embed(space: spaces.Space, todo: list[tuple[str, str]], reference, deadline: float | None) -> dict[str, bytes]:
    """Vectors for (prompt, digest) pairs, SUB_BATCH at a time, checking the deadline before EVERY call (pxx
    point 5). EmbedUnavailable and _Deadline propagate; nothing is written by this function.

    A call that does not fit what is left of the tick fails inside the provider as EmbedUnavailable (its timeout is the
    remaining budget). When sub-batches finished before it, that is a deadline with progress, not an outage: it is
    raised as _Deadline carrying them, so the caller keeps them (pxx, Codex on #387/#390). With nothing
    finished it stays EmbedUnavailable, which the job reports as an error every tick."""
    out: dict[str, bytes] = {}
    for start in range(0, len(todo), SUB_BATCH):
        if deadline is not None and _now() >= deadline:
            raise _Deadline(out)
        part = todo[start:start + SUB_BATCH]
        budget = 20.0 if deadline is None else max(0.1, deadline - _now())
        try:
            got = providers.embed_in_space(space, [p for p, _d in part], reference, budget_s=budget)
        except providers.EmbedUnavailable as exc:
            if out:
                raise _Deadline(out) from exc
            for d, vec in _isolate(space, part, reference, deadline, exc).items():
                out[d] = spaces.encode(vec)
            continue
        for (_p, d), vec in zip(part, got.vectors):
            out[d] = spaces.encode(vec)
    return out


def _left(deadline: float | None) -> float:
    return 20.0 if deadline is None else deadline - _now()


def _verdicts(exc: providers.EmbedUnavailable) -> str:
    """What each provider did, without any text of the request: id, verdict and the provider's own short reason."""
    return "; ".join(f"{a.get('id')}: {a.get('verdict')} {str(a.get('reason', ''))[:80]}".strip()
                     for a in exc.attempts)[:240] or str(exc)[:240]


#: HTTP statuses by which a server REFUSES the request's content (llama-server answers 500 "input is too large", 400 and 413 for
#: a malformed or oversized body). A timeout, a transport error, 429/502/503/504 (busy, loading, proxy), a non-JSON answer and a
#: canary miss are not refusals of the content: they stay transient (Codex on #679).
_REFUSAL_STATUS = ("HTTP 400", "HTTP 413", "HTTP 422")


#: An opted-in diagnostic call that cannot fit in what is left of the tick is not started (its transport timeout would otherwise be
#: floored above the balance and it could finish after the cutoff): Codex round 6 on #679.
_MIN_CALL_S = providers.MIN_CUTOFF_CALL_S


def _refusers(exc: providers.EmbedUnavailable) -> set[str] | None:
    """The ids of the providers that ANSWERED with a refusal, or None when the evidence is not conclusive: a provider that was
    asked and failed any other way, or an eligible provider skipped for lack of budget (`not_tried`: its answer is unknown)."""
    if any(a.get("verdict") == "not_tried" for a in exc.attempts):
        return None
    failed = [a for a in exc.attempts if a.get("verdict") == "failed"]           # only providers that were asked and ERRORED vote
    if not failed or not all(_says_refused(a) for a in failed):
        return None
    return {str(a.get("id")) for a in failed}


def _says_refused(attempt: dict) -> bool:
    """One failed attempt is a refusal of the content: an HTTP 400/413/422, or an HTTP 500 whose body said the input was too
    large (providers.ProviderError.too_large). A bare 500 can be a server fault, so it does not count (nxxxxx on #679)."""
    reason = str(attempt.get("reason", ""))
    return reason in _REFUSAL_STATUS or (reason == "HTTP 500" and bool(attempt.get("too_large")))


def _cutoff(deadline: float | None) -> dict:
    """The tick's absolute deadline as the provider layer's `cutoff`: every attempt, the transport and the HTTP 500 body loop
    of an isolation call end by it (round 6, Codex on #679). No deadline: no cutoff."""
    return {} if deadline is None else {"cutoff": deadline}


def _healthy(space: spaces.Space, reference, deadline: float | None) -> str | None:
    """The id of the provider that admits a canary-only call right now, within what is left of the tick; None when none does
    or the call cannot fit (the actual remaining balance is the budget, with no floor)."""
    left = _left(deadline)
    if left < _MIN_CALL_S:
        return None
    try:
        got = providers.embed_in_space(space, [], reference, budget_s=left, **_cutoff(deadline))
    except providers.EmbedUnavailable:
        return None
    return str(got.provider_id)


def _isolate(space: spaces.Space, part: list[tuple[str, str]], reference, deadline: float | None,
             first: providers.EmbedUnavailable) -> dict:
    """A sub-batch was refused: tell an outage from one refused chunk. When a canary-only call is not admitted the embedder
    is down or has drifted, and `first` is raised unchanged (transient, as before). When it is admitted, the batch is split
    in halves until the chunk it refuses alone is found, which raises ChunkRefused when a provider ANSWERED that chunk with a
    refusal (_refusers) and that SAME provider then admits a canary-only call before the tick's deadline; the halves that
    pass are returned. An opted-in call that fails without conclusive refusal evidence (a timeout, a busy status, a budget
    skip) ends the search at once, with no further content calls this tick (transient: the next tick repeats it).
    The tick's deadline bounds the whole search (an unfinished search raises `first`, or _Deadline carrying the halves it
    had already embedded)."""
    if _healthy(space, reference, deadline) is None:
        raise first
    found: dict = {}

    def run(items: list[tuple[str, str]]) -> None:
        left = _left(deadline)
        if left < _MIN_CALL_S:
            raise first
        try:
            got = providers.embed_in_space(space, [p for p, _d in items], reference, budget_s=left, inspect_refusal=True,
                                           **_cutoff(deadline))
        except providers.EmbedUnavailable as exc:
            refusers = _refusers(exc)
            if refusers is None:
                raise first from None                  # transient or incomplete evidence: do not split, do not call again
            if len(items) > 1:
                mid = len(items) // 2
                run(items[:mid])
                run(items[mid:])
                return
            probe = _healthy(space, reference, deadline)
            if probe is None or probe not in refusers or _left(deadline) <= 0:
                raise first from None      # the refuser dropped out, another provider answered, or the canary returned after the cutoff
            raise ChunkRefused(f"the embedder refuses one chunk of {len(items[0][0])} characters "
                               f"({len(items[0][0].encode('utf-8'))} bytes) while it admits canaries: {_verdicts(exc)}") from None
        for (_p, d), vec in zip(items, got.vectors):
            found[d] = vec

    try:
        run(part)
    except providers.EmbedUnavailable as exc:
        if found:                                      # halves already admitted are progress, not lost: keep them
            raise _Deadline({d: spaces.encode(v) for d, v in found.items()}) from exc
        raise
    return found


def _known(cur, space: spaces.Space, digests: list[str]) -> set[str]:
    """Which of `digests` already have a vector in the space: one indexed lookup of exactly those digests."""
    if not digests:
        return set()
    cur.execute("SELECT text_sha256 FROM mesh_ctx_vectors WHERE space = %s AND text_sha256 = ANY(%s)",
                (space.name, digests))
    return {r["text_sha256"] for r in cur.fetchall()}


def _plan(space: spaces.Space, items: list[dict], gate: bool, known: set) -> tuple[list[Chunk], list[str], list]:
    chunks = turn_chunks(_gated(items, gate))
    prompted = [chunk_digest(space, c.text) for c in chunks]
    digests = [d for _p, d in prompted]
    prompt_of: dict[str, str] = {}
    for p, d in prompted:
        prompt_of.setdefault(d, p)
    return chunks, digests, [(p, d) for d, p in prompt_of.items() if d not in known]


# ------------------------------------------------------------------ the tick

#: space -> monotonic time the index first yielded to the mail in an unbroken run of yields.
_yield_since: dict[str, float] = {}
#: Ticks in a row that stopped on the deadline having indexed nothing AND kept no vector (pxx): the first
#: sub-batch alone does not fit the tick, so the walk cannot move. After DEADLINE_STUCK_TICKS the job fails loudly
#: instead of reporting rows 0 as ok. Ticks that keep vectors are progress and reset the count. The count lives in this
#: process only (like _yield_since): a restart starts it at zero, so a stuck walk fails again DEADLINE_STUCK_TICKS
#: ticks after a restart, not at once (pxx).
_deadline_stuck: dict[str, int] = {}
DEADLINE_STUCK_TICKS = 3
#: After this long of unbroken yielding the walk runs anyway, and the job reports an error so the starvation is seen
#: (pxx point 6). The mail job's own lease shows why it is overdue.
YIELD_MAX_S = 1800


#: The only step names a failed run can report. They are fixed words from this file, never data. The registry gives them
#: to the runner (Job.steps), which stores no other. Each is set (job_step.at) just BEFORE its step, so after a failure it
#: names the step that failed. The commits after the main read and the main write have names of their own; otherwise
#: they would be blamed on the last statement. "record_failure" and "replay" each cover their whole step, commits included.
STEPS = frozenset({
    "start", "read_begin", "settings", "orphan_sweep", "mail_check", "state", "gate_change", "rebuild_lexical",
    "select_manifests", "load_items", "known_vectors", "read_commit", "reference", "plan", "embed", "keep_vectors",
    "write_begin", "write_lock", "write_manifest", "write_state", "write_commit", "record_failure", "replay", "report",
})


def catch_up(conn, *, space: spaces.Space | None = None, max_manifests: int = MAX_MANIFESTS,
             embed_per_tick: int = EMBED_PER_TICK, deadline_s: float | None = 30.0) -> Report:
    """One bounded tick. Idempotent. `conn`: autocommit, no open transaction (rls.py).

    THE EMBED BOUND: the first manifest of a tick is embedded whole however many chunks it has (graphwalk's rule): a
    manifest larger than the bound would otherwise never be indexed. Every later manifest stops the tick when it would
    pass `embed_per_tick`. The deadline is checked before every embed call."""
    job_step.at("start")
    outage: str | None = None                                # the step that found no embed provider
    space = space or store.configured_space()
    gate = store.forbidden_rows_open()
    if not enabled():
        return Report(space.name, False, gate, 0, 0, 0, 0, 0, 0, 0, 0, "disabled", False)
    deadline = None if deadline_s is None else _now() + deadline_s
    overridden = False

    job_step.at("read_begin")
    with rls.projection_writer(conn):
        with conn.cursor(row_factory=dict_row) as cur:
            job_step.at("settings")
            ns = _check_config(cur)
            job_step.at("orphan_sweep")
            swept = _sweep_guarded(conn, cur, space, deadline)
            job_step.at("mail_check")
            if _mail_behind(cur):
                since = _yield_since.setdefault(space.name, time.monotonic())
                if time.monotonic() - since < YIELD_MAX_S:
                    report = Report(space.name, True, gate, 0, 0, 0, 0, 0, 0, 0, swept, "yield_to_mail", True)
                    job_step.at("read_commit")
                    return report
                overridden = True
            else:
                _yield_since.pop(space.name, None)
            job_step.at("state")
            state = _ensure_state(cur, space)
            if bool(state["gate_open"]) != gate:
                job_step.at("gate_change")
                # The embed_policy gate changed. OPENING it restarts the walk: manifests walked past while it was closed
                # were indexed with no text, and must be walked again (Codex on #390; a re-walk is idempotent, and
                # unchanged digests make no embed call). CLOSING it walks on; search refuses to serve while closed.
                # Either way the epoch moves (a reviewer on #386): a walker that started before the change cannot
                # commit after it, even where the reset puts the watermark back at that walker's own position.
                if gate:
                    # The lexical rows walked past while closed are missing too: the arm is partial until the
                    # re-walk gets back to where the walk had been (a reviewer on #390).
                    cur.execute("UPDATE ctx_index_state SET lexical_rewalk_until = GREATEST(watermark_seq, "
                                "lexical_rewalk_until), watermark_seq = NULL, stuck_seq = NULL, stuck_attempts = 0, "
                                "gate_open = TRUE, walk_epoch = walk_epoch + 1, updated_at = now() WHERE space = %s",
                                (space.name,))
                else:
                    cur.execute("UPDATE ctx_index_state SET gate_open = FALSE, walk_epoch = walk_epoch + 1, "
                                "updated_at = now() WHERE space = %s", (space.name,))
                state = _ensure_state(cur, space)
            if state["lexical_derivation"] != lexical.DERIVATION:
                job_step.at("rebuild_lexical")
                # The lexical rows were built before 048 or with another tokenizer (pxx point 1): drop the
                # space's rows of any other derivation and restart the walk, recording where it had reached so search
                # can say the lexical arm is partial until it gets there again.
                cur.execute("DELETE FROM mesh_ctx_lexical WHERE space = %s AND derivation <> %s",
                            (space.name, lexical.DERIVATION))
                cur.execute("UPDATE ctx_index_state SET lexical_rewalk_until = GREATEST(watermark_seq, "
                            "lexical_rewalk_until), watermark_seq = NULL, stuck_seq = NULL, stuck_attempts = 0, "
                            "lexical_derivation = %s, walk_epoch = walk_epoch + 1, updated_at = now() WHERE space = %s",
                            (lexical.DERIVATION, space.name))
                state = _ensure_state(cur, space)
            after = int(state["watermark_seq"] or 0)
            epoch = int(state["walk_epoch"])
            job_step.at("select_manifests")
            cur.execute(_SELECT_MANIFESTS, {"after": after, "ns": ns, "space": space.name, "limit": int(max_manifests)})
            manifests = cur.fetchall()
            plans = []
            job_step.at("load_items")
            for m in manifests:
                try:
                    coords, items = _load_items(cur, ns, m)
                    plans.append((m, coords, items, None))
                except Unreadable as exc:
                    plans.append((m, None, None, str(exc)))
            job_step.at("known_vectors")
            # Only the digests this tick will write, not every vector in the space (Codex on #386/#387/#389).
            wanted = sorted({chunk_digest(space, c.text)[1] for _m, _c, items, bad in plans if bad is None
                             for c in turn_chunks(_gated(items, gate))})
            known = _known(cur, space, wanted)
            job_step.at("read_commit")

    reference = None
    reference_attempts: list = []
    if any(p[3] is None for p in plans):
        job_step.at("reference")
        reference = _reference(conn, space, 20.0 if deadline is None else max(0.1, deadline - _now()),
                               reference_attempts)

    indexed = written = embedded = reused = dead = kept = 0
    embed_attempts: tuple = ()
    stopped: str | None = None
    position = after
    for m, coords, items, unreadable in plans:
        if unreadable is None:
            job_step.at("plan")
            chunks, digests, todo = _plan(space, items, gate, known)
            vectors: dict[str, bytes] = {}
            refused: str | None = None                           # a chunk the embedder refuses alone (ChunkRefused)
            if todo:
                if reference is None:
                    embed_attempts = tuple(reference_attempts)
                    outage = "reference"
                    stopped = "provider_unavailable"
                    break
                if indexed > 0 and embedded + len(todo) > embed_per_tick:
                    stopped = "embed_bound"
                    break
                job_step.at("embed")
                try:
                    vectors = _embed(space, todo, reference, deadline)
                except providers.EmbedUnavailable as unavailable:
                    embed_attempts = tuple(unavailable.attempts)
                    outage = "embed"
                    stopped = "provider_unavailable"
                    break
                except _Deadline as exc:
                    job_step.at("keep_vectors")
                    _keep_vectors(conn, space, exc.vectors, m["seq"])
                    kept += len(exc.vectors)
                    stopped = "deadline"
                    break
                except ChunkRefused as exc:
                    refused = str(exc)
            try:
                if refused is not None:
                    raise Unreadable(refused)                    # non-transient: counts, dead-letters, the walk moves on
                job_step.at("write_begin")
                with rls.projection_writer(conn):
                    with conn.cursor(row_factory=dict_row) as cur:
                        job_step.at("write_lock")
                        _space_lock(cur, space)
                        cur.execute("SELECT watermark_seq, walk_epoch FROM ctx_index_state WHERE space = %s "
                                    "FOR UPDATE", (space.name,))
                        st = cur.fetchone()
                        if int(st["watermark_seq"] or 0) != position or int(st["walk_epoch"]) != epoch:
                            raise ConcurrentWalk(f"space {space.name!r}: the ctx watermark moved during this tick")
                        job_step.at("write_manifest")
                        n, _removed = _write_manifest(cur, space, ns, m, coords, m["value"].get("project"), chunks,
                                                      digests, vectors)
                        job_step.at("write_state")
                        cur.execute("UPDATE ctx_index_state SET watermark_seq = %s, stuck_seq = NULL, "
                                    "stuck_attempts = 0, gate_open = %s, updated_at = now() WHERE space = %s",
                                    (m["seq"], gate, space.name))
                        job_step.at("write_commit")
            except VectorGone:
                stopped = "vector_swept"
                break
            except Unreadable as exc:
                unreadable = str(exc)
            else:
                position = m["seq"]
                known |= set(vectors)
                indexed += 1
                written += n
                embedded += len(vectors)
                reused += len(set(digests)) - len(vectors)
                continue
        job_step.at("record_failure")
        with rls.projection_writer(conn):
            with conn.cursor(row_factory=dict_row) as cur:
                position = _commit_failure(cur, space, m, position, unreadable, epoch)
        if position != m["seq"]:
            stopped = "unreadable_retry"
            break
        dead += 1

    replay_attempts: list = []
    job_step.at("replay")
    replayed, replay_stopped, replay_kept = _replay(conn, space, gate, deadline, epoch, replay_attempts)
    kept += replay_kept
    if stopped is None and replay_stopped is not None:
        # Only replay had work, and it stopped: say why, so a provider outage on a replay-only tick is an error
        # (run_catch_up_job) and a replay that cannot fit the tick feeds DEADLINE_STUCK_TICKS (pxx).
        stopped = replay_stopped
        if replay_stopped == "provider_unavailable":
            embed_attempts = tuple(replay_attempts)
            outage = "replay"
    job_step.at("report")
    report = Report(space.name, True, gate, len(manifests), indexed, written, embedded, reused, dead, replayed, swept,
                    stopped, len(manifests) >= max_manifests or stopped is not None, embed_attempts)
    if stopped == "deadline" and indexed == 0 and replayed == 0 and kept == 0:
        _deadline_stuck[space.name] = _deadline_stuck.get(space.name, 0) + 1
    else:
        _deadline_stuck.pop(space.name, None)
    if _deadline_stuck.get(space.name, 0) >= DEADLINE_STUCK_TICKS:
        raise CtxJobFailed(f"{space.name}: {_deadline_stuck[space.name]} ticks in a row hit the deadline before one "
                           f"sub-batch of {SUB_BATCH} chunks was embedded; the walk cannot move (seq after "
                           f"{position})")
    # From here on, a failure is about the outage. Each name is written out, so that no at() call is given a variable.
    if outage == "reference":
        job_step.at("reference")
    elif outage == "embed":
        job_step.at("embed")
    elif outage == "replay":
        job_step.at("replay")
    if overridden:
        raise CtxJobFailed(overdue_failure_message(report))
    return report


def _commit_failure(cur, space: spaces.Space, manifest: dict, position: int, reason: str, epoch: int) -> int:
    """A non-transient failure of the manifest after `position`. Returns the new position: its seq when this attempt
    dead-letters it (the dead-letter row and the watermark move in THIS transaction), else `position` unchanged."""
    cur.execute("SELECT watermark_seq, stuck_seq, stuck_attempts, walk_epoch FROM ctx_index_state WHERE space = %s "
                "FOR UPDATE", (space.name,))
    st = cur.fetchone()
    if int(st["watermark_seq"] or 0) != position or int(st["walk_epoch"]) != epoch:
        raise ConcurrentWalk(f"space {space.name!r}: the ctx watermark moved during this tick")
    attempts = (int(st["stuck_attempts"]) if st["stuck_seq"] == manifest["seq"] else 0) + 1
    if attempts >= MAX_ATTEMPTS:
        _dead_letter(cur, space, manifest, reason, attempts)
        cur.execute("UPDATE ctx_index_state SET watermark_seq = %s, stuck_seq = NULL, stuck_attempts = 0, "
                    "updated_at = now() WHERE space = %s", (manifest["seq"], space.name))
        return manifest["seq"]
    cur.execute("UPDATE ctx_index_state SET stuck_seq = %s, stuck_attempts = %s, updated_at = now() WHERE space = %s",
                (manifest["seq"], attempts, space.name))
    return position


def _epoch_fence(cur, space: spaces.Space, epoch: int) -> None:
    """Under the state row's lock: refuse a durable write planned under another walk epoch (pxx)."""
    cur.execute("SELECT walk_epoch FROM ctx_index_state WHERE space = %s FOR UPDATE", (space.name,))
    st = cur.fetchone()
    if st is None or int(st["walk_epoch"]) != epoch:
        raise ConcurrentWalk(f"space {space.name!r}: the walk was reset while a replay was planned")


def _replay(conn, space: spaces.Space, gate: bool, deadline: float | None, epoch: int,
            attempts_out: list | None = None) -> tuple[int, str | None, int]:
    """Walk dead-letter rows marked 'replay' outside the watermark. Returns (rows set 'done', why it stopped early or
    None, vectors kept by a deadline). The reasons are the main walk's: provider_unavailable, deadline, vector_swept.

    Each row is CLAIMED in its write transaction (FOR UPDATE, still 'replay'): a second walker that planned the same
    row finds it 'done' and writes nothing (pxx point 3). The reference comes from `_reference`, so replay runs
    when there is no main work (point 4); embedding is sub-batched under the tick's deadline (point 5). When a provider
    is unavailable, `attempts_out` (if given) receives what each provider did, for the job's failure line."""
    with rls.projection_writer(conn):
        with conn.cursor(row_factory=dict_row) as cur:
            ns = ctx_validation.namespace()
            cur.execute("SELECT d.seq, sm.id, sm.value FROM ctx_dead_letter d JOIN shared_memory sm "
                        "ON sm.id = d.memory_id WHERE d.space = %s AND d.state = 'replay' AND sm.namespace = %s "
                        "ORDER BY d.seq LIMIT 8", (space.name, ns))
            rows = cur.fetchall()
    if not rows:
        return 0, None, 0
    reference = None
    done = kept = 0
    stopped: str | None = None
    for r in rows:
        m = {"seq": r["seq"], "id": r["id"], "value": r["value"]}
        try:
            with rls.projection_writer(conn):
                with conn.cursor(row_factory=dict_row) as cur:
                    coords, items = _load_items(cur, ns, m)
                    known = _known(cur, space, sorted({chunk_digest(space, c.text)[1]
                                                       for c in turn_chunks(_gated(items, gate))}))
            chunks, digests, todo = _plan(space, items, gate, known)
            vectors: dict[str, bytes] = {}
            if todo:
                if reference is None:
                    reference = _reference(conn, space, 20.0 if deadline is None
                                           else max(0.1, deadline - _now()), attempts_out)
                    if reference is None:
                        stopped = "provider_unavailable"
                        break
                vectors = _embed(space, todo, reference, deadline)
            with rls.projection_writer(conn):
                with conn.cursor(row_factory=dict_row) as cur:
                    _space_lock(cur, space)
                    _epoch_fence(cur, space, epoch)               # planned under the tick's gate and epoch
                    cur.execute("SELECT state FROM ctx_dead_letter WHERE space = %s AND seq = %s FOR UPDATE",
                                (space.name, r["seq"]))
                    claimed = cur.fetchone()
                    if claimed is None or claimed["state"] != "replay":
                        continue                                  # another walker replayed it first
                    _write_manifest(cur, space, ns, m, coords, r["value"].get("project"), chunks, digests, vectors)
                    cur.execute("UPDATE ctx_dead_letter SET state = 'done', at = now() WHERE space = %s AND seq = %s",
                                (space.name, r["seq"]))
            done += 1
        except _Deadline as exc:
            _keep_vectors(conn, space, exc.vectors, r["seq"])
            kept += len(exc.vectors)
            stopped = "deadline"
            break
        except providers.EmbedUnavailable as unavailable:
            if attempts_out is not None:
                attempts_out.extend(unavailable.attempts)
            stopped = "provider_unavailable"
            break
        except VectorGone:
            stopped = "vector_swept"
            break
        except Unreadable as exc:
            with rls.projection_writer(conn):
                with conn.cursor(row_factory=dict_row) as cur:
                    _epoch_fence(cur, space, epoch)
                    cur.execute("UPDATE ctx_dead_letter SET state = 'dead', attempts = attempts + 1, reason = %s, "
                                "at = now() WHERE space = %s AND seq = %s AND state = 'replay'",
                                (str(exc)[:500], space.name, r["seq"]))
    return done, stopped, kept


class CtxJobFailed(RuntimeError):
    """Raised AFTER the tick's progress is committed, so the runner records an error rather than a starved walk as ok."""


#: The most characters of a failure line. The runner stores "CtxJobFailed: <line>" cut at LAST_ERROR_MAX (2,000), so a longer
#: line would lose its end, which is where the last providers are. tests/test_ctx_index_job.py checks that the two fit.
FAILURE_LINE_MAX = 1900
#: How much of each reason is shown, tried in this order. After the last one, reasons are left out.
_REASON_CUTS = (200, 100, 50, 20)
#: A longer provider id may be shortened to at most this many characters, then "{#", a hash of the WHOLE id and "}": only
#: when full ids don't fit, and only if that makes it shorter.
_SHORT_ID = 60
_HASH_LENGTHS = (8, 16, 64)


def _pieces(value) -> list[str]:
    """What _shown shows, one piece for each character of the value."""
    return ["{{" if ch == "{" else ch if ch.isprintable() else f"{{u+{ord(ch):x}}}" for ch in str(value)]


def _shown(value) -> str:
    """Text that any log and a PostgreSQL text column can hold. Anything unprintable (a NUL, a line break, an unpaired
    surrogate) becomes its code point in braces, such as {u+0}. A "{" already in the text is doubled, so two different
    values never look the same. The registry doesn't check a provider's id for these, and one must never replace the
    failure line with an encoding error (Codex on #673). So a single "{" always starts "{u+": see _short_ids."""
    return "".join(_pieces(value))


def _short_ids(ids: list[str]) -> dict[str, str]:
    """The label to show for each full id. No two ids get the same label, and an id is shortened only if its label is shorter.

    A short label is WHOLE pieces of what _shown would show, then "{#" and a hash. _shown never writes a single "{"
    before "#", so no real id can look like a short label, whatever its text. (If a doubled "{{" could be cut in half, the
    "{" left over and the "{#" after it would read as a real "{" and "#".) So only two SHORT labels can be the same, and
    only with the same start and the same hash digits. Then every hash gets longer. If two are still the same at the full
    hash, the later ids are shown whole (Codex on #673)."""
    labels: dict[str, str] = {}
    for length in _HASH_LENGTHS:
        for full in ids:
            start = ""
            pieces = _pieces(full)
            for piece in pieces:
                if len(start) + len(piece) > _SHORT_ID:
                    break
                start += piece
            whole = "".join(pieces)
            short = f"{start}{{#{hashlib.sha256(full.encode('utf-8', 'surrogatepass')).hexdigest()[:length]}}}"
            labels[full] = short if len(short) < len(whole) else whole
        if len(set(labels.values())) == len(labels):
            return labels
    used: set[str] = set()
    for full in labels:
        if labels[full] in used:
            labels[full] = _shown(full)                 # different for every id, and never the same as a short label
        used.add(labels[full])
    return labels


def provider_failure_message(report: Report, limit: int = FAILURE_LINE_MAX) -> str:
    """The job's failure line when no provider was admitted: it NAMES what each provider did (its id, the verdict and
    the reason, e.g. 'not_admitted (a canary is at cosine 0.998 to the reference ...)'), as embedjob and graphwalk do,
    so background_job_leases.last_error says why, not only that.

    The line is at most `limit` characters. Entries are compared by their FULL id and verdict, never by what is shown, so
    two providers can't become one. To make the line fit, it gives up, in this order: part of each reason (at most 200
    characters each), all reasons, the note that says they were left out, and full ids (_short_ids). Only then does it
    leave out entries, and it says how many. Everything shown is safe to store (_shown)."""
    head = f"{_shown(report.space)[:80]}: {report.manifests_indexed} manifest(s) indexed, then no admitted embed provider. "
    seen = list(dict.fromkeys((str(a.get("id")), str(a.get("verdict")), _shown(a.get("reason", ""))[:_REASON_CUTS[0]])
                              for a in report.attempts))
    if not seen:
        return (head + "no attempt was recorded (no embed provider declared, or it was not asked)")[:limit]
    for cut in _REASON_CUTS:
        note = "" if cut == _REASON_CUTS[0] else f" [reasons cut at {cut} characters]"
        line = head + "; ".join(f"{_shown(i)}: {_shown(v)} ({r[:cut]})" for i, v, r in seen) + note
        if len(line) <= limit:
            return line
    names = list(dict.fromkeys((i, v) for i, v, _reason in seen))        # full ids: one entry for each (id, verdict)
    line = head + "; ".join(f"{_shown(i)}: {_shown(v)}" for i, v in names)
    for candidate in (line + " [reasons left out]", line):
        if len(candidate) <= limit:
            return candidate
    short = _short_ids(list(dict.fromkeys(i for i, _v in names)))
    labels = [f"{short[i]}: {_shown(v)}" for i, v in names]
    line = head + "; ".join(labels)
    if len(line) <= limit:
        return line

    def tail(shown: int) -> str:
        more = len(labels) - shown
        return f"{'; ' if shown else ''}and {more} more not shown" if more else ""

    out, shown = head, 0
    for label in labels:                            # one pass: each label is added only if it AND the count after it fit
        part = f"{'; ' if shown else ''}{label}"
        if len(out) + len(part) + len(tail(shown + 1)) > limit:
            break
        out, shown = out + part, shown + 1
    return (out + tail(shown))[:limit]


def overdue_failure_message(report: Report) -> str:
    """The failure line of a tick that walked although the mail job was overdue (YIELD_MAX_S). When that tick also found
    no admitted provider, it adds what each provider did: otherwise the overdue line would hide the outage."""
    line = (f"{_shown(report.space)[:80]}: mesh_embed_catch_up has been overdue for over {YIELD_MAX_S} s, so the index "
            f"walked anyway ({report.manifests_indexed} manifest(s)); its progress is committed")
    if report.stopped == "provider_unavailable":
        line += ". Then " + provider_failure_message(report, FAILURE_LINE_MAX - len(line) - len(". Then "))
    return line


def run_catch_up_job(conn, job) -> TickResult:
    report = catch_up(conn, max_manifests=job.max_batch, deadline_s=job.timeout_secs)
    if report.stopped == "provider_unavailable":
        raise CtxJobFailed(provider_failure_message(report))
    return TickResult(rows=report.manifests_indexed, more_work_pending=report.more)


__all__ = ["CHUNK_CHARS", "CHUNK_OVERLAP", "Chunk", "ChunkRefused", "ConcurrentWalk", "EMBED_MAX_BYTES", "ConfigMismatch", "CtxJobFailed", "MAX_ATTEMPTS",
           "MAX_MANIFESTS", "Report", "STEPS", "Unreadable", "VectorGone", "YIELD_MAX_S", "catch_up", "chunk_digest", "enabled",
           "manifest_coordinates", "overdue_failure_message", "provider_failure_message", "run_catch_up_job", "turn_chunks"]
