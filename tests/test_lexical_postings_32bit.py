"""apps/meshsem/lexical.py keeps and builds its postings in 32 bits (15 Dec 2026). No database.

WHY. The first search after any new message rebuilds the mail index's postings whole. At 64 bits that took about 0.7 GB
for the length of the rebuild on HQD, which has about 2 GB free, and it kept tripping the reranker's memory guard. These
tests hold the two halves of the change: the ranking is the one the 64-bit arithmetic gave, and the memory stays down."""
from __future__ import annotations

import math
import tracemalloc

import numpy as np
import pytest

from apps.meshsem import lexical


class Reference:
    """The 64-bit arithmetic this replaced, written out plainly: one dict per document, Python floats."""

    def __init__(self, docs):
        self.docs = docs
        self.n = len(docs)
        df: dict[str, int] = {}
        for _k, lx, _tf in docs:
            for t in lx:
                df[t] = df.get(t, 0) + 1
        self.idf = {t: math.log((1.0 + self.n) / (1.0 + c)) + 1.0 for t, c in df.items()}
        self.unit = []
        for _k, lx, tf in docs:
            w = {t: float(f) * self.idf[t] for t, f in zip(lx, tf)}
            norm = math.sqrt(sum(x * x for x in w.values()))
            self.unit.append({t: x / norm for t, x in w.items()})

    def rank(self, lexemes, tfs, limit):
        wq = {t: float(f) * self.idf.get(t, math.log(1.0 + self.n) + 1.0) for t, f in zip(lexemes, tfs)}
        qn = math.sqrt(sum(x * x for x in wq.values()))
        got = [(sum(w * u[t] for t, w in wq.items() if t in u) / qn, i) for i, u in enumerate(self.unit)]
        got = sorted(((s, i) for s, i in got if s > 0.0), key=lambda x: (-x[0], x[1]))[:limit]
        return [self.docs[i][0] for _s, i in got], [s for s, _i in got]


def corpus(n, terms=40, vocab=900, seed=3):
    rng = np.random.default_rng(seed)
    p = 1.0 / np.arange(1, vocab + 1) ** 0.9
    p /= p.sum()
    out = []
    for i in range(n):
        t = np.unique(rng.choice(vocab, size=terms, p=p))
        out.append((f"d{i}", [f"t{x}" for x in t], [int(x) for x in rng.integers(1, 9, size=t.shape[0])]))
    return out


def index(docs):
    ix = lexical.LexicalIndex("space", "ns")
    for k, lx, tf in docs:
        ix.put(k, "sha-" + k, lx, tf)
    return ix


def test_the_ranking_is_the_64_bit_arithmetics():
    docs = corpus(700)
    ix, ref = index(docs), Reference(docs)
    for q in range(0, 700, 14):
        lx, tf = docs[q][1][:7] + ["never-seen"], docs[q][2][:7] + [1]
        want_ids, want = ref.rank(lx, tf, 40)
        got_ids, got = ix.rank(lx, tf, limit=40)
        assert got.shape[0] == len(want) == 40
        assert np.allclose(got, want, rtol=0, atol=2e-6), f"query {q}"
        # the same order, except between two scores closer than the stated error
        for a, b, i in zip(got_ids, want_ids, range(40)):
            if a != b:
                near = [abs(want[i] - want[j]) for j in (i - 1, i + 1) if 0 <= j < 40]
                assert min(near) < 2e-6, f"query {q} place {i}: {a} for {b}"


def test_ties_keep_the_oldest_first():
    ix = index([(f"d{i}", ["a", "b"], [2, 1]) for i in range(9)] + [("z", ["c"], [1])])
    assert ix.rank(["a"], [1], limit=5)[0] == ["d0", "d1", "d2", "d3", "d4"]


def test_everything_held_per_posting_is_32_bits_wide():
    ix = index(corpus(50))
    _n, ptr, pdoc, punit, idf = ix._build()
    assert {a.dtype for a in ix.terms} == {np.dtype(np.int32)} and {a.dtype for a in ix.tfs} == {np.dtype(np.float32)}
    assert (pdoc.dtype, punit.dtype) == (np.int32, np.float32)
    assert (ptr.dtype, idf.dtype) == (np.int64, np.float64), "one per term, not per posting: their width costs nothing"


def test_a_build_leaves_the_documents_as_they_were():
    """The weights are made in place on a copy: a build that wrote into a document would count its idf twice next time."""
    docs = corpus(60)
    ix = index(docs)
    before = [f.copy() for f in ix.tfs]
    first = ix.rank(docs[3][1], docs[3][2], limit=10)
    ix._built = None
    again = ix.rank(docs[3][1], docs[3][2], limit=10)
    assert all(np.array_equal(a, b) for a, b in zip(before, ix.tfs))
    assert first[0] == again[0] and np.array_equal(first[1], again[1])


def test_one_document_alone_is_not_written_into_either():
    """np.concatenate of a single array is still a copy; this holds it for the one-document index."""
    ix = index([("only", ["a", "b"], [3, 1])])
    ix._build()
    assert ix.tfs[0].tolist() == [3.0, 1.0]
    assert ix.rank(["a"], [1], limit=5)[0] == ["only"]


@pytest.mark.parametrize("docs", [[], [("blank", [], [])]], ids=["no-documents", "a-document-without-terms"])
def test_an_index_without_postings_answers_nothing(docs):
    ix = index(docs)
    ids, scores = ix.rank(["a"], [1], limit=5)
    assert ids == [] and scores.shape == (0,)


def test_a_replaced_document_is_ranked_by_its_new_terms():
    ix = index(corpus(30))
    ix.put("d5", "sha-new", ["quite-new"], [2])
    assert ix.rank(["quite-new"], [1], limit=5)[0] == ["d5"]


def test_a_rebuild_takes_under_40_bytes_a_posting():
    """64 bits took about 65 on this shape. numpy reports its arrays to tracemalloc, so this is the arrays' own size."""
    ix = index(corpus(6000, terms=110, vocab=20_000))
    postings = sum(t.shape[0] for t in ix.terms)
    assert postings > 400_000, "control: enough postings for the per-index costs not to matter"
    tracemalloc.start()
    try:
        ix._build()
        kept, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert kept / postings < 10, f"{kept / postings:.1f} bytes a posting kept"
    assert peak / postings < 40, f"{peak / postings:.1f} bytes a posting at the peak"
