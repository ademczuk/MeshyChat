"""The transcript vector arm by sign codes (goal item 2 of 18 Dec 2026; oxxxxxx's decision A, e7877d / 24cf39).

WHY. A transcript search over all seats, or over one busy seat's whole history, selects far more than EXACT_MAX chunks
and goes to the sharded path: at most MAX_SHARDS_PER_QUERY shards of 50,000 rows, loaded cold from 11 GB of vectors
inside a 15 s budget. Most broad searches have answered 503 E_CTX_SEARCH_TIMEOUT since early November (production's
access log); on 18 Dec all nine broad searches after the restart did.

WHAT. Every stored transcript vector keeps 768 sign bits (96 bytes: bit i is "dimension i > 0", np.packbits order) in
files beside the server, written by tools/ctxsig/build_signatures.py, never by the server. A search:
  1. scans every code for the Hamming distance to the query's bits, in chunks, with the deadline checked between them;
  2. takes the RESCORE_N nearest distinct texts and reads their full vectors by digest (mesh_ctx_vectors_pkey);
  3. orders those texts by the exact cosine and returns their chunks under the request's filters, newest indexed gen
     only, at most SAME_TEXT_MAX chunks per text (the same words in many turns are one result, not many).
Measured offline over all 3,437,199 vectors and 89 questions (18 Dec): the exact top 10 is inside the 2,000 nearest
codes 98.8% of the time (ranks 2 to 10 alone 98.6%), 99.6% inside 4,000. Reading 2,000 vectors by digest took 2.8 s.

WHERE IT RUNS. Only for a request the exact path cannot take (more than EXACT_MAX chunks selected) and with no src,
project or until filter: those keep the sharded path, unchanged. `since` and `seat` are applied in the scan, per TEXT:
a text counts when any of its chunks is new enough, and when any of its chunks is the seat's (the seats file, one bit
per seat). The two are not tied to the same chunk, so a text can pass the scan and still have no chunk that passes
both; the request's own chunk filters are applied afterwards, as on every path, and such a text returns nothing.
A seat the builder has not met yet keeps the sharded path.

WHAT IS NEWER THAN THE CODES. The builder runs on a timer, so the newest chunks have no code yet. Every search also
reads the texts of the chunks written after the builder's watermark (mesh_ctx_chunks.id, newest first, at most
ctxindex.SIG_TAIL_MAX rows, under the request's filters) and scores them exactly beside the scan's candidates. More
rows than that past the watermark and the answer says truncated.

THE FILES (MESHY_CTX_SIG_DIR/<space slug>/), all read-only memory maps here:
  manifest.json  {"version": 1, "space", "namespace", "rows", "segments": [{"name", "rows"}], "times": <file>, ...}
  <seg>.bits     rows x 96 bytes       <seg>.sha   rows x 32 bytes (the text_sha256)
  <times>        rows x int32: the newest time_last of the text, in whole minutes since 1970 (0: not known)
  <seat_file>    rows x uint64: bit i set when a current chunk of seat manifest["seats"][i] holds the text
The builder writes new files under new names and replaces manifest.json last (os.replace), so a reader sees a whole
old set or a whole new one. THE SWITCH: a file named `off`, either MESHY_CTX_SIG_DIR/off (every space) or
MESHY_CTX_SIG_DIR/<space slug>/off (that space), turns this arm off at the next request, no restart.

Version 1 of the manifest means 768 sign bits per text (BITS_BYTES); it carries no bit width of its own. The maps are
of files nobody writes again: the builder only adds files and replaces the manifest. A file cut short under a live map
would be an access fault of the process on Linux and macOS (SIGBUS), which no `except` here can catch; HQD is Windows,
where a mapped file cannot be cut or removed at all.
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import logging
import os
import re
import threading

import numpy as np

from . import spaces

log = logging.getLogger("meshychat.meshsem.ctxsig")

#: Distinct texts read in full and scored exactly (oxxxxxx's decision A: 2,000).
RESCORE_N = 2000
#: Chunks returned per distinct text: the newest ones. The same words recur in many turns (system reminders, repeated
#: tool output); 30% of sampled current chunks share their text with another (18 Dec), on average about 200 times.
SAME_TEXT_MAX = 5
#: Rows per scan step: about 3 MB of codes and 25 MB of intermediate per step.
SCAN_ROWS = 262_144
BITS_BYTES = 96
SHA_BYTES = 32
OFF_FLAG = "off"
_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")       # a name the manifest gives: one path component
#: One bit per seat in the seats file.
MAX_SEATS = 64
MANIFEST = "manifest.json"
_SLUG = re.compile(r"[^a-z0-9]+")


def enabled_dir() -> str | None:
    """MESHY_CTX_SIG_DIR, or None: unset means the arm does not exist."""
    root = os.environ.get("MESHY_CTX_SIG_DIR", "").strip()
    return root or None


def space_dir(root: str, space_name: str) -> str:
    return os.path.join(root, _SLUG.sub("-", space_name.lower()).strip("-"))


def query_bits(qunit: np.ndarray) -> np.ndarray:
    """The query's 768 sign bits as 12 uint64 words, in the codes' byte order."""
    return np.frombuffer(np.packbits(np.asarray(qunit) > 0).tobytes(), np.uint64)


def code_of(vectors: np.ndarray) -> np.ndarray:
    """(rows, 96) uint8 codes of float vectors (rows, 768): bit i set when dimension i is above zero."""
    return np.packbits(np.asarray(vectors) > 0, axis=1)


@dataclasses.dataclass
class _Segment:
    name: str
    rows: int
    bits: np.ndarray            # (rows, 12) uint64, memory-mapped read-only
    sha: np.ndarray             # (rows, 32) uint8, memory-mapped read-only


class SigIndex:
    """One manifest generation of one space's codes, memory-mapped read-only. NEVER changed once loaded: when
    manifest.json changes, index_for() makes a new object, and a search that already holds this one keeps its
    segments, times, seats and watermark together. Reloading in place let a search scan the old segments and then read
    the NEW watermark for its tail, so texts added by that build were in neither (GitHub Codex on #765, ctxsig.py:231)."""

    def __init__(self, folder: str):
        self.folder = folder
        self.stamp = None
        self.segments: list[_Segment] = []
        self.times: np.ndarray | None = None
        self.seats: np.ndarray | None = None
        self.meta: dict = {}

    def _stamp(self):
        st = os.stat(os.path.join(self.folder, MANIFEST))
        return (st.st_mtime_ns, st.st_size)

    def load(self) -> None:
        with open(os.path.join(self.folder, MANIFEST), encoding="utf-8") as f:
            meta = json.load(f)
        if not isinstance(meta, dict) or meta.get("version") != 1:
            raise ValueError("signature manifest version")
        mark = meta.get("chunk_watermark", 0)
        if type(mark) is not int or mark < 0 or type(meta.get("rows")) is not int or not isinstance(meta.get("segments"), list):
            raise ValueError("signature manifest fields")
        for name in [meta.get("times"), meta.get("seat_file")] + [s.get("name") if isinstance(s, dict) else None
                                                                    for s in meta["segments"]]:
            if name is not None and not (isinstance(name, str) and _FILE_NAME.fullmatch(name)):
                raise ValueError("signature manifest file name")
        names = meta.get("seats")
        if names is not None:
            # seat_bit reads this list by position. A text would match a part of a seat's name, an object has no
            # positions (the search then raised, past index_for), and a name held twice leaves a bit no search asks for.
            # The builder writes none of these; a folder that holds one is no index (the read of #765).
            if not isinstance(names, list) or not all(type(n) is str for n in names):
                raise ValueError("signature manifest seats")
            if len(set(names)) != len(names):
                raise ValueError("signature manifest names a seat twice")
        segs, total = [], 0
        for s in meta["segments"]:
            if type(s.get("rows")) is not int or not isinstance(s.get("name"), str):
                raise ValueError("signature manifest segment")
            rows = s["rows"]
            if rows <= 0:
                continue
            bits = np.memmap(os.path.join(self.folder, s["name"] + ".bits"), np.uint64, "r", shape=(rows, BITS_BYTES // 8))
            sha = np.memmap(os.path.join(self.folder, s["name"] + ".sha"), np.uint8, "r", shape=(rows, SHA_BYTES))
            segs.append(_Segment(s["name"], rows, bits, sha))
            total += rows
        if total != int(meta["rows"]):
            raise ValueError("signature manifest says %s rows, its segments hold %s" % (meta["rows"], total))
        times = None
        if meta.get("times"):
            times = np.memmap(os.path.join(self.folder, meta["times"]), np.int32, "r", shape=(total,))
        seats = None
        if meta.get("seat_file"):
            if len(meta.get("seats") or []) > MAX_SEATS:
                raise ValueError("signature manifest names more than %d seats" % MAX_SEATS)
            seats = np.memmap(os.path.join(self.folder, meta["seat_file"]), np.uint64, "r", shape=(total,))
        self.segments, self.times, self.seats, self.meta = segs, times, seats, meta

    @property
    def rows(self) -> int:
        return sum(s.rows for s in self.segments)

    @property
    def watermark(self) -> int:
        """The greatest mesh_ctx_chunks.id the builder has read: chunks past it have no code yet."""
        return int(self.meta.get("chunk_watermark") or 0)

    def seat_bit(self, seat: str) -> int | None:
        """The seat's bit in the seats file; None without a seats file or for a seat the builder has not met."""
        names = self.meta.get("seats") or []
        if self.seats is None or seat not in names:
            return None
        return 1 << names.index(seat)

    def nearest(self, qunit: np.ndarray, n: int, *, since_minute: int | None = None, seat_bit: int | None = None,
                deadline=None, check=None) -> list[tuple[str, int]]:
        """The n nearest texts by Hamming distance as (text_sha256 hex, distance), nearest first; ties by position.
        With `since_minute`, a text whose newest chunk is older (or not known) is left out of the scan; with
        `seat_bit`, a text no current chunk of that seat holds."""
        qb = query_bits(qunit)
        best_d = np.empty(0, np.uint16)
        best_i = np.empty(0, np.int64)
        base = 0
        for seg in self.segments:
            for a in range(0, seg.rows, SCAN_ROWS):
                if check is not None:
                    check(deadline, "signature scan at row %d" % (base + a))
                blk = seg.bits[a:a + SCAN_ROWS]
                d = np.bitwise_count(blk ^ qb).sum(axis=1, dtype=np.uint16)
                idx = np.arange(base + a, base + a + len(blk), dtype=np.int64)
                keep = None
                if since_minute is not None:
                    keep = self.times[base + a:base + a + len(blk)] >= since_minute
                if seat_bit is not None:
                    of_seat = (self.seats[base + a:base + a + len(blk)] & np.uint64(seat_bit)) != 0
                    keep = of_seat if keep is None else keep & of_seat
                if keep is not None:
                    d, idx = d[keep], idx[keep]
                d = np.concatenate([best_d, d])
                idx = np.concatenate([best_i, idx])
                if len(d) > n:
                    d, idx = _keep_nearest(d, idx, n)
                best_d, best_i = d, idx
            base += seg.rows
        order = np.lexsort((best_i, best_d))
        return [(self._sha_hex(int(best_i[j])), int(best_d[j])) for j in order]

    def _sha_hex(self, row: int) -> str:
        for seg in self.segments:
            if row < seg.rows:
                return bytes(seg.sha[row]).hex()
            row -= seg.rows
        raise IndexError(row)


def _keep_nearest(d: np.ndarray, idx: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """The n entries with the smallest distance; among those tied at the cut, the lowest positions, so the answer does
    not depend on how the rows were cut into scan steps (a plain argpartition kept an arbitrary one of a tie).
    Entries of EQUAL distance are always in ascending position in `d`: each step appends a block of higher positions
    after the kept ones, and the kept ones are taken in array order. So the first ones of a tie are its lowest."""
    kth = np.partition(d, n - 1)[n - 1]
    below = np.nonzero(d < kth)[0]
    tied = np.nonzero(d == kth)[0][:n - len(below)]
    keep = np.concatenate([below, tied])
    return d[keep], idx[keep]


_lock = threading.Lock()
_indexes: dict[str, SigIndex] = {}


def index_for(space: spaces.Space, namespace: str) -> SigIndex | None:
    """The space's signature index when the arm is on and usable for this namespace, else None (the caller falls back
    to the sharded path). Never raises: a missing, half-written or foreign set of files is no index."""
    root = enabled_dir()
    if root is None:
        return None
    folder = space_dir(root, space.name)
    if os.path.exists(os.path.join(root, OFF_FLAG)) or os.path.exists(os.path.join(folder, OFF_FLAG)):
        return None
    try:
        with _lock:
            idx = _indexes.get(folder)
            stamp = SigIndex(folder)._stamp()
            if idx is None or idx.stamp != stamp:
                idx = SigIndex(folder)                     # a new object per manifest: see the class
                idx.load()
                idx.stamp = stamp
                _indexes[folder] = idx
    except Exception as exc:                 # noqa: BLE001 - files that cannot be used are no index: a search never fails on them
        # One line per request while the folder stays broken (the count asks, then the search): loud on purpose.
        log.warning("ctxsig: no usable signature index in %s (%s: %s); the sharded path answers", folder,
                    type(exc).__name__, exc)
        return None
    if idx.meta.get("space") != space.name or idx.meta.get("namespace") != namespace or idx.rows == 0:
        return None
    return idx


def usable_for(f) -> bool:
    """This arm answers requests with no src, project or until filter. `since` and `seat` are applied in the scan."""
    return f.src is None and f.project is None and f.until is None


def minute_of(t: _dt.datetime) -> int:
    return int(t.timestamp() // 60)


__all__ = ["MANIFEST", "MAX_SEATS", "OFF_FLAG", "RESCORE_N", "SAME_TEXT_MAX", "SigIndex", "code_of", "enabled_dir", "index_for",
           "minute_of", "query_bits", "space_dir", "usable_for"]
