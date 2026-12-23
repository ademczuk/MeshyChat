"""Build and keep the transcript sign codes that apps/meshsem/ctxsig.py reads (goal item 2, 18 Dec 2026).

    python tools/ctxsig/build_signatures.py --out DIR [--seed-from PASSDIR --seed-tag full] [--max-chunks N]

DIR is MESHY_CTX_SIG_DIR; the files go to DIR/<space slug>/ (ctxsig.space_dir). The database is read only: a
read-only session (default_transaction_read_only, statement_timeout), DSN from MESHY_DSN. Nothing is written there.

One run:
  1. loads the manifest, or seeds segment 0 from a full pass's files (a read-only pass over mesh_ctx_vectors that kept
     each vector's text_sha256 and np.packbits(vector > 0): work-20261216-ctxsig/fullpass.py writes exactly that);
  2. streams the namespace's CURRENT chunks with an id past the manifest's watermark, by id (mesh_ctx_chunks_pkey):
     each known text's newest time_last moves up and its seat's bit is set; texts with no code yet are collected;
  3. reads those texts' vectors by digest (mesh_ctx_vectors_pkey) and appends them as a new segment;
  4. writes the times and seats files under new names, then replaces manifest.json last (os.replace). A reader maps a
     whole old set or a whole new one; files a manifest no longer names are removed when nothing maps them any more.
  5. past MERGE_OVER segments (a run every five minutes makes about 288 a day, and a reader maps two files per
     segment under one lock), all segments are copied, in order, into ONE new segment before the manifest is written.
     Row order is unchanged, so the times and seats files still line up.
One builder per folder: an exclusive lock on build.lock is held for the whole run; a second run exits at once.
A seat keeps its bit for good (the manifest's "seats" list only grows; ctxsig.MAX_SEATS of them at most), and a bit is
never cleared: a text whose chunks of a seat are all gone still passes the scan for that seat and then returns no chunk.
It pauses while available RAM is under MIN_FREE_GB or production's livez is slow, as the full pass did.
"""
# In the public tree this tool cannot make its first run: with no manifest it needs --seed-from, and the files that
# option reads are written by a script of the original deployment that is not part of this tree (step 1 above). The
# default address of the livez check below is that deployment's too: set MESHY_CTX_SIG_LIVEZ to your own server's
# /v1/livez, or the builder waits in 5 s steps without a word.
from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import json
import os
import shutil
import sys
import time
import urllib.request

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
from apps.meshsem import ctxsig  # noqa: E402

SPACE = "embeddinggemma-300m/768/retrieval-v1"
NAMESPACE = "shared/transcript-context"
DIMS = 768
CHUNK_BATCH = 50_000
VECTOR_BATCH = 2048
MIN_FREE_GB, SLOW_S, PAUSE_S = 1.5, 1.0, 0.2
MERGE_OVER = 64
LIVEZ = os.environ.get("MESHY_CTX_SIG_LIVEZ", "http://192.168.50.20:6310/v1/livez")


def say(*x):
    print(dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), *x, flush=True)


class _MS(ctypes.Structure):
    _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in ("tp", "ap", "tf", "af", "tv", "av", "x")]


def free_gb() -> float:
    if os.name != "nt":
        return 99.0
    s = _MS(); s.l = ctypes.sizeof(_MS); ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)); return s.ap / 2**30


def livez_slow() -> bool:
    t = time.perf_counter()
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(LIVEZ, timeout=10) as r:
            ok = r.status == 200
    except Exception:
        ok = False
    return (not ok) or time.perf_counter() - t > SLOW_S


def wait_for_room(check_livez=True) -> float:
    waited = 0.0
    while free_gb() < MIN_FREE_GB or (check_livez and livez_slow()):
        time.sleep(5); waited += 5
    return waited


def first8(sha: np.ndarray) -> np.ndarray:
    return np.frombuffer(np.ascontiguousarray(sha[:, :8]).tobytes(), ">u8")


