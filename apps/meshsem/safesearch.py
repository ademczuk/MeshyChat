"""Safe search: a POINTER-ONLY search over the asker's OWN mail, or over the asker's OWN transcript entries.

    POST /v1/mesh/safe-search   {"q": "...", "scope": "mail" | "transcript", "k": 1..10}

THE DESIGN is uxxx's SAFE-SEARCH-DESIGN-r1 (29 Nov 2026), with the scope Bxxxxx set the same day (relayed by
oxxxxxx, msg e5b087): any Claude seat that holds an allow entry, never a Codex seat; transcript search only over the
asker's own entries; no change to ordinary reads. docs/DIVERGENCES.md 114 is the record.

WHAT IT RETURNS: pointers, never text. A mail hit is {key, thread_id, sender, date, rank}; a transcript hit is
{key, src, gen, batch, first_ord, last_ord, date, rank}. No body, snippet, title, score or highlighted term, and the
query is never echoed. A pointer is opened with the ordinary read (memory.read, transcript-read), whose gates are
unchanged: this route adds no reading power.

WHOSE ROWS:
- mail: head rows of shared/mesh-chat that the asker WROTE (shared_memory.created_by_peer_id, the signed authorship
  ledger) or that were addressed or copied to the asker's ROSTER label or to a broadcast label (mesh_edges
  addressed_to / copied_to). Only the roster label counts: peers.name is free text and could spell another seat's
  label. A row the edge projection has not reached yet has no edges and is not returned (fail closed).
- transcript: chunks whose seat is the asker's roster label AND whose manifest row was written by the asker's own
  peer (created_by_peer_id). memory.write already refuses a context row whose seat is not the writer's label
  (apps/context/validation.enforce_context); the second check proves each chunk again at read time, from the ledger,
  so a seat label alone (or a request parameter) is never the proof.

LOAD (HQD runs the mesh on little memory):
- one safe search at a time in this process: a second one is refused at once (503 E_SAFE_SEARCH_BUSY), never queued;
- the lexical arm only: no embedder and no reranker call;
- mail never touches the in-process lexical index (no load, no refresh: apps/meshsem/fullload.py is never reached):
  it reads the asker's eligible rows WITH their stored lexical terms (mesh_lexical) and scores the newest of them (the
  caps below give the numbers) in process, with statistics from those rows only;
- free physical memory is read before each search, refused under MESHY_SAFE_SEARCH_MIN_FREE_MB (default 1024 MiB),
  and refused when it cannot be read;
- caps: k up to 10, the query up to 200 characters; mail fetches up to OWN_MAX + 1 (5,001) eligible rows and scores
  up to 5,000 (the extra row only tells that there were more); transcript search ranks up to EXAMINE + 1 (401) matching
  candidate chunks and says truncated past 400; a 5 s statement timeout, and 20 answered searches per asker in any 24
  hours, on top of the peer's ordinary rate bucket.

AUDIT: one row per request that got past authentication and the peer's rate bucket (safe_search_audit, sql_meshychat/064): the asker, the scope,
an HMAC-SHA256 of the query under MESHY_SAFE_SEARCH_AUDIT_KEY (the query itself is never stored or logged), the result
keys, the outcome, the duration and the free memory read. Rows older than 30 days are deleted on each write. An
answer is returned only after its own row is written (inside the lock, so the daily cap counts it); a failed write is a
503 with no hits. A refusal's row is best effort.

SWITCHES, all default OFF and fail closed: MESHY_SAFE_SEARCH (on/off), MESHY_SAFE_SEARCH_ALLOW (the allow entries),
MESHY_SAFE_SEARCH_AUDIT_KEY (hex, at least 32 bytes) and MESHY_SAFE_SEARCH_EXCLUDE_FILE (a JSON file of excluded
message keys and thread ids, kept by oxxxxxx; the asker never sees it). With the switch on, a missing or unreadable
key or exclusion file refuses every request (503 E_SAFE_SEARCH_MISCONFIGURED).
"""
from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sys
import threading
import time

from psycopg.rows import dict_row

from apps.core import dbconn, env
from apps.memoryskills import handlers as memory_handlers
from apps.memoryskills.errors import HandlerError
from apps.memoryskills.permissions import NAMESPACE_WIDE, check_permission
from apps.memoryskills.validation import MESH_CHAT_NAMESPACE, MESH_THREAD_RE
from apps.peers import errors
from apps.wsgw.mesh_notify import BROADCAST_LABELS

from . import ctxindex, lexical, store

log = logging.getLogger("meshychat.meshsem.safesearch")

