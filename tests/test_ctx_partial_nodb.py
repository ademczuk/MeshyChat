"""The sharded path's partial answer, without a database: what _search_core does with the shards it was handed when
the time budget runs out. The reads around it (count, plan, order, loads, newest generations) are stood in for; the
loop, the scoring and the decision between "partial answer" and "timeout" are the real code.

Why this file exists beside tests/test_ctx_search.py (which needs a database): GitHub Codex on #733 at 2ab893d2 found
that a first shard with nothing scorable followed by a deadline came back as an empty answer called partial.
"""
from __future__ import annotations

import datetime as _dt

import numpy as np
import pytest

from apps.meshsem import ctxindex, ctxsig

MONTH = _dt.datetime(2026, 12, 1, tzinfo=_dt.timezone.utc)
NS = "shared/transcript-context"


class _Space:
    name, dims = "ctx-nodb", 4


class _Conn:
    """conn.cursor(...) as a context manager; nothing is ever executed on it (every read is stood in for)."""

    def cursor(self, row_factory=None):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *a, **k):
        raise AssertionError("a statement reached the cursor: a read is not stood in for")


class _Cold:
    """A cache with nothing resident."""

    def __init__(self):
        self.kept = []

    def get(self, key, version):
        return None

    def put(self, shard):
        self.kept.append(shard.key)
        return True


def _row(i, gen=1):
    t = MONTH + _dt.timedelta(minutes=i)
    return {"id": i, "src_id": "00000000-0000-0000-0000-000000000000", "seat": "s", "src": "x", "gen": gen, "batch": 1,
            "project": None, "first_ord": i, "last_ord": i, "char_start": 0, "char_end": 10, "time_first": t, "time_last": t}


def _shard(n, rows):
    mat = np.zeros((len(rows), _Space.dims), dtype=np.float32)
    if rows:
        mat[:, 0] = 1.0
    return ctxindex._Shard((_Space.name, NS, "s", "2026-12", n * 10 + 1, n * 10 + 10), rows, mat, (3, 0))


def _search(monkeypatch, loads, latest_gen=1):
    """Two cold shards are planned; 'loads' is what loading each one does, in order: a shard, or an exception."""
    monkeypatch.setattr(ctxsig, "usable_for", lambda f: False)
    monkeypatch.setattr(ctxindex, "_signature_search", lambda *a, **k: None)
    monkeypatch.setattr(ctxindex, "_count_to", lambda cur, where, args, limit: ctxindex.EXACT_MAX + 5)
    plan = [("s", MONTH, 1, 10, 3), ("s", MONTH, 11, 20, 3)]
    monkeypatch.setattr(ctxindex, "_shard_plan_with_stamp", lambda cur, space, f: (plan, 0, "stamp"))
    monkeypatch.setattr(ctxindex, "_matching", lambda cur, space, f, plan: {0, 1})
    monkeypatch.setattr(ctxindex, "_recency_order", lambda cur, space, ns, plan, matching: [0, 1])
    monkeypatch.setattr(ctxindex, "_narrowed_shard", lambda f, month: False)
    monkeypatch.setattr(ctxindex, "_latest_gens", lambda cur, space, ns, pairs: {("s", "x"): latest_gen})
    steps = iter(loads)

    def load(cur, space, ns, seat, month, lo, hi, rows, updates, deadline=None):
        step = next(steps)
        if isinstance(step, Exception):
            raise step
        return step

    monkeypatch.setattr(ctxindex, "_load_shard", load)
    cache = _Cold()
    q = np.array([1.0, 0.0, 0.0, 0.0])
    return ctxindex._search_core(_Conn(), _Space, NS, q, ctxindex.Filters(), k=5, cache=cache, deadline=None), cache


LATE = ctxindex.Deadline("stopped before loading shard: the time budget ran out")


def test_control_a_scored_shard_then_the_deadline_is_a_partial_answer(monkeypatch):
    (hits, cov, _chunks), cache = _search(monkeypatch, [_shard(0, [_row(1), _row(2)]), LATE])
    assert [h.chunk_id for h in hits] == [1, 2] and cov.scored == 2
    assert cov.stopped == str(LATE) and cov.truncated is True and cov.as_dict()["partial"] is True
    assert len(cov.shards_searched) == 1 and len(cov.shards_skipped) == 1 and len(cache.kept) == 1


def test_a_first_shard_with_nothing_usable_then_the_deadline_is_the_timeout_not_an_empty_partial(monkeypatch):
    with pytest.raises(ctxindex.Deadline) as exc:
        _search(monkeypatch, [_shard(0, []), LATE])
    assert str(exc.value) == str(LATE)


def test_a_first_shard_whose_rows_the_filters_drop_then_the_deadline_is_the_timeout_too(monkeypatch):
    """The rows are there with their vectors, but they belong to a superseded generation: nothing is scored."""
    with pytest.raises(ctxindex.Deadline):
        _search(monkeypatch, [_shard(0, [_row(1, gen=1)]), LATE], latest_gen=2)


def test_no_shard_loaded_before_the_deadline_is_the_timeout_as_before(monkeypatch):
    with pytest.raises(ctxindex.Deadline):
        _search(monkeypatch, [LATE, LATE])


def test_control_nothing_usable_and_no_deadline_is_an_empty_answer_that_is_not_partial(monkeypatch):
    (hits, cov, _chunks), _cache = _search(monkeypatch, [_shard(0, []), _shard(1, [])])
    assert hits == [] and cov.scored == 0 and cov.stopped is None and cov.as_dict()["partial"] is False
    assert len(cov.shards_searched) == 2


def test_a_shard_stopped_inside_its_load_with_nothing_usable_is_the_timeout(monkeypatch):
    """The budget ran out INSIDE the first shard's load (shard.stopped) and what arrived holds nothing to score."""
    half = _shard(0, [])
    half.complete, half.stopped = False, "stopped before vector batch 2: the time budget ran out"
    with pytest.raises(ctxindex.Deadline) as exc:
        _search(monkeypatch, [half, _shard(1, [])])
    assert "vector batch 2" in str(exc.value)