class Known:
    """Row of a text by its digest: a sorted index of the first 8 bytes (about 55 MB for 3.4 million texts), the full
    32 bytes checked on a hit against the segment files, read through memory maps, never copied whole."""

    def __init__(self, shas: list[np.ndarray]):
        self.parts, self.starts, start = shas, [], 0
        keys = []
        for s in shas:
            self.starts.append(start); start += len(s)
            keys.append(first8(s))
        key = np.concatenate(keys) if keys else np.zeros(0, ">u8")
        self.order = np.argsort(key, kind="stable"); self.key = key[self.order]

    def _sha(self, row: int) -> bytes:
        for s, st in zip(self.parts, self.starts):
            if row < st + len(s):
                return bytes(s[row - st])
        raise IndexError(row)

    def rows(self, digests: list[bytes]) -> np.ndarray:
        """Row per digest, -1 when the text has no code."""
        if not digests:
            return np.zeros(0, np.int64)
        d = np.frombuffer(b"".join(digests), np.uint8).reshape(-1, 32)
        want = first8(d)
        pos = np.searchsorted(self.key, want)
        out = np.full(len(want), -1, np.int64)
        for i, (p, w) in enumerate(zip(pos, want)):
            while p < len(self.key) and self.key[p] == w:
                r = int(self.order[p])
                if self._sha(r) == bytes(d[i]):
                    out[i] = r; break
                p += 1
        return out


def write_atomic(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)