MAX_K = 10
DEFAULT_K = 10
MAX_QUERY_CHARS = 200
#: Candidates looked at before the own-rows filter (search.py's EXAMINE_FIRST).
EXAMINE = 400
STATEMENT_TIMEOUT_MS = 5000
#: Answered (outcome ok) searches per asker in any 24 hours.
DAILY_LIMIT = 20
DEFAULT_MIN_FREE_MB = 1024
RETENTION_DAYS = 30
MAX_BODY_BYTES = 4096
BUSY_RETRY_AFTER_S = 5
SCOPES = ("mail", "transcript")
RUNTIME_CLAUDE = "claude"
#: Every outcome this code writes. sql_meshychat/064's CHECK (frozen) also still allows 'not_warmed', which nothing emits
#: since the route stopped using the in-process index.
OUTCOMES = ("ok", "off", "denied", "codex", "busy", "low_memory", "memory_unknown", "capped", "invalid",
            "misconfigured", "error", "changed")

#: The fields a hit may carry, per scope. tests/test_safe_search.py holds every response to these sets.
MAIL_HIT_FIELDS = ("key", "thread_id", "sender", "date", "rank")
TRANSCRIPT_HIT_FIELDS = ("key", "src", "gen", "batch", "first_ord", "last_ord", "date", "rank")

_lock = threading.Lock()
#: The server-wide single flight (Codex review of 3480db3f, P3-2): a session advisory lock on the serving connection,
#: so two serving processes never run a safe search at once, and the daily-cap count and its audit insert are
#: serialised across processes too. The in-process lock stays, so threads of one process never share the connection's
#: lock.
ADVISORY_KEY = 0x5AFE5EA2C4


def _advisory(conn, take: bool) -> bool:
    with conn.transaction():
        row = conn.execute("SELECT pg_try_advisory_lock(%s)" if take else "SELECT pg_advisory_unlock(%s)",
                           (ADVISORY_KEY,)).fetchone()
    return bool(row[0])


class Refused(Exception):
    """A refusal with its HTTP status, error code, audit outcome and an optional Retry-After."""

    def __init__(self, status: int, code: str, message: str, outcome: str, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.outcome, self.retry_after = (status, code, message, outcome,
                                                                               retry_after)

    def body(self) -> dict:
        return {"error": self.code, "message": self.message}


# ------------------------------------------------------------------ configuration

def _setting(name: str):
    return env.setting(name, name, default=None)


def enabled() -> bool:
    raw = _setting("MESHY_SAFE_SEARCH")
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def min_free_bytes() -> int:
    raw = _setting("MESHY_SAFE_SEARCH_MIN_FREE_MB")
    try:
        mb = int(raw) if raw is not None and str(raw).strip() else DEFAULT_MIN_FREE_MB
    except (TypeError, ValueError):
        mb = DEFAULT_MIN_FREE_MB
    return max(1, mb) * 1024 * 1024


def allow_entries() -> dict[str, dict]:
    """peer id -> entry. Each entry: {peer_id, label, runtime, scopes}. Malformed entries are dropped, never widened."""
    raw = _setting("MESHY_SAFE_SEARCH_ALLOW")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except ValueError:
            log.warning("safesearch: MESHY_SAFE_SEARCH_ALLOW is not JSON; no seat is allowed")
            return {}
    if not isinstance(raw, list):
        return {}
    out: dict[str, dict] = {}
    for e in raw:
        if not isinstance(e, dict) or not isinstance(e.get("peer_id"), str) or not isinstance(e.get("label"), str):
            continue
        scopes = e.get("scopes", [])
        scopes = [s for s in scopes if s in SCOPES] if isinstance(scopes, list) else []
        out[e["peer_id"].strip().lower()] = {"peer_id": e["peer_id"].strip().lower(), "label": e["label"].strip(),
                                             "runtime": str(e.get("runtime", "")).strip().lower(),
                                             "scopes": scopes}
    return out


def audit_key() -> bytes | None:
    raw = _setting("MESHY_SAFE_SEARCH_AUDIT_KEY")
    try:
        key = bytes.fromhex(str(raw or "").strip())
    except ValueError:
        return None
    return key if len(key) >= 32 else None


#: Kept for tests that reset it; the list is no longer cached (Codex review of 3480db3f, P2-7).
_exclusions_cache: dict = {"entry": None}


def exclusions() -> tuple[frozenset, frozenset] | None:
    """(excluded message keys, excluded thread ids) from MESHY_SAFE_SEARCH_EXCLUDE_FILE, or None when it is not set,
    unreadable or not the expected shape. Read and validated on EVERY request: a cache keyed on mtime and size could
    keep serving a list whose content or permissions changed (Codex review of 3480db3f, P2-7). The file is small."""
    path = str(_setting("MESHY_SAFE_SEARCH_EXCLUDE_FILE") or "").strip()
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    keys, threads = doc.get("keys"), doc.get("threads")
    if not isinstance(keys, list) or not isinstance(threads, list) or not all(isinstance(x, str) for x in keys + threads):
        return None
    return (frozenset(k.strip() for k in keys), frozenset(t.strip() for t in threads))


def query_digest(key: bytes, q: str) -> str:
    return hmac.new(key, q.encode("utf-8"), hashlib.sha256).hexdigest()


# ------------------------------------------------------------------ free memory

class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def free_memory_bytes() -> int | None:
    """Available physical memory in bytes, or None when this platform's figure cannot be read (then every search is
    refused). Windows (HQD): GlobalMemoryStatusEx's ullAvailPhys. Linux: /proc/meminfo MemAvailable."""
    try:
        if sys.platform == "win32":
            st = _MemoryStatusEx()
            st.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):  # type: ignore[attr-defined]
                return None
            return int(st.ullAvailPhys)
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo", encoding="ascii") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) * 1024
    except (OSError, ValueError, AttributeError):
        return None
    return None


