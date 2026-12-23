"""The in-process search indexes are RECONCILED, not fully reloaded, once older than FULL_RELOAD_S.

Until 29 Oct 2026 an index older than FULL_RELOAD_S (600 s) re-read every row inside the search request that found it
stale: about 150 MB of vectors (into a buffer regrown by doubling) and every document's terms, under the index lock and
inside one transaction. On HQD that coincided with production livez timeouts while the box was paging. Now one read of the
live (id, stamp) pairs drops deleted rows and loads missing or changed ones by id. The full reload also did two more jobs,
which the reconcile keeps (pxx c0fed9): a row committed more than OVERLAP_S late is loaded (P2-2), and an index over its
ceiling refills after deletes (P2-1), since 15 Dec 2026 without a full load. The DB-backed probes are in
tests/test_meshsem_reconcile_db.py.

DB-free: a fake connection answers each SELECT from a table held in the test and records the SQL, so the tests can say
which reads ran. CONTROLS: a new index loads in full, and an index within FULL_RELOAD_S neither reconciles nor reloads.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "meshychat.settings")

import django  # noqa: E402

django.setup()

from apps.meshsem import lexical, search, spaces  # noqa: E402

T0 = dt.datetime(2026, 10, 29, 6, 0, tzinfo=dt.timezone.utc)
ID = "00000000-0000-0000-0000-00000000000{}".format


def _is_id_read(flat: str) -> bool:
    return (flat.startswith("SELECT src_id, text_sha256, indexed_at FROM mesh_lexical")
            or (" AS src_id, embedded_at FROM mesh_embeddings" in flat))


class _Cur:
    def __init__(self, db):
        self.db, self._rows = db, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        flat = " ".join(sql.split())
        self.db.log.append(flat)
        if "current_setting(" in flat:                         # fullload saving the request's timeout
            self._rows = [{"t": "30s"}]
            return
        if "set_config(" in flat:                              # fullload setting or restoring it
            self._rows = [{"set_config": params[0] if params else ""}]
            return
        table = "mesh_lexical" if "FROM mesh_lexical" in flat else "mesh_embeddings"
        rows = self.db.tables[table]
        if _is_id_read(flat):
            self._rows = [{"src_id": r["src_id"], "text_sha256": r["text_sha256"], "embedded_at": r["at"],
                           "indexed_at": r["at"]} for r in rows]
            return
        if "= ANY(" in flat:                                   # the reconcile's load by id
            want = set(params[3])
            got = sorted([r for r in rows if r["src_id"] in want], key=lambda r: (r["at"], r["src_id"]))
        elif "DESC" in flat:                                   # the full load, newest first
            got = sorted(rows, key=lambda r: (r["at"], r["src_id"]), reverse=True)
        else:                                                  # the incremental window
            wm = params[3]
            got = sorted([r for r in rows if wm is None or r["at"] >= wm - dt.timedelta(seconds=60)],
                         key=lambda r: (r["at"], r["src_id"]))
        self._rows = [dict(r, indexed_at=r["at"], embedded_at=r["at"]) for r in got]

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _DB:
    def __init__(self):
        self.tables = {"mesh_lexical": [], "mesh_embeddings": []}
        self.log: list[str] = []

    def cursor(self, row_factory=None):
        return _Cur(self)

    def add(self, src_id: str, words: str, at: dt.datetime, vec: np.ndarray):
        lx, tf = lexical.terms(words)
        self.tables["mesh_lexical"].append({"src_id": src_id, "text_sha256": src_id + "-" + words, "at": at,
                                            "lexemes": lx, "tfs": tf})
        self.tables["mesh_embeddings"].append({"src_id": src_id, "text_sha256": "", "at": at,
                                               "vec": spaces.encode(vec)})

    def delete(self, src_id: str):
        for t in self.tables.values():
            t[:] = [r for r in t if r["src_id"] != src_id]

    def full_loads(self) -> int:
        return sum(1 for s in self.log if "DESC" in s)

    def id_reads(self) -> int:
        return sum(1 for s in self.log if _is_id_read(s))


@pytest.fixture()
def world(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(lexical.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(search.time, "monotonic", lambda: clock["t"])
    space = spaces.get(spaces.DEFAULT_SPACE)
    db = _DB()
    rng = np.random.default_rng(7)
    for i, words in enumerate(["alpha beta", "beta gamma", "gamma delta", "delta alpha"]):
        db.add(ID(i), words, T0 + dt.timedelta(seconds=i), rng.standard_normal(space.dims).astype(np.float32))
    db.rng = rng
    return db, clock, space


def _both(space):
    return search.VectorIndex(space), lexical.LexicalIndex(space.name)


def _refresh(db, idxs, ceiling=100):
    for idx in idxs:
        idx.refresh(db, ceiling=ceiling)


def _stale(clock):
    clock["t"] += search.FULL_RELOAD_S + 1


def test_a_stale_index_drops_deleted_rows_without_a_full_reload(world):
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex))
    assert db.full_loads() == 2, db.log                       # CONTROL: a new index loads in full
    kept_vec = vec.vector_of(ID(2))
    db.delete(ID(1))
    db.log.clear()
    _stale(clock)
    _refresh(db, (vec, lex))
    assert db.full_loads() == 0 and db.id_reads() == 2, db.log
    assert vec.ids == lex.ids == [ID(0), ID(2), ID(3)] and ID(1) not in vec.pos and ID(1) not in lex.pos
    assert np.array_equal(vec.vector_of(ID(2)), kept_vec) and [vec.pos[s] for s in vec.ids] == [0, 1, 2]
    assert lex.rank(*lexical.terms("beta"), limit=10)[0] == [ID(0)]     # "beta gamma" is gone
    top, _ = vec.rank(vec.vector_of(ID(3)))
    assert top[0] == ID(3) and ID(1) not in top


def test_a_fresh_index_neither_reconciles_nor_reloads(world):
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex))
    db.log.clear()
    clock["t"] += search.FULL_RELOAD_S - 1
    _refresh(db, (vec, lex))
    assert db.full_loads() == 0 and db.id_reads() == 0, db.log


def test_a_row_committed_later_than_the_overlap_window_is_loaded_by_the_reconcile(world):
    """pxx c0fed9 P2-2: a row stamped 120 s behind the watermark, committed after it moved, is outside the incremental
    read's 60 s overlap. The full reload used to reach it; the reconcile loads it by id."""
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex))
    db.add(ID(8), "zeta", T0 + dt.timedelta(seconds=240), np.ones(space.dims, dtype=np.float32))
    _refresh(db, (vec, lex))                                  # watermark moves to +240 s
    db.add(ID(9), "omega", T0 + dt.timedelta(seconds=120), np.full(space.dims, -1.0, dtype=np.float32))
    _refresh(db, (vec, lex))
    assert ID(9) not in vec.pos and ID(9) not in lex.pos, "control: the incremental read misses it"
    db.log.clear()
    _stale(clock)
    _refresh(db, (vec, lex))
    assert db.full_loads() == 0, db.log
    assert ID(9) in vec.pos and ID(9) in lex.pos
    assert lex.rank(*lexical.terms("omega"), limit=3)[0] == [ID(9)]