def lock_folder(folder: str):
    """An exclusive, non-blocking lock on build.lock, held until the returned file is closed (or the process ends, however
    it ends). Two runs that overlapped would both name their new segment seg-N and overwrite each other's."""
    f = open(os.path.join(folder, "build.lock"), "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise SystemExit("another build is running in %s" % folder) from None
    return f


def merge_segments(folder: str, segs: list, rows: int) -> list:
    """All segments copied in order into one new segment; returns the new segment list. The old files stay until a
    later run finds that no manifest names them and nothing maps them."""
    n = 1 + max(int(s["name"].split("-")[1]) for s in segs)
    name = "seg-%05d" % n
    for ext, width in (("sha", 32), ("bits", ctxsig.BITS_BYTES)):
        tmp = os.path.join(folder, "%s.%s.tmp" % (name, ext))
        with open(tmp, "wb") as out:
            for s in segs:
                if int(s["rows"]) > 0:
                    with open(os.path.join(folder, "%s.%s" % (s["name"], ext)), "rb") as part:
                        shutil.copyfileobj(part, out, 1 << 20)
            out.flush(); os.fsync(out.fileno())
        if os.path.getsize(tmp) != rows * width:
            os.remove(tmp)
            raise SystemExit("merged %s would hold %d rows of %d bytes, not what the segments say" % (ext, rows, width))
        os.replace(tmp, os.path.join(folder, "%s.%s" % (name, ext)))
    say("merged", len(segs), "segments into", name)
    return [{"name": name, "rows": rows}]


def load_manifest(folder: str) -> dict | None:
    p = os.path.join(folder, ctxsig.MANIFEST)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def seed(folder: str, pass_dir: str, tag: str) -> dict:
    state = json.load(open(os.path.join(pass_dir, tag + ".state.json"), encoding="utf-8"))
    rows = int(state["rows"])
    for ext, width in (("sha", 32), ("bits", 96)):
        src = os.path.join(pass_dir, "%s.%s" % (tag, ext))
        if os.path.getsize(src) != rows * width:
            raise SystemExit("%s holds %d bytes, %d rows of %d expected" % (src, os.path.getsize(src), rows, width))
        tmp = os.path.join(folder, "seg-00000.%s.tmp" % ext)
        shutil.copyfile(src, tmp); os.replace(tmp, os.path.join(folder, "seg-00000.%s" % ext))
    write_atomic(os.path.join(folder, "times-00000.i4"), np.zeros(rows, np.int32).tobytes())
    write_atomic(os.path.join(folder, "seats-00000.u8"), np.zeros(rows, np.uint64).tobytes())
    meta = {"version": 1, "space": SPACE, "namespace": NAMESPACE, "rows": rows,
            "segments": [{"name": "seg-00000", "rows": rows}], "times": "times-00000.i4", "chunk_watermark": 0,
            "seats": [], "seat_file": "seats-00000.u8",
            "seeded_from": os.path.join(pass_dir, tag), "built_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    write_atomic(os.path.join(folder, ctxsig.MANIFEST), json.dumps(meta, indent=1).encode())
    say("seeded", rows, "texts from", pass_dir, tag)
    return meta


def connect():
    import psycopg
    from psycopg.rows import dict_row
    dsn = os.environ.get("MESHY_DSN")
    if not dsn:
        raise SystemExit("MESHY_DSN is not set")
    conn = psycopg.connect(dsn, connect_timeout=10, row_factory=dict_row,
                           options="-c default_transaction_read_only=on -c statement_timeout=60000 "
                                   "-c application_name=kxxx-ctxsig-build")
    conn.read_only = True
    if conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] != "on":
        raise SystemExit("not a read-only session")
    return conn


def run(out: str, pass_dir: str | None, tag: str, max_chunks: int | None, conn=None, check_livez=True) -> dict:
    folder = ctxsig.space_dir(out, SPACE)
    os.makedirs(folder, exist_ok=True)
    lock = lock_folder(folder)
    try:
        return _run(folder, pass_dir, tag, max_chunks, conn, check_livez)
    finally:
        lock.close()


def _run(folder: str, pass_dir: str | None, tag: str, max_chunks: int | None, conn, check_livez) -> dict:
    meta = load_manifest(folder)
    if meta is None:
        if not pass_dir:
            raise SystemExit("no manifest in %s and no --seed-from" % folder)
        meta = seed(folder, pass_dir, tag)
    rows = int(meta["rows"])
    shas = [np.memmap(os.path.join(folder, s["name"] + ".sha"), np.uint8, "r", shape=(int(s["rows"]), 32))
            for s in meta["segments"] if int(s["rows"]) > 0]
    known = Known(shas)
    times = np.fromfile(os.path.join(folder, meta["times"]), np.int32).copy()
    if len(times) != rows:
        raise SystemExit("times file holds %d rows, manifest %d" % (len(times), rows))
    mark = int(meta["chunk_watermark"])
    if not meta.get("seat_file"):
        if mark > 0:                                      # chunks already read without their seats: they are not read again
            raise SystemExit("this manifest was built without seats; build a new folder from the seed")
        seatbits = np.zeros(rows, np.uint64)
    else:
        seatbits = np.fromfile(os.path.join(folder, meta["seat_file"]), np.uint64).copy()
    if len(seatbits) != rows:
        raise SystemExit("seats file holds %d rows, manifest %d" % (len(seatbits), rows))
    names = list(meta.get("seats") or [])
    bit_of = {name: np.uint64(1 << i) for i, name in enumerate(names)}
    conn = conn or connect()
    seen, new = 0, {}
    t0 = time.time(); waited = 0.0
    while max_chunks is None or seen < max_chunks:
        waited += wait_for_room(check_livez)
        cur = conn.execute("SELECT id, text_sha256, time_last, seat FROM mesh_ctx_chunks WHERE id > %s AND space = %s "
                           "AND namespace = %s AND current ORDER BY id LIMIT %s", (mark, SPACE, NAMESPACE, CHUNK_BATCH))
        batch = cur.fetchall(); conn.rollback()
        if not batch:
            break
        digests = [bytes.fromhex(r["text_sha256"]) for r in batch]
        minutes = np.array([int(r["time_last"].timestamp() // 60) for r in batch], np.int64)
        for r in batch:
            if r["seat"] not in bit_of:
                if len(names) >= ctxsig.MAX_SEATS:
                    raise SystemExit("more than %d seats: the seats file has one bit per seat" % ctxsig.MAX_SEATS)
                bit_of[r["seat"]] = np.uint64(1 << len(names)); names.append(r["seat"])
        bits = np.array([bit_of[r["seat"]] for r in batch], np.uint64)
        where = known.rows(digests)
        hit = where >= 0
        np.maximum.at(times, where[hit], minutes[hit].astype(np.int32))
        np.bitwise_or.at(seatbits, where[hit], bits[hit])
        for d, m, w, b in zip(digests, minutes, where, bits):
            if w < 0:
                old = new.get(d, (0, np.uint64(0)))
                new[d] = (max(old[0], int(m)), old[1] | b)
        mark = int(batch[-1]["id"]); seen += len(batch)
        time.sleep(PAUSE_S)
    say("chunks read", seen, "to id", mark, "| new texts", len(new), "| waited %.0f s" % waited)
    add_sha, add_bits, add_times, add_seats = [], [], [], []
    todo = sorted(new)
    for start in range(0, len(todo), VECTOR_BATCH):
        waited += wait_for_room(check_livez)
        part = todo[start:start + VECTOR_BATCH]
        cur = conn.execute("SELECT text_sha256, dim, vector FROM mesh_ctx_vectors WHERE space = %s AND text_sha256 = ANY(%s::text[])",
                           (SPACE, [d.hex() for d in part]))
        got = cur.fetchall(); conn.rollback()
        for r in got:
            if int(r["dim"]) != DIMS:
                continue
            v = np.frombuffer(bytes(r["vector"]), "<f4")
            if v.shape[0] != DIMS or not np.isfinite(v).all():
                continue
            d = bytes.fromhex(r["text_sha256"])
            add_sha.append(d); add_bits.append(ctxsig.code_of(v[None, :])[0].tobytes())
            add_times.append(new[d][0]); add_seats.append(new[d][1])
        time.sleep(PAUSE_S)
    segs = list(meta["segments"])
    if add_sha:
        n = 1 + max(int(s["name"].split("-")[1]) for s in segs)
        name = "seg-%05d" % n
        write_atomic(os.path.join(folder, name + ".sha"), b"".join(add_sha))
        write_atomic(os.path.join(folder, name + ".bits"), b"".join(add_bits))
        segs.append({"name": name, "rows": len(add_sha)})
        times = np.concatenate([times, np.array(add_times, np.int32)])
        seatbits = np.concatenate([seatbits, np.array(add_seats, np.uint64)])
        rows += len(add_sha)
    if len(segs) > MERGE_OVER:
        segs = merge_segments(folder, segs, rows)
    k = 1 + int(meta["times"].split("-")[1].split(".")[0])
    tname = "times-%05d.i4" % k
    write_atomic(os.path.join(folder, tname), times.astype(np.int32).tobytes())
    sname = "seats-%05d.u8" % k
    write_atomic(os.path.join(folder, sname), seatbits.astype(np.uint64).tobytes())
    old_times = meta["times"]
    meta.update(rows=rows, segments=segs, times=tname, seats=names, seat_file=sname, chunk_watermark=mark,
                built_at=dt.datetime.now(dt.timezone.utc).isoformat())
    write_atomic(os.path.join(folder, ctxsig.MANIFEST), json.dumps(meta, indent=1).encode())
    try:
        os.remove(os.path.join(folder, old_times))          # still mapped by a server: removed on a later run
    except OSError:
        pass
    del known, shas                                          # this run's own maps of the segments: let go before removing
    named = {s["name"] for s in segs}
    for leftover in os.listdir(folder):
        if ((leftover.startswith("times-") and leftover != tname and leftover.endswith(".i4"))
                or (leftover.startswith("seats-") and leftover != sname and leftover.endswith(".u8"))
                or (leftover.startswith("seg-") and leftover.endswith((".sha", ".bits"))
                    and leftover.rsplit(".", 1)[0] not in named)):
            try:
                os.remove(os.path.join(folder, leftover))
            except OSError:
                pass
    say("manifest: %d texts in %d segments, times %s, watermark %d, %.0f s" % (rows, len(segs), tname, mark, time.time() - t0))
    return meta


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True, help="MESHY_CTX_SIG_DIR")
    ap.add_argument("--seed-from", help="a full pass's data folder, used only when there is no manifest yet")
    ap.add_argument("--seed-tag", default="full")
    ap.add_argument("--max-chunks", type=int, help="stop after so many chunks (a trial)")
    a = ap.parse_args(argv)
    run(a.out, a.seed_from, a.seed_tag, a.max_chunks)
    return 0


if __name__ == "__main__":
    sys.exit(main())