#: The reader every request asks. A test replaces it.
read_free_memory = free_memory_bytes


# ------------------------------------------------------------------ the request

def _parse(raw: bytes) -> tuple[str, str, int]:
    if len(raw) > MAX_BODY_BYTES:
        raise Refused(413, "E_SAFE_SEARCH_BODY", f"the request body is over {MAX_BODY_BYTES} bytes", "invalid")
    try:
        doc = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError):
        doc = None
    if not isinstance(doc, dict):
        raise Refused(422, errors.E_VALIDATION, "the body must be a JSON object with q", "invalid")
    q = doc.get("q")
    if not isinstance(q, str) or not q.strip():
        raise Refused(422, errors.E_VALIDATION, "q must be a non-empty string", "invalid")
    scope = doc.get("scope", "mail")
    if scope not in SCOPES:
        raise Refused(422, errors.E_VALIDATION, "scope must be mail or transcript", "invalid")
    k = doc.get("k", DEFAULT_K)
    if not isinstance(k, int) or isinstance(k, bool) or k < 1:
        raise Refused(422, errors.E_VALIDATION, "k must be a whole number of at least 1", "invalid")
    return q, scope, k


def _caps(q: str, k: int) -> None:
    if len(q) > MAX_QUERY_CHARS:
        raise Refused(422, "E_SAFE_SEARCH_CAP", f"the query is over {MAX_QUERY_CHARS} characters", "capped")
    if k > MAX_K:
        raise Refused(422, "E_SAFE_SEARCH_CAP", f"k is over {MAX_K}", "capped")


def _who(peer_id) -> tuple[dict, str]:
    """(allow entry, roster label) or Refused. Order: on the roster and listed, then not a Codex seat, then the
    listed label is the roster's."""
    label = memory_handlers.roster_label_of(peer_id)
    entry = allow_entries().get(str(peer_id).lower())
    if entry is None or not label:
        raise Refused(403, "E_SAFE_SEARCH_NOT_ALLOWED", "this seat has no safe-search allow entry", "denied")
    if (entry["runtime"] != RUNTIME_CLAUDE or entry["label"].lower().startswith("codex")
            or label.lower().startswith("codex")):
        raise Refused(403, "E_SAFE_SEARCH_CODEX_REFUSED", "safe search is for Claude seats only", "codex")
    if entry["label"] != label:
        raise Refused(403, "E_SAFE_SEARCH_NOT_ALLOWED", "the allow entry names another label", "denied")
    twins = [p for p, lb in memory_handlers.roster_labels().items()
             if lb.lower() == label.lower() and p.lower() != str(peer_id).lower()]
    if twins:
        # Mail is matched to labels case-insensitively, so two roster labels that differ only by case would share
        # each other's mail. Refused until the roster is fixed.
        raise Refused(403, "E_SAFE_SEARCH_NOT_ALLOWED", "another roster label differs from this one only by case",
                      "denied")
    return entry, label


def _timeout(cur) -> None:
    cur.execute("SELECT set_config('statement_timeout', %s, true)", (f"{STATEMENT_TIMEOUT_MS}ms",))


def _answered_today(conn, peer_id) -> int:
    with dbconn.request_server_internal(conn) as c:
        with c.cursor() as cur:
            _timeout(cur)
            cur.execute("SELECT count(*) FROM safe_search_audit WHERE peer_id = %s AND outcome = 'ok' "
                        "AND at > now() - interval '24 hours'", (str(peer_id),))
            return int(cur.fetchone()[0])


#: Bounded (review N-P3-1): at most OWN_MAX + 1 ELIGIBLE rows, newest first; past it the answer says truncated.
#: 5,000 since the switch-on prep (uxxx's S1 measurement, 29 Nov: 20,000 rows of 96 terms cost about 3 s and 140 MB of
#: Python allocations per search on a Mac; oxxxxxx moved the cut into the switch-on change).
OWN_MAX = 5_000