def test_a_changed_row_with_a_late_stamp_is_reloaded_by_the_reconcile(world):
    """A late-committed UPDATE: same id, new vector and new text, stamped behind the watermark."""
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex))
    db.add(ID(8), "zeta", T0 + dt.timedelta(seconds=240), np.ones(space.dims, dtype=np.float32))
    _refresh(db, (vec, lex))
    db.delete(ID(2))
    db.add(ID(2), "theta", T0 + dt.timedelta(seconds=100), np.full(space.dims, -1.0, dtype=np.float32))
    _refresh(db, (vec, lex))
    assert lex.rank(*lexical.terms("theta"), limit=3)[0] == [], "control: the incremental read misses it"
    _stale(clock)
    _refresh(db, (vec, lex))
    assert lex.rank(*lexical.terms("theta"), limit=3)[0] == [ID(2)]
    assert np.allclose(vec.vector_of(ID(2)), np.full(space.dims, -1.0) / np.sqrt(space.dims), atol=1e-6)


def test_an_index_over_its_ceiling_refills_after_deletes_without_a_full_load(world):
    """pxx c0fed9 P2-1: ceiling 3, four rows, the newest deleted: the next periodic step brings the oldest back in."""
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=3)
    assert vec.over_ceiling and lex.over_ceiling and ID(0) not in vec.pos
    db.delete(ID(3))
    db.log.clear()
    _stale(clock)
    _refresh(db, (vec, lex), ceiling=3)
    assert db.full_loads() == 0 and db.id_reads() == 2, db.log
    assert set(vec.ids) == set(lex.ids) == {ID(0), ID(1), ID(2)}
    assert not vec.over_ceiling and not lex.over_ceiling, "three live rows, ceiling three: no longer over"


