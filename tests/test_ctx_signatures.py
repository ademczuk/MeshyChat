"""apps/meshsem/ctxsig.py and its builder tools/ctxsig/build_signatures.py, and the signature path in
apps/meshsem/ctxindex.py (goal item 2 of 18 Dec 2026, oxxxxxx's decision A). No database: scripted cursors.

Run:  pytest tests/test_ctx_signatures.py -q -p no:cacheprovider
"""
from __future__ import annotations

import datetime as _dt
import importlib.util
import json
import os
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from apps.meshsem import ctxindex, ctxsearch, ctxsig  # noqa: E402

_spec = importlib.util.spec_from_file_location("ctxsig_build", ROOT / "tools" / "ctxsig" / "build_signatures.py")
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)

DIMS = 768
UTC = _dt.timezone.utc


def _vecs(n, seed=7):
    v = np.random.default_rng(seed).standard_normal((n, DIMS)).astype(np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def _sha(i: int) -> bytes:
    return i.to_bytes(32, "big")


def _write_index(folder: Path, vecs: np.ndarray, *, split=None, times=None, space=build.SPACE,
                 namespace=build.NAMESPACE, seats=None, seat_names=(), watermark=0) -> None:
    """A signature folder as the builder leaves it: segments of codes and digests, a times file, the manifest, and
    with `seats` (one uint64 per text) the seats file and its names."""
    folder.mkdir(parents=True, exist_ok=True)
    cuts = [0] + list(split or []) + [len(vecs)]
    segs = []
    for n, (a, b) in enumerate(zip(cuts, cuts[1:])):
        name = "seg-%05d" % n
        (folder / (name + ".bits")).write_bytes(ctxsig.code_of(vecs[a:b]).tobytes())
        (folder / (name + ".sha")).write_bytes(b"".join(_sha(i) for i in range(a, b)))
        segs.append({"name": name, "rows": b - a})
    t = np.zeros(len(vecs), np.int32) if times is None else np.asarray(times, np.int32)
    (folder / "times-00000.i4").write_bytes(t.tobytes())
    meta = {"version": 1, "space": space, "namespace": namespace, "rows": len(vecs), "segments": segs,
            "times": "times-00000.i4", "chunk_watermark": watermark}
    if seats is not None:
        (folder / "seats-00000.u8").write_bytes(np.asarray(seats, np.uint64).tobytes())
        meta.update(seats=list(seat_names), seat_file="seats-00000.u8")
    (folder / ctxsig.MANIFEST).write_text(json.dumps(meta), encoding="utf-8")


class _Space:
    name, dims = build.SPACE, DIMS


@pytest.fixture
def sigdir(tmp_path, monkeypatch):
    monkeypatch.setenv("MESHY_CTX_SIG_DIR", str(tmp_path / "sig"))
    ctxsig._indexes.clear()
    yield tmp_path / "sig"
    ctxsig._indexes.clear()


def _folder(sigdir):
    return Path(ctxsig.space_dir(str(sigdir), build.SPACE))


# ------------------------------------------------------------------ the codes and the scan

def test_the_query_bits_and_the_codes_agree_with_a_plain_count_of_differing_signs():
    v, q = _vecs(50), _vecs(1, seed=9)[0]
    want = ((v > 0) != (q > 0)).sum(axis=1)
    got = np.bitwise_count(np.frombuffer(ctxsig.code_of(v).tobytes(), np.uint64).reshape(50, 12)
                           ^ ctxsig.query_bits(q)).sum(axis=1)
    assert (got == want).all()


def test_the_scan_returns_the_nearest_texts_across_segments_and_steps(sigdir, monkeypatch):
    v = _vecs(1000)
    _write_index(_folder(sigdir), v, split=[300, 301, 700])               # a one-row segment too
    monkeypatch.setattr(ctxsig, "SCAN_ROWS", 64)                          # many steps, the best kept between them
    q = _vecs(1, seed=11)[0]
    idx = ctxsig.index_for(_Space, build.NAMESPACE)
    got = idx.nearest(q, 25)
    dist = ((v > 0) != (q > 0)).sum(axis=1)
    order = np.lexsort((np.arange(1000), dist))[:25]                      # distance, then position: ties are stable
    assert got == [(_sha(int(i)).hex(), int(dist[i])) for i in order]


def test_since_leaves_out_texts_whose_newest_chunk_is_older_or_not_known(sigdir):
    v = _vecs(200)
    times = np.full(200, 1000, np.int32)
    times[:50] = 5000
    times[50:60] = 0                                                      # not known yet
    _write_index(_folder(sigdir), v, times=times)
    idx = ctxsig.index_for(_Space, build.NAMESPACE)
    got = idx.nearest(_vecs(1, seed=3)[0], 200, since_minute=4000)
    assert sorted(int(h, 16) for h, _ in got) == list(range(50))
    assert len(idx.nearest(_vecs(1, seed=3)[0], 500)) == 200, "no since: every text"


def test_the_off_file_a_foreign_manifest_or_a_broken_one_means_no_index(sigdir, caplog):
    folder = _folder(sigdir)
    assert ctxsig.index_for(_Space, build.NAMESPACE) is None, "no folder: no index, no error"
    _write_index(folder, _vecs(10))
    assert ctxsig.index_for(_Space, build.NAMESPACE) is not None
    (folder / ctxsig.OFF_FLAG).write_text("off", encoding="utf-8")
    assert ctxsig.index_for(_Space, build.NAMESPACE) is None, "the switch, read per request"
    os.remove(folder / ctxsig.OFF_FLAG)
    assert ctxsig.index_for(_Space, "shared/other") is None, "another namespace's codes are not used"
    m = json.loads((folder / ctxsig.MANIFEST).read_text(encoding="utf-8"))
    m["rows"] = 11
    (folder / ctxsig.MANIFEST).write_text(json.dumps(m), encoding="utf-8")
    ctxsig._indexes.clear()
    assert ctxsig.index_for(_Space, build.NAMESPACE) is None
    assert "no usable signature index" in caplog.text


def test_unset_dir_means_the_arm_does_not_exist(monkeypatch):
    monkeypatch.delenv("MESHY_CTX_SIG_DIR", raising=False)
    assert ctxsig.enabled_dir() is None and ctxsig.index_for(_Space, build.NAMESPACE) is None


def test_a_new_manifest_is_picked_up_without_a_restart(sigdir):
    """As the builder does it: a new segment under a new name, then the manifest replaced. The mapped files are never
    written again (on Windows a mapped file cannot be)."""
    folder = _folder(sigdir)
    _write_index(folder, _vecs(10))
    assert ctxsig.index_for(_Space, build.NAMESPACE).rows == 10
    extra = _vecs(2, seed=3)
    (folder / "seg-00001.bits").write_bytes(ctxsig.code_of(extra).tobytes())
    (folder / "seg-00001.sha").write_bytes(_sha(10) + _sha(11))
    (folder / "times-00001.i4").write_bytes(np.zeros(12, np.int32).tobytes())
    m = json.loads((folder / ctxsig.MANIFEST).read_text(encoding="utf-8"))
    m.update(rows=12, segments=m["segments"] + [{"name": "seg-00001", "rows": 2}], times="times-00001.i4")
    (folder / "manifest.json.tmp").write_text(json.dumps(m), encoding="utf-8")
    os.replace(folder / "manifest.json.tmp", folder / ctxsig.MANIFEST)
    st = (folder / ctxsig.MANIFEST).stat()
    os.utime(folder / ctxsig.MANIFEST, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    held = ctxsig.index_for(_Space, build.NAMESPACE)              # what a search in flight holds: the old manifest
    m.update(chunk_watermark=77)
    (folder / "manifest.json.tmp").write_text(json.dumps(m), encoding="utf-8")
    os.replace(folder / "manifest.json.tmp", folder / ctxsig.MANIFEST)
    os.utime(folder / ctxsig.MANIFEST, ns=(st.st_atime_ns, st.st_mtime_ns + 2 * 10**9))
    idx = ctxsig.index_for(_Space, build.NAMESPACE)
    assert idx.rows == 12 and idx.nearest(extra[0], 1)[0][0] == _sha(10).hex() and idx.watermark == 77
    assert idx is not held and (held.rows, held.watermark) == (12, 0), (
        "a search that holds the earlier index keeps its segments AND its watermark: never the new watermark with the old scan")
    assert ctxsig.index_for(_Space, build.NAMESPACE) is idx, "no new object while the manifest is unchanged"


# ------------------------------------------------------------------ the builder (scripted database)

class _Conn:
    """Answers the builder's two statements from lists: chunks (id, text_sha256, time_last) and vectors."""

    def __init__(self, chunks, vectors):
        self.chunks, self.vectors, self.calls = chunks, vectors, []

    def execute(self, sql, params):
        self.calls.append(sql.split()[1])
        if "FROM mesh_ctx_chunks" in sql:
            mark, _space, _ns, limit = params
            rows = [c for c in self.chunks if c["id"] > mark][:limit]
        else:
            want = set(params[1])
            rows = [r for r in self.vectors if r["text_sha256"] in want]
        return _Res(rows)

    def rollback(self):
        pass


class _Res:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return list(self.rows)


def _pass_dir(tmp_path, vecs):
    d = tmp_path / "pass"
    d.mkdir()
    (d / "full.sha").write_bytes(b"".join(_sha(i) for i in range(len(vecs))))
    (d / "full.bits").write_bytes(ctxsig.code_of(vecs).tobytes())
    (d / "full.state.json").write_text(json.dumps({"rows": len(vecs)}), encoding="utf-8")
    return d


def _t(minute):
    return _dt.datetime.fromtimestamp(minute * 60, UTC)


def test_the_builder_seeds_from_a_full_pass_then_moves_times_up_and_adds_new_texts(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "wait_for_room", lambda check_livez=True: 0.0)
    monkeypatch.setattr(build, "PAUSE_S", 0.0)
    monkeypatch.setattr(build, "CHUNK_BATCH", 3)
    v = _vecs(6)
    new_vec = _vecs(1, seed=99)[0]
    chunks = [{"id": i + 1, "text_sha256": _sha(i % 6).hex(), "time_last": _t(100 + i), "seat": "a"} for i in range(8)]
    chunks.append({"id": 9, "text_sha256": _sha(0).hex(), "time_last": _t(50), "seat": "b"})   # later id, older turn
    chunks.append({"id": 20, "text_sha256": _sha(500).hex(), "time_last": _t(900), "seat": "b"})
    chunks.append({"id": 19, "text_sha256": _sha(500).hex(), "time_last": _t(800), "seat": "c"})
    chunks.sort(key=lambda c: c["id"])
    vectors = [{"text_sha256": _sha(500).hex(), "dim": DIMS, "vector": new_vec.astype("<f4").tobytes()}]
    out = tmp_path / "sig"
    meta = build.run(str(out), str(_pass_dir(tmp_path, v)), "full", None, conn=_Conn(chunks, vectors), check_livez=False)
    folder = Path(ctxsig.space_dir(str(out), build.SPACE))
    assert meta["rows"] == 7 and [s["rows"] for s in meta["segments"]] == [6, 1] and meta["chunk_watermark"] == 20
    times = np.fromfile(folder / meta["times"], np.int32)
    assert list(times) == [106, 107, 102, 103, 104, 105, 900], "the newest chunk of each text, and the new text's"
    assert (folder / "seg-00001.bits").read_bytes() == ctxsig.code_of(new_vec[None, :]).tobytes()
    assert not (folder / "times-00000.i4").exists(), "the old times file is removed once nothing maps it"
    assert meta["seats"] == ["a", "b", "c"] and not (folder / "seats-00000.u8").exists()
    seats = np.fromfile(folder / meta["seat_file"], np.uint64)
    assert list(seats) == [3, 1, 1, 1, 1, 1, 6], "text 0: seats a and b; the new text: b and c, both of its chunks"
    chunks.append({"id": 21, "text_sha256": _sha(2).hex(), "time_last": _t(5000), "seat": "c"})
    conn = _Conn(chunks, vectors)
    meta = build.run(str(out), None, "full", None, conn=conn, check_livez=False)
    times = np.fromfile(folder / meta["times"], np.int32)
    assert meta["rows"] == 7 and times[2] == 5000 and meta["chunk_watermark"] == 21, "only chunks past the watermark"
    assert list(np.fromfile(folder / meta["seat_file"], np.uint64)) == [3, 1, 5, 1, 1, 1, 6], "a bit is added, none lost"
    assert conn.calls == ["id,", "id,"], "two chunk reads (one batch, one empty), no vector read: nothing new"


def test_a_seed_whose_files_do_not_match_its_row_count_is_refused(tmp_path):
    d = _pass_dir(tmp_path, _vecs(4))
    (d / "full.state.json").write_text(json.dumps({"rows": 5}), encoding="utf-8")
    with pytest.raises(SystemExit):
        build.run(str(tmp_path / "sig"), str(d), "full", None, conn=_Conn([], []), check_livez=False)


def test_a_vector_of_the_wrong_size_or_not_finite_gets_no_code(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "wait_for_room", lambda check_livez=True: 0.0)
    monkeypatch.setattr(build, "PAUSE_S", 0.0)
    v = _vecs(2)
    bad = np.full(DIMS, np.nan, np.float32)
    chunks = [{"id": 1, "text_sha256": _sha(7).hex(), "time_last": _t(1), "seat": "a"},
              {"id": 2, "text_sha256": _sha(8).hex(), "time_last": _t(1), "seat": "a"}]
    vectors = [{"text_sha256": _sha(7).hex(), "dim": DIMS, "vector": bad.tobytes()},
               {"text_sha256": _sha(8).hex(), "dim": 4, "vector": b"\0" * 16}]
    meta = build.run(str(tmp_path / "sig"), str(_pass_dir(tmp_path, v)), "full", None, conn=_Conn(chunks, vectors),
                     check_livez=False)
    assert meta["rows"] == 2 and len(meta["segments"]) == 1


# ------------------------------------------------------------------ the signature path in ctxindex

class _Cur:
    """Answers _signature_search's two reads: vectors by digest, then chunks by digest (all filters taken as met)."""

    def __init__(self, vectors: dict, chunks: list, tail=()):
        self.vectors, self.chunks, self.statements, self.last = vectors, chunks, [], None
        self.tail = list(tail)                 # (chunk id, digest): the chunks written after the builder's watermark

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if "ORDER BY c.id DESC" in sql:
            mark, limit = params[-2], params[-1]
            rows = sorted((t for t in self.tail if t[0] > mark), reverse=True)[:limit]
            self.last = [{"text_sha256": d} for _i, d in rows]
        elif "FROM mesh_ctx_vectors" in sql:
            want = set(params[1])
            self.last = [{"text_sha256": d, "dim": DIMS, "vector": v.astype("<f4").tobytes()}
                         for d, v in self.vectors.items() if d in want]
        else:
            want, cap = set(params[0]), params[-1]
            assert params[-2] == ctxindex.SIG_SAME_TEXT_READ, "the per-text read cap is sent, before the kept cap"
            rows, per = [], {}
            for c in sorted(self.chunks, key=lambda c: (c["time_last"], c["id"]), reverse=True):
                if c["text_sha256"] in want and per.get(c["text_sha256"], 0) < cap:
                    per[c["text_sha256"]] = per.get(c["text_sha256"], 0) + 1
                    rows.append(c)
            self.last = rows

    def fetchall(self):
        return list(self.last)


def _chunk(i, sha_hex, minute):
    return {"id": i, "src_id": "00000000-0000-0000-0000-000000000000", "seat": "s", "src": "x", "gen": 1, "batch": 1,
            "project": None, "first_ord": i, "last_ord": i, "char_start": 0, "char_end": 10,
            "time_first": _t(minute), "time_last": _t(minute), "text_sha256": sha_hex}


def test_the_signature_path_scores_exactly_and_caps_chunks_per_text(sigdir, monkeypatch):
    v = _vecs(300)
    _write_index(_folder(sigdir), v, times=np.full(300, 100, np.int32))
    q = v[0]                                              # text 0 (eleven chunks) is the best match: the cap must bind
    monkeypatch.setattr(ctxsig, "RESCORE_N", 40)
    vectors = {_sha(i).hex(): v[i] for i in range(300)}
    chunks = [_chunk(n, _sha(i).hex(), 100 + n) for n, i in enumerate(list(range(300)) * 2)]   # two chunks per text
    chunks += [_chunk(1000 + n, _sha(0).hex(), 50) for n in range(9)]                         # text 0: eleven chunks
    cur = _Cur(vectors, chunks)
    f = ctxindex.Filters(namespace=build.NAMESPACE)
    hits, cov = ctxindex._signature_search(cur, _Space, build.NAMESPACE, q, f, subset=99_999, cap=10**9, k=30,
                                           deadline=None)
    exact = v @ q
    dist = ((v > 0) != (q > 0)).sum(axis=1)
    near = set(np.lexsort((np.arange(300), dist))[:40].tolist())
    best = sorted(near, key=lambda i: -exact[i])
    assert [int(h.chunk_id) for h in hits][:2] and {int(hits[0].score * 1e6)} == {int(exact[best[0]] * 1e6)}
    assert all(abs(h.score - exact[int(chunks_by_id(chunks)[h.chunk_id]["text_sha256"], 16)]) < 1e-5 for h in hits)
    per_text = {}
    for h in hits:
        per_text.setdefault(chunks_by_id(chunks)[h.chunk_id]["text_sha256"], 0)
        per_text[chunks_by_id(chunks)[h.chunk_id]["text_sha256"]] += 1
    assert max(per_text.values()) <= ctxsig.SAME_TEXT_MAX
    assert cov.path == "signatures" and cov.scored == 40 and "the nearest 40 scored exactly" in cov.approximate
    assert cov.as_dict()["approximate"].startswith("768-bit codes over 300 texts")
    assert [s for s, _ in cur.statements if "same_rank" in s][0].count("same_rank") == 2
    assert cov.truncated is False and "and 0 newer than the codes" in cov.approximate


def chunks_by_id(chunks):
    return {c["id"]: c for c in chunks}


@pytest.mark.parametrize("f", [ctxindex.Filters(namespace=build.NAMESPACE, seat="s"),
                               ctxindex.Filters(namespace=build.NAMESPACE, seat="unmet"),
                               ctxindex.Filters(namespace=build.NAMESPACE, src="x"),
                               ctxindex.Filters(namespace=build.NAMESPACE, project="p"),
                               ctxindex.Filters(namespace=build.NAMESPACE, until=_t(10))],
                         ids=["seat-no-seats-file", "seat-not-met", "src", "project", "until"])
def test_a_src_project_or_until_filter_or_a_seat_the_codes_cannot_answer_keeps_the_old_path(sigdir, f, request):
    if request.node.callspec.id == "seat-not-met":
        _write_index(_folder(sigdir), _vecs(10), seats=np.ones(10, np.uint64), seat_names=["s"])
    else:
        _write_index(_folder(sigdir), _vecs(10))
    cur = _Cur({}, [])
    assert ctxindex._signature_search(cur, _Space, build.NAMESPACE, _vecs(1)[0], f, subset=99_999, cap=10, k=5,
                                      deadline=None) is None
    assert cur.statements == []


def test_since_without_a_times_file_keeps_the_old_path(sigdir):
    folder = _folder(sigdir)
    _write_index(folder, _vecs(10))
    m = json.loads((folder / ctxsig.MANIFEST).read_text(encoding="utf-8"))
    m["times"] = None
    (folder / ctxsig.MANIFEST).write_text(json.dumps(m), encoding="utf-8")
    f = ctxindex.Filters(namespace=build.NAMESPACE, since=_t(1))
    assert ctxindex._signature_search(_Cur({}, []), _Space, build.NAMESPACE, _vecs(1)[0], f, subset=99_999, cap=10,
                                      k=5, deadline=None) is None


def test_the_deadline_is_checked_in_the_scan_and_before_every_read(sigdir, monkeypatch):
    _write_index(_folder(sigdir), _vecs(50))
    f = ctxindex.Filters(namespace=build.NAMESPACE)
    cur = _Cur({}, [])
    with pytest.raises(ctxindex.Deadline) as exc:
        ctxindex._signature_search(cur, _Space, build.NAMESPACE, _vecs(1)[0], f, subset=99_999, cap=10, k=5,
                                   deadline=0.0)
    assert "signature scan" in str(exc.value) and cur.statements == []


def test_with_the_switch_off_the_search_core_takes_the_shard_path(sigdir, monkeypatch):
    """Past EXACT_MAX the core asks the signature path first; switched off, it goes on to the shard plan as before."""
    folder = _folder(sigdir)
    _write_index(folder, _vecs(20))
    (folder / ctxsig.OFF_FLAG).write_text("off", encoding="utf-8")

    class _Planned(Exception):
        pass

    def plan(*a, **kw):
        raise _Planned()

    monkeypatch.setattr(ctxindex, "_shard_plan_with_stamp", plan)
    monkeypatch.setattr(ctxindex, "EXACT_MAX", 0)

    limits = []

    class _CountCur:
        def __init__(self):
            self.n = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            self.n += 1
            limits.append(params[-1])

        def fetchone(self):
            return {"n": 5}

    class _ConnStub:
        def cursor(self, row_factory=None):
            return _CountCur()

    full = ctxindex._subset_cap()
    with pytest.raises(_Planned):
        ctxindex._search_core(_ConnStub(), _Space, build.NAMESPACE, _vecs(1)[0], ctxindex.Filters(), k=5)
    assert limits == [full], "switched off: one count, to the sharded path's own cap"
    os.remove(folder / ctxsig.OFF_FLAG)
    del limits[:]
    seen = {}

    def answered(*a, **kw):
        seen.update(kw)
        return [], ctxindex.Coverage("signatures", 5, 0, False)

    monkeypatch.setattr(ctxindex, "_signature_search", answered)
    hits, cov, exact = ctxindex._search_core(_ConnStub(), _Space, build.NAMESPACE, _vecs(1)[0], ctxindex.Filters(), k=5)
    assert cov.path == "signatures" and exact is None
    assert limits == [1] and seen["cap"] == 1, "ready: the count stops one past EXACT_MAX (0 in this test)"
    del limits[:]
    monkeypatch.setattr(ctxindex, "_signature_search", lambda *a, **kw: None)
    with pytest.raises(_Planned):
        ctxindex._search_core(_ConnStub(), _Space, build.NAMESPACE, _vecs(1)[0], ctxindex.Filters(), k=5)
    assert limits == [1, full], "the signature path declined: the full count is made before the shard plan"
    del limits[:]
    with pytest.raises(_Planned):
        ctxindex._search_core(_ConnStub(), _Space, build.NAMESPACE, _vecs(1)[0], ctxindex.Filters(src="x"), k=5)
    assert limits == [full], "a filter the signature path never takes: the full count at once"


# ------------------------------------------------------------------ seats in the scan, and what is newer than the codes

def test_a_seat_bit_leaves_out_texts_no_chunk_of_the_seat_holds_and_combines_with_since(sigdir):
    v = _vecs(120)
    seats = np.zeros(120, np.uint64)
    seats[:40] = 1                                                        # seat a
    seats[30:80] |= 2                                                     # seat b (30..39: both)
    times = np.full(120, 1000, np.int32)
    times[35:60] = 5000
    _write_index(_folder(sigdir), v, times=times, seats=seats, seat_names=["a", "b"])
    idx = ctxsig.index_for(_Space, build.NAMESPACE)
    q = _vecs(1, seed=3)[0]
    assert idx.seat_bit("a") == 1 and idx.seat_bit("b") == 2 and idx.seat_bit("c") is None
    assert sorted(int(h, 16) for h, _ in idx.nearest(q, 500, seat_bit=2)) == list(range(30, 80))
    assert sorted(int(h, 16) for h, _ in idx.nearest(q, 500, seat_bit=1, since_minute=4000)) == list(range(35, 40))
    assert len(idx.nearest(q, 500)) == 120


def test_a_manifest_with_more_seats_than_bits_is_no_index(sigdir, caplog):
    _write_index(_folder(sigdir), _vecs(4), seats=np.ones(4, np.uint64), seat_names=["s%d" % i for i in range(65)])
    assert ctxsig.index_for(_Space, build.NAMESPACE) is None and "more than 64 seats" in caplog.text


def test_a_seat_search_scans_only_that_seat_and_filters_its_chunks(sigdir, monkeypatch):
    v = _vecs(60)
    seats = np.where(np.arange(60) % 2 == 0, 1, 2).astype(np.uint64)      # even texts: seat a; odd: seat b
    _write_index(_folder(sigdir), v, times=np.full(60, 100, np.int32), seats=seats, seat_names=["a", "b"])
    monkeypatch.setattr(ctxsig, "RESCORE_N", 10)
    cur = _Cur({_sha(i).hex(): v[i] for i in range(60)}, [_chunk(i, _sha(i).hex(), 100) for i in range(60)])
    f = ctxindex.Filters(namespace=build.NAMESPACE, seat="b")
    hits, cov = ctxindex._signature_search(cur, _Space, build.NAMESPACE, v[1], f, subset=99_999, cap=10**9, k=50,
                                           deadline=None)
    assert hits and all(h.chunk_id % 2 == 1 for h in hits) and hits[0].chunk_id == 1 and cov.scored == 10
    chunk_sql, chunk_args = [(s, p) for s, p in cur.statements if "same_rank" in s][0]
    assert "c.seat = %s" in chunk_sql and "b" in chunk_args, "the request's own filter still decides each chunk"
    assert "c.text_sha256 = d.sha LIMIT %s" in chunk_sql, "one capped probe per text, inside the filters"


def test_texts_newer_than_the_codes_are_scored_too_and_too_many_of_them_says_truncated(sigdir, monkeypatch):
    v = _vecs(50)
    _write_index(_folder(sigdir), v[:40], times=np.full(40, 100, np.int32), watermark=500)
    monkeypatch.setattr(ctxsig, "RESCORE_N", 5)
    vectors = {_sha(i).hex(): v[i] for i in range(50)}                    # 40..49 have a vector and no code yet
    chunks = [_chunk(i, _sha(i).hex(), 100) for i in range(40)] + [_chunk(600 + i, _sha(i).hex(), 200) for i in range(40, 50)]
    tail = [(600 + i, _sha(i).hex()) for i in range(40, 50)] + [(400, _sha(3).hex())]   # 400: before the watermark
    f = ctxindex.Filters(namespace=build.NAMESPACE)
    cur = _Cur(vectors, chunks, tail)
    hits, cov = ctxindex._signature_search(cur, _Space, build.NAMESPACE, v[45], f, subset=99_999, cap=10**9, k=5,
                                           deadline=None)
    assert hits[0].chunk_id == 645 and abs(hits[0].score - 1.0) < 1e-5, "a text with no code yet is the best hit"
    assert cov.scored == 15 and cov.truncated is False and "and 10 newer than the codes" in cov.approximate
    tail_sql, tail_args = cur.statements[0]
    assert "c.id > %s ORDER BY c.id DESC" in tail_sql and tail_args[-2:] == [500, ctxindex.SIG_TAIL_MAX + 1]
    assert "c.current" in tail_sql, "the tail is read under the request's filters, newest indexed gen only"
    monkeypatch.setattr(ctxindex, "SIG_TAIL_MAX", 4)
    cur = _Cur(vectors, chunks, tail)
    hits, cov = ctxindex._signature_search(cur, _Space, build.NAMESPACE, v[41], f, subset=99_999, cap=10**9, k=5,
                                           deadline=None)
    assert cov.truncated is True and "and 4 newer than the codes" in cov.approximate
    assert hits[0].chunk_id != 641, "only the newest SIG_TAIL_MAX rows past the watermark are read: 646..649"


def test_the_builder_refuses_a_65th_seat_and_a_manifest_read_without_seats(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "wait_for_room", lambda check_livez=True: 0.0)
    monkeypatch.setattr(build, "PAUSE_S", 0.0)
    v = _vecs(2)
    chunks = [{"id": i + 1, "text_sha256": _sha(i % 2).hex(), "time_last": _t(1), "seat": "s%02d" % i} for i in range(65)]
    with pytest.raises(SystemExit) as exc:
        build.run(str(tmp_path / "sig"), str(_pass_dir(tmp_path, v)), "full", None, conn=_Conn(chunks, []), check_livez=False)
    assert "more than 64 seats" in str(exc.value)
    folder = Path(ctxsig.space_dir(str(tmp_path / "old"), build.SPACE))
    _write_index(folder, v, watermark=7)                                   # as a builder before the seats file left it
    with pytest.raises(SystemExit) as exc:
        build.run(str(tmp_path / "old"), None, "full", None, conn=_Conn([], []), check_livez=False)
    assert "built without seats" in str(exc.value)


# ------------------------------------------------------------------ the read of #765 (a Claude reader's tests, taken in)

def _builder_run_adds_text_45(folder, v):
    """What build_signatures.run leaves after it read chunk 650 (text 45): seg-00001 with text 45's code, new times and
    seats files under new names, then manifest.json replaced, with the watermark moved to 700."""
    (folder / "seg-00001.bits").write_bytes(ctxsig.code_of(v[45:46]).tobytes())
    (folder / "seg-00001.sha").write_bytes(_sha(45))
    (folder / "times-00001.i4").write_bytes(np.full(41, 100, np.int32).tobytes())
    m = json.loads((folder / ctxsig.MANIFEST).read_text(encoding="utf-8"))
    m.update(rows=41, segments=m["segments"] + [{"name": "seg-00001", "rows": 1}], times="times-00001.i4",
             chunk_watermark=700)
    tmp = folder / "manifest.json.tmp"
    tmp.write_text(json.dumps(m), encoding="utf-8")
    tmp.replace(folder / ctxsig.MANIFEST)


def _setup(sigdir, monkeypatch):
    v = _vecs(50)
    folder = _folder(sigdir)
    _write_index(folder, v[:40], times=np.full(40, 100, np.int32), watermark=500)
    monkeypatch.setattr(ctxsig, "RESCORE_N", 5)
    vectors = {_sha(i).hex(): v[i] for i in range(50)}
    chunks = [_chunk(i, _sha(i).hex(), 100) for i in range(40)] + [_chunk(650, _sha(45).hex(), 200)]
    tail = [(650, _sha(45).hex())]                     # chunk 650: after the old watermark (500), before the new (700)
    return v, folder, _Cur(vectors, chunks, tail)


def test_control_no_swap_during_the_scan_finds_the_new_text_either_way(sigdir, monkeypatch):
    v, folder, cur = _setup(sigdir, monkeypatch)
    f = ctxindex.Filters(namespace=build.NAMESPACE)
    hits, cov = ctxindex._signature_search(cur, _Space, build.NAMESPACE, v[45], f, subset=99_999, cap=10**9, k=5,
                                           deadline=None)
    assert hits[0].chunk_id == 650, "before the build: chunk 650 is past watermark 500, read by the tail"
    _builder_run_adds_text_45(folder, v)
    cur = _Cur(cur.vectors, cur.chunks, cur.tail)
    hits, cov = ctxindex._signature_search(cur, _Space, build.NAMESPACE, v[45], f, subset=99_999, cap=10**9, k=5,
                                           deadline=None)
    assert hits[0].chunk_id == 650, "after the build: text 45 has a code and is scanned"


def test_a_manifest_swap_by_another_request_during_the_scan_must_not_drop_the_new_text(sigdir, monkeypatch):
    v, folder, cur = _setup(sigdir, monkeypatch)
    real = ctxindex.check_deadline
    swapped = []

    def check(deadline, what):
        # The first scan step: meanwhile the builder finishes and ANOTHER request (another thread) reloads the shared
        # index, exactly as ctxsig.index_for does on every request.
        if what.startswith("signature scan") and not swapped:
            _builder_run_adds_text_45(folder, v)
            assert ctxsig.index_for(_Space, build.NAMESPACE).watermark == 700
            swapped.append(True)
        return real(deadline, what)

    monkeypatch.setattr(ctxindex, "check_deadline", check)
    f = ctxindex.Filters(namespace=build.NAMESPACE)
    hits, cov = ctxindex._signature_search(cur, _Space, build.NAMESPACE, v[45], f, subset=99_999, cap=10**9, k=5,
                                           deadline=None)
    tail_args = [p for s, p in cur.statements if "ORDER BY c.id DESC" in s][0]
    assert swapped
    assert hits and hits[0].chunk_id == 650, (
        "text 45 (chunk 650) was dropped: the scan used the old segments, the tail read used watermark %r; "
        "truncated=%r; hits=%r" % (tail_args[-2], cov.truncated, [h.chunk_id for h in hits]))


def test_unset_variable_gives_main_s_count_statement_then_the_shard_plan(sigdir, monkeypatch):
    """A whole, valid index on disk, but MESHY_CTX_SIG_DIR unset: one count with main's exact statement and cap, then
    the shard plan; no other statement, no file read."""
    _write_index(_folder(sigdir), _vecs(20))
    monkeypatch.delenv("MESHY_CTX_SIG_DIR")
    monkeypatch.setattr(ctxindex, "EXACT_MAX", 0)
    seen = []

    class _Planned(Exception):
        pass

    def plan(*a, **kw):
        raise _Planned()

    monkeypatch.setattr(ctxindex, "_shard_plan_with_stamp", plan)
    monkeypatch.setattr(ctxsig.SigIndex, "load", lambda self: (_ for _ in ()).throw(AssertionError("a file was read")))

    class _C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            seen.append((sql, list(params)))

        def fetchone(self):
            return {"n": 5}

    class _Conn:
        def cursor(self, row_factory=None):
            return _C()

    f = ctxindex.Filters(namespace=build.NAMESPACE)
    where, args = f.sql_latest(_Space)
    main_sql = f"SELECT count(*) AS n FROM (SELECT 1 FROM mesh_ctx_chunks c WHERE {where} LIMIT %s) s"   # main fc265eea
    with pytest.raises(_Planned):
        ctxindex._search_core(_Conn(), _Space, build.NAMESPACE, _vecs(1)[0], ctxindex.Filters(), k=5)
    assert seen == [(main_sql, [*args, ctxindex._subset_cap()])]


# ------------------------------------------------------------------ the rest of the #765 round

def test_off_in_the_root_folder_switches_every_space_off(sigdir):
    folder = _folder(sigdir)
    _write_index(folder, _vecs(10))
    assert ctxsig.index_for(_Space, build.NAMESPACE) is not None
    (sigdir / ctxsig.OFF_FLAG).write_text("off", encoding="utf-8")            # MESHY_CTX_SIG_DIR/off
    assert ctxsig.index_for(_Space, build.NAMESPACE) is None
    os.remove(sigdir / ctxsig.OFF_FLAG)
    assert ctxsig.index_for(_Space, build.NAMESPACE) is not None, "and back, with no restart"


def test_what_a_seats_list_that_is_a_text_or_an_object_did_before_it_was_refused(sigdir):
    """Why load() refuses them: read by position, a text gives a bit to every PART of a name, and an object raises in
    the search itself, past index_for's promise. Shown on the reader's own method, with no manifest check in the way."""
    # "roe1" is a made-up seat name that holds the probe "oe" at its second place: read as a text, it gives "oe" the second bit.
    _write_index(_folder(sigdir), _vecs(4), seats=np.ones(4, np.uint64), seat_names=["roe1"])
    idx = ctxsig.index_for(_Space, build.NAMESPACE)
    assert idx.seat_bit("roe1") == 1 and idx.seat_bit("oe") is None
    idx.meta = dict(idx.meta, seats="roe1")
    assert idx.seat_bit("oe") == 2, "a part of the name got a bit of its own: another seat's texts"
    idx.meta = dict(idx.meta, seats={"roe1": 0})
    with pytest.raises(AttributeError):
        idx.seat_bit("roe1")


@pytest.mark.parametrize("seats", [None, []], ids=["null", "empty"])
def test_a_manifest_with_no_seats_named_still_loads(sigdir, seats):
    folder = _folder(sigdir)
    _write_index(folder, _vecs(10))
    m = json.loads((folder / ctxsig.MANIFEST).read_text(encoding="utf-8"))
    (folder / ctxsig.MANIFEST).write_text(json.dumps(dict(m, seats=seats)), encoding="utf-8")
    ctxsig._indexes.clear()
    idx = ctxsig.index_for(_Space, build.NAMESPACE)
    assert idx is not None and idx.rows == 10 and idx.seat_bit("kxxx") is None


def test_the_coverage_line_calls_a_signature_answer_approximate_never_complete():
    """The merge of main into #733: the one-line summary knew COMPLETE, TRUNCATED and PARTIAL, and the sign-code path's
    coverage (2,000 scored of a subset counted to 100,001, truncated false) came out as COMPLETE."""
    f = ctxindex.Filters(namespace=build.NAMESPACE)
    words = "768-bit codes over 9 texts; the nearest 2000 scored exactly, and 0 newer than the codes"
    sig = ctxindex.Coverage("signatures", 100_001, 2000, False, subset_at_least=True, approximate=words).as_dict()
    line = ctxsearch.coverage_line(False, sig, [], f)
    assert line == "APPROXIMATE: " + words + "." and "COMPLETE" not in line
    cut = dict(sig, truncated=True)
    assert ctxsearch.coverage_line(False, cut, [], f) == "APPROXIMATE: " + words + ". More chunks were newer than the codes than one search reads."
    assert ctxsearch.coverage_line(True, sig, ["lexical arm stopped"], f).startswith("PARTIAL: "), "a stopped arm still leads"
    exact = ctxindex.Coverage("exact", 10, 10, False).as_dict()
    assert ctxsearch.coverage_line(False, exact, [], f) == "COMPLETE: 10 of 10 chunks scored by vector."
    assert ctxsearch.coverage_line(False, dict(exact, scored=4, truncated=True), [], f).startswith("TRUNCATED: 4 of 10 ")
    assert exact["partial"] is False and exact["stopped"] is None and "approximate" not in exact


@pytest.mark.parametrize("change", [
    lambda m: [], lambda m: "manifest", lambda m: dict(m, chunk_watermark="700"), lambda m: dict(m, chunk_watermark=-1),
    lambda m: dict(m, chunk_watermark=True), lambda m: dict(m, rows="10"), lambda m: dict(m, segments={}),
    lambda m: dict(m, segments=[7]), lambda m: dict(m, segments=[{"name": "../seg-00000", "rows": 10}]),
    lambda m: dict(m, segments=[{"name": "seg-00000", "rows": "10"}]), lambda m: dict(m, times="../times-00000.i4"),
    lambda m: dict(m, seat_file=7), lambda m: dict(m, version=2),
    lambda m: dict(m, seats="roe1"), lambda m: dict(m, seats={"roe1": 0}), lambda m: dict(m, seats=["a", 7]),
    lambda m: dict(m, seats=["a", "b", "a"]),
], ids=["list", "string", "watermark-text", "watermark-negative", "watermark-bool", "rows-text", "segments-object",
        "segment-number", "segment-path", "segment-rows-text", "times-path", "seat-file-number", "version",
        "seats-text", "seats-object", "seat-name-number", "seat-twice"])
def test_index_for_never_raises_on_a_manifest_that_is_not_what_it_should_be(sigdir, caplog, change):
    folder = _folder(sigdir)
    _write_index(folder, _vecs(10))
    good = json.loads((folder / ctxsig.MANIFEST).read_text(encoding="utf-8"))
    (folder / ctxsig.MANIFEST).write_text(json.dumps(change(good)), encoding="utf-8")
    ctxsig._indexes.clear()
    assert ctxsig.index_for(_Space, build.NAMESPACE) is None and "no usable signature index" in caplog.text
    f = ctxindex.Filters(namespace=build.NAMESPACE)
    assert ctxindex._signature_search(_Cur({}, []), _Space, build.NAMESPACE, _vecs(1)[0], f, subset=99_999, cap=10, k=5,
                                      deadline=None) is None, "the search goes on to the sharded path"


def test_past_merge_over_the_builder_makes_one_segment_and_the_rows_keep_their_order(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "wait_for_room", lambda check_livez=True: 0.0)
    monkeypatch.setattr(build, "PAUSE_S", 0.0)
    monkeypatch.setattr(build, "MERGE_OVER", 3)
    v = _vecs(12)
    out = tmp_path / "sig"
    folder = Path(ctxsig.space_dir(str(out), build.SPACE))
    chunks, vectors = [], []
    meta = build.run(str(out), str(_pass_dir(tmp_path, v[:4])), "full", None, conn=_Conn([], []), check_livez=False)
    for n in range(4, 8):                                              # four runs, one new text each: segments 2..5
        chunks.append({"id": n, "text_sha256": _sha(n).hex(), "time_last": _t(100 + n), "seat": "a" if n % 2 else "b"})
        vectors.append({"text_sha256": _sha(n).hex(), "dim": DIMS, "vector": v[n].astype("<f4").tobytes()})
        meta = build.run(str(out), None, "full", None, conn=_Conn(chunks, vectors), check_livez=False)
    assert len(meta["segments"]) <= 3 and meta["rows"] == 8, "merged once it passed MERGE_OVER"
    ctxsig._indexes.clear()
    monkeypatch.setenv("MESHY_CTX_SIG_DIR", str(out))
    idx = ctxsig.index_for(_Space, build.NAMESPACE)
    assert [idx._sha_hex(i) for i in range(8)] == [_sha(i).hex() for i in range(8)], "row order is unchanged"
    for n in range(8):
        assert idx.nearest(v[n], 1)[0] == (_sha(n).hex(), 0), "every text still has its own code at its own row"
    assert list(np.fromfile(folder / meta["times"], np.int32))[4:] == [104, 105, 106, 107]
    assert meta["seats"] == ["b", "a"] and list(np.fromfile(folder / meta["seat_file"], np.uint64))[4:] == [1, 2, 1, 2]
    del idx
    ctxsig._indexes.clear()
    build.run(str(out), None, "full", None, conn=_Conn(chunks, vectors), check_livez=False)
    named = {s["name"] for s in json.loads((folder / ctxsig.MANIFEST).read_text(encoding="utf-8"))["segments"]}
    left = {p.name.rsplit(".", 1)[0] for p in folder.iterdir() if p.name.startswith("seg-")}
    assert left == named, "segment files no manifest names are removed by a later run"


def test_a_second_builder_in_the_same_folder_exits_at_once(tmp_path):
    out = tmp_path / "sig"
    folder = Path(ctxsig.space_dir(str(out), build.SPACE))
    folder.mkdir(parents=True)
    held = build.lock_folder(str(folder))
    try:
        with pytest.raises(SystemExit) as exc:
            build.run(str(out), str(_pass_dir(tmp_path, _vecs(2))), "full", None, conn=_Conn([], []), check_livez=False)
        assert "another build is running" in str(exc.value) and not (folder / ctxsig.MANIFEST).exists()
    finally:
        held.close()
    assert build.run(str(out), str(tmp_path / "pass"), "full", None, conn=_Conn([], []), check_livez=False)["rows"] == 2



# ------------------------------------------------------------------ the route's own k (19 Dec 2026)
# The path was accepted on a direct call of the core with k = 100. The search route calls the core with
# k = max(POOL, LEX_POOL) = 2,000, and no search went through the route before the deploy: on its first use there,
# 7 of 9 broad searches ran out of the vector arm's 15 s in the chunk reads. These tests are the missing ones.

def test_the_core_asks_the_signature_path_for_sig_k_when_that_is_fewer_than_k(sigdir, monkeypatch):
    _write_index(_folder(sigdir), _vecs(20))
    monkeypatch.setattr(ctxindex, "EXACT_MAX", 0)
    seen = []

    class _OneCount:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            pass

        def fetchone(self):
            return {"n": 5}

    class _C:
        def cursor(self, row_factory=None):
            return _OneCount()

    def answered(*a, **kw):
        seen.append(kw["k"])
        return [], ctxindex.Coverage("signatures", 5, 0, False)

    monkeypatch.setattr(ctxindex, "_signature_search", answered)
    for kw in ({"k": 2000, "sig_k": 300}, {"k": 2000}, {"k": 2000, "sig_k": 1000}, {"k": 100, "sig_k": 300}):
        ctxindex._search_core(_C(), _Space, build.NAMESPACE, _vecs(1)[0], ctxindex.Filters(), **kw)
    assert seen == [300, 2000, 1000, 100], "sig_k when it is fewer; k with none given (CONTROL) and when k is fewer"


def _through_the_route(sigdir, monkeypatch, *, k, collapse):
    """ctxsearch.search itself over 2,500 one-chunk texts of ONE session, with everything that would reach a database
    or a model server stood in for, the word arm matching nothing. Returns (response, what the core was asked,
    chunk reads the signature path made)."""
    import contextlib
    import types

    from apps.meshsem import ctxsearch, providers

    n = 2500
    v = _vecs(n)
    _write_index(_folder(sigdir), v, times=np.full(n, 100, np.int32))
    vectors = {_sha(i).hex(): v[i] for i in range(n)}
    chunks = [_chunk(i + 1, _sha(i).hex(), 100) for i in range(n)]                     # one chunk per text

    class _RouteCur(_Cur):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            if "count(*) AS n" in sql:
                self.statements.append((sql, params))
                self.one = {"n": params[-1]}              # as many as the count may see: past EXACT_MAX
                return
            super().execute(sql, params)

        def fetchone(self):
            return self.one

    cur = _RouteCur(vectors, chunks)

    class _C:
        def cursor(self, row_factory=None):
            return cur

    class _RouteSpace:
        name, dims = build.SPACE, DIMS
        query = staticmethod(lambda q: q)

    @contextlib.contextmanager
    def internal(conn):
        yield conn

    monkeypatch.setattr(ctxsearch, "store", types.SimpleNamespace(
        forbidden_rows_open=lambda: True, read_state=lambda c, space: object(), reference_of=lambda state, space: "ref"))
    monkeypatch.setattr(ctxsearch, "dbconn", types.SimpleNamespace(request_server_internal=internal))
    monkeypatch.setattr(providers, "embed_in_space", lambda space, texts, reference, budget_s=None: types.SimpleNamespace(
        vectors=[v[7]], provider_id="embed-test"))
    monkeypatch.setattr(ctxsearch, "_run_lexical_arm",
                        lambda c, space, ns, q, f, **kw: ([], {"ran": True, "candidates": 0, "truncated": False}))
    monkeypatch.setattr(ctxsearch, "_texts", lambda c, ns, cands: ({h.chunk_id: "text %d" % h.chunk_id for h in cands},
                                                                   {h.chunk_id: ["user_text"] for h in cands}))
    monkeypatch.setattr(ctxsearch, "_unindexed_newer", lambda c, space, ns, f: (0, False))
    monkeypatch.setattr(ctxsearch, "_walk_behind", lambda c, space, ns: False)
    asked = {}
    real = ctxindex._search_core

    def core(*a, **kw):
        asked.update(kw)
        return real(*a, **kw)
    monkeypatch.setattr(ctxindex, "_search_core", core)
    body = ctxsearch.search(_C(), _RouteSpace, build.NAMESPACE, "a broad question", ctxindex.Filters(), k=k,
                            rerank=False, collapse=collapse)
    return body, asked, len([s for s, _p in cur.statements if "same_rank" in s])


def test_through_the_search_route_its_real_k_arrives_and_the_signature_path_makes_three_chunk_reads(sigdir, monkeypatch):
    from apps.meshsem import ctxsearch

    body, asked, reads = _through_the_route(sigdir, monkeypatch, k=10, collapse="chunk")
    assert asked["k"] == max(ctxsearch.POOL, ctxsearch.LEX_POOL) == 2000, "the k the route really asks the core for"
    assert asked["sig_k"] == ctxsearch.SIG_POOL == 300 and reads == 3, "3 chunk reads of a hundred texts, not 20"
    assert body["coverage"]["path"] == "signatures" and body["arms"]["vector"]["ran"] is True
    assert len(body["hits"]) == 10 and body["hits"][0]["first_ord"] == 8, "and the best text (number 7, its chunk 8) leads"
    assert body["pool"] == {"size": 100, "limit": 100, "truncated": False, "guaranteed": body["pool"]["guaranteed"]}, (
        "the fused pool is full, and ten hits of ten asked is not a cut")


def test_through_the_search_route_a_collapse_with_a_larger_pool_is_filled_and_still_says_it_was_cut(sigdir, monkeypatch):
    """collapse = session with k = 50: the pool is 1,000, more than SIG_POOL. Every chunk is of one session, so the
    collapse leaves one group of fifty asked: the response has to say the pool was full and cut (pool.truncated), which
    it reads off a FULL pool. Capped at 300 whatever the pool, the same response read "nothing cut" (Codex on d8705e03)."""
    from apps.meshsem import ctxsearch

    body, asked, reads = _through_the_route(sigdir, monkeypatch, k=50, collapse="session")
    assert asked["sig_k"] == 50 * ctxsearch.POOL_PER_GROUP == 1000 and reads == 10
    assert (body["pool"]["size"], body["pool"]["limit"], body["pool"]["truncated"]) == (1000, 1000, True)
    assert len(body["hits"]) == 1 and body["truncated"] is True