#: The projector's own thread normalisation, in SQL, applied BEFORE the cap (Codex R2 P2-3, P2-5): a string field only,
#: trimmed of whitespace at both ends, the canonical thread_id first and the legacy thread only when it is blank.
#: Exactly Python's str.isspace() set below U+10000 (the projector trims with str.strip; Codex R3 P2-3), as one
#: explicit bracket so neither the database's collation nor its [[:space:]] class decides. tests/test_safe_search.py
#: holds this list to Python's.
WHITESPACE_CODEPOINTS = (0x9, 0xA, 0xB, 0xC, 0xD, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0, 0x1680, 0x2000, 0x2001,
                         0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A, 0x2028, 0x2029,
                         0x202F, 0x205F, 0x3000)
_WS = "[" + "".join("\\u%04x" % c for c in WHITESPACE_CODEPOINTS) + "]"
_TRIM = "regexp_replace(%s, '^" + _WS + "+|" + _WS + "+$', '', 'g')"
_OWN_THREAD = ("COALESCE(NULLIF(" + (_TRIM % "CASE WHEN jsonb_typeof(sm.value->'thread_id') = 'string' "
                                               "THEN sm.value->>'thread_id' END") + ", ''), "
               "NULLIF(" + (_TRIM % "CASE WHEN jsonb_typeof(sm.value->'thread') = 'string' "
                                   "THEN sm.value->>'thread' END") + ", ''))")
#: A reply by its own value (normalize.reply_to_of: a msg/ key in in_reply_to or reply_to): its thread may be inherited.
_IS_REPLY = ("COALESCE(((jsonb_typeof(sm.value->'in_reply_to') = 'string' AND " + (_TRIM % "sm.value->>'in_reply_to'") +
             " LIKE 'msg/%%') OR (jsonb_typeof(sm.value->'reply_to') = 'string' AND " +
             (_TRIM % "sm.value->>'reply_to'") + " LIKE 'msg/%%')), false)")

#: The asker's ELIGIBLE mail with its lexical row, every rule applied BEFORE the limit (Codex reviews of 3480db3f and
#: 43bd3662): own (written by the asker's peer, or addressed / copied to one of its label spellings or a broadcast
#: label); the head; a msg/ key; past the embed_policy gate; never redacted; with a lexical row of this space and
#: derivation; not an excluded key; not in an excluded thread by its own (normalised) field or its in_thread edge; and,
#: while any thread is excluded, not a reply whose thread is still unknown (no field of its own, no edge yet).
_ELIGIBLE_SQL = (
    "WITH own AS ("
    "  SELECT sm.id FROM shared_memory sm "
    "  WHERE sm.created_by_peer_id = %(peer)s::uuid AND sm.namespace = %(ns)s AND sm.is_head "
    "  UNION "
    "  SELECT e.src_id FROM mesh_edges e "
    "  WHERE e.edge_type IN ('addressed_to', 'copied_to') AND e.dst = ANY(%(labels)s::text[])), "
    "cand AS ("
    "  SELECT sm.id, sm.key, sm.author_label, sm.created_at, l.text_sha256, l.lexemes, l.tfs, "
    "    " + _OWN_THREAD + " AS own_thread, " + _IS_REPLY + " AS is_reply, "
    "    EXISTS (SELECT 1 FROM mesh_edges t WHERE t.src_id = sm.id AND t.edge_type = 'in_thread') AS has_edge, "
    "    EXISTS (SELECT 1 FROM mesh_edges x WHERE x.src_id = sm.id AND x.edge_type = 'in_thread' "
    "            AND x.dst = ANY(%(xthreads)s::text[])) AS edge_excluded "
    "  FROM own JOIN shared_memory sm ON sm.id = own.id "
    "  JOIN mesh_lexical l ON l.src_id = sm.id AND l.space = %(space)s AND l.derivation = %(deriv)s "
    "  WHERE sm.is_head AND sm.namespace = %(ns)s AND sm.key LIKE 'msg/%%' "
    "    AND (%(open)s OR sm.embed_policy = 'allowed') "
    "    AND NOT ('redacted' = ANY(sm.tags)) "
    "    AND NOT EXISTS (SELECT 1 FROM shared_memory_redaction r WHERE r.memory_id = sm.id) "
    "    AND NOT (sm.key = ANY(%(xkeys)s::text[]))) "
    "SELECT id::text AS id, key, author_label, created_at, text_sha256, lexemes, tfs, own_thread FROM cand "
    "WHERE NOT edge_excluded "
    "  AND NOT (own_thread IS NOT NULL AND own_thread = ANY(%(xthreads)s::text[])) "
    "  AND NOT (cardinality(%(xthreads)s::text[]) > 0 AND own_thread IS NULL AND is_reply AND NOT has_edge) "
    "ORDER BY created_at DESC, id DESC LIMIT %(own_max)s"
)