def test_new_rows_found_by_the_reconcile_past_the_ceiling_keep_the_newest_without_a_full_load(world):
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=4)
    _stale(clock)
    db.add(ID(9), "epsilon", T0 + dt.timedelta(seconds=30), np.ones(space.dims, dtype=np.float32))
    db.log.clear()
    _refresh(db, (vec, lex), ceiling=4)
    assert db.full_loads() == 0, db.log
    assert vec.n == lex.n == 4 and ID(0) not in lex.pos and ID(9) in lex.pos
    assert ID(0) not in vec.pos and ID(9) in vec.pos and vec.over_ceiling and lex.over_ceiling


# ---- at the ceiling a new message costs one message, not the whole index (15 Dec 2026) --------------------------------

def _same_as_a_full_load(db, space, vec, lex, ceiling):
    """The index must hold and rank what one loaded from scratch would."""
    v2, l2 = _both(space)
    _refresh(db, (v2, l2), ceiling=ceiling)
    assert set(vec.ids) == set(v2.ids) == set(lex.ids) == set(l2.ids)
    assert vec.n == len(vec.pos) == len(vec.stamps) == len(vec.ids) <= ceiling and lex.n == len(lex.pos) <= ceiling
    for s in v2.ids:
        assert np.array_equal(vec.vector_of(s), v2.vector_of(s)), s
        assert vec.ids[vec.pos[s]] == s and lex.ids[lex.pos[s]] == s
    q = v2.vector_of(v2.ids[-1])
    assert vec.rank(q)[0][0] == v2.rank(q)[0][0] and np.allclose(vec.rank(q)[1], v2.rank(q)[1])
    for word in ("alpha", "delta", "new"):
        a, b = lex.rank(*lexical.terms(word), limit=50), l2.rank(*lexical.terms(word), limit=50)
        assert dict(zip(*a)).keys() == dict(zip(*b)).keys()
        # idf counts documents and terms held, so equal scores mean nothing of the evicted documents is left in them
        assert np.allclose(sorted(a[1]), sorted(b[1]))


def test_new_messages_at_the_ceiling_replace_the_oldest_with_no_full_load(world):
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=4)
    assert vec.n == lex.n == 4 and not vec.over_ceiling, "control: exactly full, nothing evicted yet"
    db.log.clear()
    buf = vec.buf
    for i in range(20):                                       # on production's code of 15 Dec: 20 full loads of each
        db.add("n%02d" % i, "new delta%d" % i, T0 + dt.timedelta(seconds=100 + 120 * i),
               db.rng.standard_normal(space.dims).astype(np.float32))
        _refresh(db, (vec, lex), ceiling=4)
        _same_as_a_full_load(_quiet(db), space, vec, lex, 4)
    assert db.full_loads() == 0 and db.id_reads() == 0, db.log
    assert vec.over_ceiling and lex.over_ceiling and vec.ids != [ID(i) for i in range(4)]
    assert vec.buf is buf, "the buffer is the one it was: nothing was copied or grown"


def _quiet(db):
    """The same tables with a log of their own, so a comparison's full loads are not counted as the index's."""
    twin = _DB()
    twin.tables = db.tables
    return twin


def test_several_messages_in_one_step_and_an_update_of_the_oldest(world):
    """The step brings two new rows and a new version of the OLDEST: the update makes that one the newest, so it must
    survive and the next two oldest go."""
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=4)
    db.delete(ID(0))
    for s, words, at in ((ID(0), "alpha again", 200), ("n1", "new one", 201), ("n2", "new two", 202)):
        db.add(s, words, T0 + dt.timedelta(seconds=at), db.rng.standard_normal(space.dims).astype(np.float32))
    db.log.clear()
    _refresh(db, (vec, lex), ceiling=4)
    assert db.full_loads() == 0, db.log
    assert set(vec.ids) == {ID(0), ID(3), "n1", "n2"} == set(lex.ids)
    _same_as_a_full_load(_quiet(db), space, vec, lex, 4)