#: The selected heads again, inside the ok-audit transaction (Codex R2 P2-2, R3): still the head, not redacted, the
#: same lexical digest, with the message row locked FOR SHARE until the audit commits: a redaction or an edit rewrites
#: that row, so it waits for this transaction. The lexical row is checked, not locked: locking it would pass its
#: row-security UPDATE policy, which only the jobs' projection_writer context may satisfy (apps/core/rls.py), and a
#: job deleting a derivative alone (a gate purge, a re-walk) withdraws no message. If any hit changed, the whole result
#: is discarded (a uniform retry answer), never trimmed: a trimmed answer would still describe the original match.
_RECHECK_SQL = (
    "SELECT sm.id::text FROM unnest(%(ids)s::uuid[], %(shas)s::text[]) AS w(id, sha) "
    "JOIN shared_memory sm ON sm.id = w.id "
    "JOIN mesh_lexical l ON l.src_id = sm.id AND l.space = %(space)s AND l.derivation = %(deriv)s "
    "  AND l.text_sha256 = w.sha "
    "WHERE sm.is_head AND NOT ('redacted' = ANY(sm.tags)) "
    "  AND NOT EXISTS (SELECT 1 FROM shared_memory_redaction r WHERE r.memory_id = sm.id) "
    "FOR SHARE OF sm"
)


class ResultChanged(Exception):
    """A chosen hit changed between the selection and the audit: the answer is discarded."""


def _score(rows: list[dict], lexemes, tfs) -> list[tuple[float, int]]:
    """(score, row index), best first, for the rows sharing a term with the query. TF-IDF cosine as the lexical arm's,
    computed from the DATABASE's lexical rows of the eligible set only (Codex R2 P2-1, P2-4): no statistic, no
    residency and no ordering depends on anything outside the asker's eligible rows. Ties: newest first."""
    N = len(rows)
    if not N or not lexemes:
        return []
    df: dict[str, int] = {}
    for r in rows:
        for t in r["lexemes"]:
            df[t] = df.get(t, 0) + 1

    def idf(t: str) -> float:
        return math.log((1.0 + N) / (1.0 + df.get(t, 0))) + 1.0

    wq = {t: float(tf) * idf(t) for t, tf in zip(lexemes, tfs)}
    qnorm = math.sqrt(sum(w * w for w in wq.values())) or 1.0
    out = []
    for n, r in enumerate(rows):
        hit = [t for t in r["lexemes"] if t in wq]
        if not hit:
            continue
        w = {t: float(f) * idf(t) for t, f in zip(r["lexemes"], r["tfs"])}
        dnorm = math.sqrt(sum(v * v for v in w.values())) or 1.0
        out.append((sum(wq[t] * w[t] for t in hit) / (dnorm * qnorm), n))
    out.sort(key=lambda x: (-x[0], x[1]))
    return out


def _pointer_thread(value) -> str | None:
    """The thread a hit may show: the canonical thread-id shape (memoryskills.validation.MESH_THREAD_RE), whole."""
    return value if isinstance(value, str) and MESH_THREAD_RE.fullmatch(value) else None


def _mail(conn, peer_id, label: str, q: str, k: int, excluded) -> tuple[dict, list]:
    """(body, the (id, digest) of each hit for the recheck). The in-process index is never touched: no load, no refresh."""
    space = store.configured_space()
    lexemes, tfs = lexical.terms(q)
    if not lexemes:
        # Nothing can match: no read at all (Codex R3 P3-1).
        return {"scope": "mail", "k": k, "hits": [], "truncated": False}, []
    xkeys, xthreads = excluded
    labels = sorted({label, label.lower(), label.upper(), *BROADCAST_LABELS, *(b.upper() for b in BROADCAST_LABELS)})
    with dbconn.request_server_internal(conn) as c:
        with c.cursor(row_factory=dict_row) as cur:
            _timeout(cur)
            cur.execute(_ELIGIBLE_SQL, {"ns": MESH_CHAT_NAMESPACE, "open": store.forbidden_rows_open(),
                                        "xkeys": sorted(xkeys), "xthreads": sorted(xthreads), "peer": str(peer_id),
                                        "labels": labels, "space": space.name, "deriv": lexical.DERIVATION,
                                        "own_max": OWN_MAX + 1})
            rows = cur.fetchall()
    capped = len(rows) > OWN_MAX
    rows = rows[:OWN_MAX]
    scored = _score(rows, lexemes, tfs)
    # The top k + 1: k answered, and one more, so that "truncated" for MORE MATCHES is a fact the recheck covers (Codex
    # R4 P2-2). "truncated" is also true when the asker's eligible mail exceeded OWN_MAX at selection: that one is a
    # snapshot fact about the size of the asker's OWN eligible mail, not about any message, and is not rechecked (R5).
    verified = [rows[n] for _s, n in scored[:k + 1]]
    hits = [{"key": r["key"], "thread_id": _pointer_thread(r["own_thread"]), "sender": r["author_label"],
             "date": r["created_at"].isoformat(), "rank": n} for n, r in enumerate(verified[:k], start=1)]
    body = {"scope": "mail", "k": k, "hits": hits, "truncated": len(verified) > k or capped}
    return body, [(r["id"], r["text_sha256"]) for r in verified]


def statement_logging_off(cur) -> bool:
    """Whether this session's database logs no successful statement with its bind values (Codex R2 P2-8): the transcript
    read carries the query's terms as bind values, so it runs only when log_statement is none, both duration logs are
    off, transaction sampling (log_transaction_sample_rate) is 0, and auto_explain is not loaded in this session (its settings exist only once the module is loaded, however it was
    loaded; the preload lists themselves need a privileged role to read). Error logging is handled by the SET LOCAL
    beside it. Any setting it cannot read counts as logging: the search is refused."""
    try:
        with cur.connection.transaction():
            cur.execute("SELECT current_setting('log_statement') AS ls, "
                        "current_setting('log_min_duration_statement') AS md, "
                        "current_setting('log_min_duration_sample', true) AS ms, "
                        "current_setting('auto_explain.log_min_duration', true) AS ae, "
                        "current_setting('log_transaction_sample_rate', true) AS ts")
            row = cur.fetchone()
    except Exception as exc:  # noqa: BLE001
        log.warning("safesearch: logging settings unreadable (%s)", type(exc).__name__)
        return False
    vals = list(row.values()) if isinstance(row, dict) else list(row)
    ls, md, ms, ae, ts = vals
    return (ls == "none" and md == "-1" and ms in (None, "-1") and ae is None
            and (ts is None or float(ts) == 0.0))


def _transcript(conn, peer_id, label: str, q: str, k: int) -> dict:
    from apps.context import validation as ctx_validation
    space = store.configured_space()
    ns = ctx_validation.namespace()
    lexemes, _tfs = lexical.terms(q)
    if not lexemes:
        return {"scope": "transcript", "k": k, "hits": [], "truncated": False}
    where, args = ctxindex.Filters(namespace=ns, seat=label).sql_latest(space)
    sql = ("WITH cand AS ("
           "  SELECT c.id, sm.key, c.src, c.gen, c.batch, c.first_ord, c.last_ord, c.time_last, l.lexemes, l.tfs "
           "  FROM mesh_ctx_chunks c "
           "  JOIN mesh_ctx_lexical l ON l.space = c.space AND l.text_sha256 = c.text_sha256 AND l.derivation = %s "
           "  JOIN shared_memory sm ON sm.id = c.src_id "
           " WHERE " + where + " AND l.lexemes && %s::text[] "
           "    AND sm.created_by_peer_id = %s::uuid AND sm.namespace = c.namespace AND c.seat = %s "
           "    AND (%s OR sm.embed_policy = 'allowed') "
           "    AND NOT EXISTS (SELECT 1 FROM shared_memory_redaction r WHERE r.memory_id = sm.id) "
           # Every item in the chunk's ordinal range exists, unredacted, and was written by the asker's own peer, and no
           # version of it by anyone else (Codex review of 3480db3f, P2-6): a manifest completed by one peer over
           # another's items proves nothing about them.
           "    AND NOT EXISTS (SELECT 1 FROM generate_series(c.first_ord, c.last_ord) AS o(n) "
           "      WHERE NOT EXISTS (SELECT 1 FROM shared_memory i WHERE i.namespace = c.namespace "
           "                          AND i.key = format('ctx/%%s/%%s/%%s/%%s/%%s', c.seat, c.src, lpad(c.gen::text, 4, '0'), "
           "                                             lpad(c.batch::text, 6, '0'), lpad(o.n::text, 10, '0')) "
           "                          AND i.created_by_peer_id = %s::uuid AND (%s OR i.embed_policy = 'allowed') "
           "                          AND NOT EXISTS (SELECT 1 FROM shared_memory_redaction ri WHERE ri.memory_id = i.id)) "
           "         OR EXISTS (SELECT 1 FROM shared_memory i2 WHERE i2.namespace = c.namespace "
           "                     AND i2.key = format('ctx/%%s/%%s/%%s/%%s/%%s', c.seat, c.src, lpad(c.gen::text, 4, '0'), "
           "                                         lpad(c.batch::text, 6, '0'), lpad(o.n::text, 10, '0')) "
           "                     AND i2.created_by_peer_id <> %s::uuid)) "
           "  ORDER BY c.id DESC LIMIT %s) "
           "SELECT cand.key, cand.src, cand.gen, cand.batch, cand.first_ord, cand.last_ord, cand.time_last, "
           "  (SELECT count(*) FROM unnest(cand.lexemes) AS u(t) WHERE u.t = ANY(%s::text[])) AS matched, "
           "  (SELECT coalesce(sum(u.tf), 0) FROM unnest(cand.lexemes, cand.tfs) AS u(t, tf) "
           "     WHERE u.t = ANY(%s::text[])) AS tf, "
           "  (SELECT count(*) FROM cand) AS examined "
           "FROM cand ORDER BY matched DESC, tf DESC, cand.time_last DESC, cand.id DESC LIMIT %s")
    gate = store.forbidden_rows_open()
    params = [lexical.DERIVATION, *args, lexemes, str(peer_id), label, gate, str(peer_id), gate,
              str(peer_id), EXAMINE + 1, lexemes, lexemes, k + 1]
    with dbconn.request_server_internal(conn) as c:
        with c.cursor(row_factory=dict_row) as cur:
            _timeout(cur)
            # This statement carries the query's terms as bind values: an error log line must not print them (Codex
            # review of 3480db3f, P2-8). log_parameter_max_length itself needs a superuser; divergence 114 says so.
            cur.execute("SELECT set_config('log_parameter_max_length_on_error', '0', true)")
            if not statement_logging_off(cur):
                raise Refused(503, "E_SAFE_SEARCH_LOGGING", "this database logs statements; transcript search is off",
                              "misconfigured")
            cur.execute(sql, params)
            rows = cur.fetchall()
    examined = int(rows[0]["examined"]) if rows else 0
    hits = [{"key": r["key"], "src": r["src"], "gen": r["gen"], "batch": r["batch"], "first_ord": r["first_ord"],
             "last_ord": r["last_ord"], "date": r["time_last"].isoformat(), "rank": n}
            for n, r in enumerate(rows[:k], start=1)]
    return {"scope": "transcript", "k": k, "hits": hits, "truncated": len(rows) > k or examined > EXAMINE}