def test_filling_the_last_places_and_passing_the_ceiling_in_one_step(world):
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=5)
    for i in range(3):
        db.add("n%d" % i, "new", T0 + dt.timedelta(seconds=300 + i), db.rng.standard_normal(space.dims).astype(np.float32))
    db.log.clear()
    _refresh(db, (vec, lex), ceiling=5)
    assert db.full_loads() == 0 and set(vec.ids) == {ID(2), ID(3), "n0", "n1", "n2"}, (db.log, vec.ids)
    _same_as_a_full_load(_quiet(db), space, vec, lex, 5)


def test_more_new_rows_than_the_ceiling_are_one_full_load(world):
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=4)
    for i in range(6):
        db.add("n%d" % i, "new", T0 + dt.timedelta(seconds=300 + i), db.rng.standard_normal(space.dims).astype(np.float32))
    db.log.clear()
    _refresh(db, (vec, lex), ceiling=4)
    assert db.full_loads() == 2 and set(vec.ids) == set(lex.ids) == {"n2", "n3", "n4", "n5"}, db.log


def test_a_stale_index_over_its_ceiling_with_nothing_to_do_reads_only_the_ids(world):
    """Every ten minutes the index over its ceiling was read again whole, also with no new message at all."""
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=3)
    _stale(clock)
    db.log.clear()
    _refresh(db, (vec, lex), ceiling=3)
    assert db.full_loads() == 0 and db.id_reads() == 2 and not any("= ANY(" in s for s in db.log), db.log
    assert vec.over_ceiling and lex.over_ceiling and ID(0) not in vec.pos


def test_a_lowered_ceiling_trims_at_the_next_reconcile(world):
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=4)
    _stale(clock)
    db.log.clear()
    _refresh(db, (vec, lex), ceiling=2)
    assert db.full_loads() == 0 and set(vec.ids) == set(lex.ids) == {ID(2), ID(3)}
    _same_as_a_full_load(_quiet(db), space, vec, lex, 2)


def test_rows_just_evicted_are_not_let_back_in_by_the_overlap_window(world):
    """The incremental read covers the last 60 s again. Within it, an evicted row looks new: it must not push a newer one
    out (the first version of the eviction did that)."""
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=2)                       # all four rows lie within four seconds
    for _ in range(3):
        _refresh(db, (vec, lex), ceiling=2)
        assert set(vec.ids) == set(lex.ids) == {ID(2), ID(3)}


@pytest.mark.parametrize("seed", range(6))
def test_any_history_ends_where_a_full_load_would(world, seed):
    """Random adds, updates, deletes, late commits and refreshes, at a ceiling of 9: after each periodic step both indexes
    hold and rank exactly what an index loaded from scratch does, and after the first load none loads in full again."""
    db, clock, space = world
    rng = np.random.default_rng(seed)
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=9)
    db.log.clear()
    now = 100
    for step in range(60):
        for _ in range(int(rng.integers(0, 4))):
            now += int(rng.integers(1, 90))
            have = [r["src_id"] for r in db.tables["mesh_lexical"]]
            kind = rng.random()
            at, v = T0 + dt.timedelta(seconds=now), rng.standard_normal(space.dims).astype(np.float32)
            if kind < 0.6:
                db.add("s%d-%d" % (step, now), "new delta%d alpha" % (now % 7), at, v)
            elif kind < 0.75 and have:
                s = have[int(rng.integers(len(have)))]
                db.delete(s)
                db.add(s, "alpha changed%d" % now, at, v)
            elif kind < 0.9 and len(have) > 3:
                db.delete(have[int(rng.integers(len(have)))])
            else:
                db.add("late%d" % now, "new late", at - dt.timedelta(seconds=300), v)
        if rng.random() < 0.3:
            _stale(clock)
            _refresh(db, (vec, lex), ceiling=9)
            _same_as_a_full_load(_quiet(db), space, vec, lex, 9)
        else:
            _refresh(db, (vec, lex), ceiling=9)
            assert vec.n <= 9 and lex.n <= 9
    assert db.full_loads() == 0, "four new rows a step at most: never more than the ceiling"