def write_audit(conn, *, peer_id, label, scope, digest, keys, outcome, duration_ms, free_bytes, recheck=None):
    """The audit row and the retention prune, in their own short transaction. Raises on failure.

    recheck(cur) -> keys, when given, runs FIRST in the same transaction (the mail hits' FOR SHARE recheck) and the
    row records the keys it returns: what the answer will carry. Returns those keys."""
    with dbconn.request_server_internal(conn) as c:
        with c.cursor() as cur:
            _timeout(cur)
            if recheck is not None:
                keys = recheck(cur)
            cur.execute("INSERT INTO safe_search_audit (peer_id, label, scope, query_hmac, result_keys, "
                        "n_results, outcome, duration_ms, free_bytes) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (str(peer_id), label, scope, digest, list(keys), len(keys), outcome, int(duration_ms),
                         free_bytes))
        # The retention cleanup in its own savepoint (review N-P3-2): a slow or failed cleanup is rolled back alone and
        # never withholds the answer whose row this transaction writes.
        try:
            with c.transaction():
                with c.cursor() as cur:
                    cur.execute("DELETE FROM safe_search_audit WHERE at < now() - make_interval(days => %s)",
                                (RETENTION_DAYS,))
        except Exception as exc:  # noqa: BLE001
            log.warning("safesearch: retention cleanup skipped (%s)", type(exc).__name__)
    return list(keys)


def _audit_refusal(conn, **row) -> None:
    """A refusal's audit row: best effort, it never changes the refusal. The type alone is logged."""
    try:
        write_audit(conn, **row)
    except Exception as exc:  # noqa: BLE001
        log.error("safesearch: audit row not written (%s)", type(exc).__name__)


def handle(conn, peer_id, raw: bytes) -> tuple[int, dict, dict]:
    """(status, body, extra headers) for one authenticated request. conn is a serving connection with no open
    transaction. The query is never logged, echoed or stored; only its HMAC is."""
    t0 = time.monotonic()
    label = memory_handlers.roster_label_of(peer_id)
    scope, digest, keys, free_bytes = None, None, [], None
    outcome = "error"
    locked = False
    advised = False
    audited = False
    try:
        try:
            if not enabled():
                raise Refused(403, "E_SAFE_SEARCH_OFF", "safe search is switched off", "off")
            entry, label = _who(peer_id)
            key = audit_key()
            excluded = exclusions()
            if key is None or excluded is None:
                raise Refused(503, "E_SAFE_SEARCH_MISCONFIGURED",
                              "safe search is on but its audit key or exclusion list is missing", "misconfigured")
            q, scope, k = _parse(raw)
            digest = query_digest(key, q)
            _caps(q, k)
            if scope not in entry["scopes"]:
                raise Refused(403, "E_SAFE_SEARCH_NOT_ALLOWED", f"this seat's allow entry does not cover {scope}",
                              "denied")
            if scope == "mail":
                with dbconn.request_server_internal(conn) as c:
                    try:
                        check_permission(MESH_CHAT_NAMESPACE, peer_id, "read", c, resource=NAMESPACE_WIDE)
                    except HandlerError as exc:
                        raise Refused(403, exc.code, exc.message, "denied")
            if not _lock.acquire(blocking=False):
                raise Refused(503, "E_SAFE_SEARCH_BUSY", "another safe search is running", "busy",
                              retry_after=BUSY_RETRY_AFTER_S)
            locked = True
            if not _advisory(conn, True):
                raise Refused(503, "E_SAFE_SEARCH_BUSY", "another safe search is running", "busy",
                              retry_after=BUSY_RETRY_AFTER_S)
            advised = True
            free_bytes = read_free_memory()
            if free_bytes is None:
                raise Refused(503, "E_SAFE_SEARCH_MEMORY_UNKNOWN", "free memory cannot be read here",
                              "memory_unknown")
            if free_bytes < min_free_bytes():
                raise Refused(503, "E_SAFE_SEARCH_LOW_MEMORY", "free memory is under the safe-search floor",
                              "low_memory", retry_after=60)
            if _answered_today(conn, peer_id) >= DAILY_LIMIT:
                raise Refused(429, "E_SAFE_SEARCH_DAILY_CAP", f"{DAILY_LIMIT} safe searches in 24 hours", "capped")
            recheck = None
            if scope == "mail":
                body, chosen = _mail(conn, peer_id, label, q, k, excluded)
                if chosen:
                    space = store.configured_space()

                    def recheck(cur, body=body, chosen=chosen, space=space):
                        cur.execute(_RECHECK_SQL, {"ids": [i for i, _ in chosen], "shas": [s for _, s in chosen],
                                                   "space": space.name, "deriv": lexical.DERIVATION})
                        alive = {r[0] for r in cur.fetchall()}
                        if any(i not in alive for i, _s in chosen):        # the k hits and the one past them
                            raise ResultChanged()
                        return [h["key"] for h in body["hits"]]
            else:
                body = _transcript(conn, peer_id, label, q, k)
            hit_keys = [h["key"] for h in body["hits"]]
            # An answer exists only with its audit row, written while the lock is held, so the daily cap counts it
            # and no answer leaves without a record (review P2-2). A failed write is a 503 with no hits.
            try:
                write_audit(conn, peer_id=peer_id, label=label, scope=scope, digest=digest, keys=hit_keys,
                            outcome="ok", duration_ms=(time.monotonic() - t0) * 1000, free_bytes=free_bytes,
                            recheck=recheck)
            except ResultChanged:
                outcome = "changed"
                return 503, {"error": "E_SAFE_SEARCH_RETRY", "message": "the mail changed during the search; retry"}, \
                    {"Retry-After": "1"}
            except Exception as exc:  # noqa: BLE001
                log.error("safesearch: audit row not written (%s); the answer is withheld", type(exc).__name__)
                outcome = "error"
                return 503, {"error": "E_SAFE_SEARCH_AUDIT", "message": "the audit row could not be written"}, {}
            audited = True
            return 200, body, {}
        except Refused as r:
            outcome = r.outcome
            return r.status, r.body(), ({"Retry-After": str(r.retry_after)} if r.retry_after else {})
        except Exception as exc:  # noqa: BLE001 - never echo an error that might carry the query or its terms
            log.error("safesearch: %s", type(exc).__name__)
            outcome = "error"
            return 500, {"error": "E_SAFE_SEARCH_ERROR", "message": "the safe search failed"}, {}
    finally:
        if not audited:
            _audit_refusal(conn, peer_id=peer_id, label=label, scope=scope, digest=digest, keys=keys, outcome=outcome,
                           duration_ms=(time.monotonic() - t0) * 1000, free_bytes=free_bytes)
        if advised:
            try:
                if not _advisory(conn, False):
                    log.error("safesearch: the advisory lock was not held at release")
            except Exception as exc:  # noqa: BLE001 - the session ends with the connection; the lock goes with it
                log.error("safesearch: advisory unlock failed (%s)", type(exc).__name__)
        if locked:
            _lock.release()


__all__ = ["DAILY_LIMIT", "EXAMINE", "MAIL_HIT_FIELDS", "MAX_K", "MAX_QUERY_CHARS", "OUTCOMES", "Refused",
           "TRANSCRIPT_HIT_FIELDS", "free_memory_bytes", "handle", "query_digest", "read_free_memory", "write_audit"]