def test_an_updated_row_counts_as_new_in_later_steps_too(world):
    """The oldest row is updated in one step, and the messages that pass the ceiling come in the next ones, with no
    reconcile between: it must be kept by its new time, not let go by its old place."""
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=4)
    db.delete(ID(0))
    db.add(ID(0), "alpha again", T0 + dt.timedelta(seconds=200), db.rng.standard_normal(space.dims).astype(np.float32))
    _refresh(db, (vec, lex), ceiling=4)
    for i in range(3):
        db.add("n%d" % i, "new", T0 + dt.timedelta(seconds=400 + 120 * i), db.rng.standard_normal(space.dims).astype(np.float32))
        _refresh(db, (vec, lex), ceiling=4)
    assert set(vec.ids) == set(lex.ids) == {ID(0), "n0", "n1", "n2"}


def test_the_log_says_so_from_ninety_percent_of_the_ceiling(world, caplog):
    db, clock, space = world
    for i in range(4, 8):
        db.add("n%d" % i, "new", T0 + dt.timedelta(seconds=i), db.rng.standard_normal(space.dims).astype(np.float32))
    vec, _lex = _both(space)

    def lines(ceiling):
        caplog.clear()
        with caplog.at_level("WARNING", logger="meshychat.meshsem.search"):
            vec.refresh(db, ceiling=ceiling)
        return [r.getMessage() for r in caplog.records if "NEAR ITS CEILING" in r.getMessage()]
    assert lines(9) == [], "control: 8 of 9 is 88.9 percent"
    db.add("n8", "new", T0 + dt.timedelta(seconds=8), db.rng.standard_normal(space.dims).astype(np.float32))
    got = lines(10)
    assert len(got) == 1 and "9 of 10 (90%)" in got[0] and "leaving search" not in got[0]
    assert lines(10) == [], "said once"
    clock["t"] += search.NEAR_LOG_EVERY_S + 1
    for i in (9, 10):
        db.add("n%d" % i, "new", T0 + dt.timedelta(seconds=i), db.rng.standard_normal(space.dims).astype(np.float32))
    got = lines(10)
    assert len(got) == 1 and "10 of 10 (100%): the oldest rows are leaving search" in got[0]


def test_a_row_indexed_again_with_the_same_text_counts_by_its_new_time(world):
    """The digest does not change, so the reconcile loaded nothing for it and the word index kept the old time: the next
    new message pushed it out of the words while the vectors kept it (Claude's read of #754, residual 1; Codex P2-1)."""
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=4)
    words = next(r["text_sha256"] for r in db.tables["mesh_lexical"] if r["src_id"] == ID(0)).split("-")[-1]
    db.add(ID(8), "zeta", T0 + dt.timedelta(seconds=900), db.rng.standard_normal(space.dims).astype(np.float32))
    db.delete(ID(0))
    db.add(ID(0), words, T0 + dt.timedelta(seconds=700), db.rng.standard_normal(space.dims).astype(np.float32))
    _stale(clock)
    _refresh(db, (vec, lex), ceiling=5)                       # seen only by the reconcile: behind the overlap window
    for i in range(2):
        db.add("n%d" % i, "new", T0 + dt.timedelta(seconds=1100 + 120 * i), db.rng.standard_normal(space.dims).astype(np.float32))
        _refresh(db, (vec, lex), ceiling=5)
    assert ID(0) in vec.pos and ID(0) in lex.pos
    _same_as_a_full_load(_quiet(db), space, vec, lex, 5)


def test_rows_on_one_stamp_leave_in_the_order_a_full_load_keeps_them(world):
    """A batch can carry one timestamp: then the id decides, in both indexes, as in the full load's ORDER BY."""
    db, clock, space = world
    vec, lex = _both(space)
    _refresh(db, (vec, lex), ceiling=6)
    for at, ids in ((300, "f"), (300, "c"), (300, "ea"), (420, "db"), (540, "g")):      # the larger id is held first
        for s in ids:
            db.add("t-" + s, "new", T0 + dt.timedelta(seconds=at), db.rng.standard_normal(space.dims).astype(np.float32))
        _refresh(db, (vec, lex), ceiling=6)
        _same_as_a_full_load(_quiet(db), space, vec, lex, 6)
    assert set(vec.ids) == {"t-c", "t-e", "t-f", "t-b", "t-d", "t-g"}, "t-a went first of the four on one stamp"
