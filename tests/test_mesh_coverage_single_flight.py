"""graph.coverage counts ONE AT A TIME per (database, namespace) in a process, and no read waits (19 Nov 2026).

WHY. On production on 19 Nov 2026 the coverage count took 5 to 20 s against a cold cache, and each
expiry of the held pair started 5 to 7 copies of it at once (pg_stat_activity, three samples at about
(time withheld): the copies waited on IPC:BufferIO behind each other's page reads). Message INSERTs beside
them waited on disk past the 20 s statement timeout and failed E_INTERNAL. Every caller computed the
count because the lock guarded only the dictionary, not the count. A first fix made a cold miss WAIT for
the running count; the runtime review (53d405) showed that a waiting read holds its request slot and
database connection meanwhile, so a burst after a restart could use up serving capacity. No read waits now.

WHAT IS PINNED, with fake connections and threads, never the database and never a sleep:
  * misses that arrive while one count runs make no count of their own;
  * with a pair held, such a miss gets the held pair at once;
  * with nothing held, such a miss raises CoverageUnavailable at once, while the count is still running;
  * a cold count that fails raises CoverageUnavailable (the database error as its cause), and misses with
    nothing held answer unavailable without counting until COVERAGE_RETRY_S has passed; then one counts;
  * the in-flight mark is removed when the count ends, so the next expiry counts again;
  * forget_coverage() while a count runs does not let a second count of the same key start;
  * views._coverage keeps the answer it rides on: an unavailable pair is null numbers and complete false.
Names are looked up with fallbacks so that code without them fails on an assertion about counts or answers,
not on a missing name (the red control against main must show the herd).
"""
from __future__ import annotations

import contextlib
import threading
import types

import psycopg
import pytest

from apps.mesh import graph

TIMEOUT = 10.0          # a guard against a hang in a broken build, not a pace
_UNAVAILABLE = getattr(graph, "CoverageUnavailable", type("CoverageUnavailableMissing", (Exception,), {}))


class _Cursor:
    def __init__(self, conn):
        self._conn = conn
        self._sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._sql = sql
        if "count(*)" in sql:
            with self._conn.shared.lock:
                self._conn.shared.counts += 1
            self._conn.entered.set()

    def fetchone(self):
        if "current_setting" in self._sql:
            return ("2",)
        assert self._conn.release.wait(TIMEOUT), "the test never released the count"
        if isinstance(self._conn.answer, Exception):
            raise self._conn.answer
        return self._conn.answer


class _Shared:
    def __init__(self):
        self.lock = threading.Lock()
        self.counts = 0


class _Conn:
    """One caller's connection to the same database. Its count blocks until `release` is set."""

    def __init__(self, shared, answer=(3, 5), released=True):
        self.info = types.SimpleNamespace(host="db.test", port=5432, dbname="single_flight")
        self.shared = shared
        self.answer = answer
        self.entered = threading.Event()
        self.release = threading.Event()
        if released:
            self.release.set()

    def cursor(self, **_kw):
        return _Cursor(self)

    def transaction(self):
        return contextlib.nullcontext()


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    graph.forget_coverage()
    c = _Clock()
    monkeypatch.setattr(graph, "_clock", c)
    yield c
    graph.forget_coverage()


def _in_thread(fn):
    out = {}

    def run():
        try:
            out["value"] = fn()
        except BaseException as exc:            # noqa: BLE001 - the test reads it
            out["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out


def _call(fn):
    """Run fn in a thread and give it TIMEOUT / 2 to answer: a call that waits for the blocked count fails."""
    t, out = _in_thread(fn)
    t.join(TIMEOUT / 2)
    assert not t.is_alive(), "the call waited for the running count instead of answering at once"
    return out


def _held_then_expired(clock, shared, pair=(1, 2)):
    assert graph.coverage(_Conn(shared, answer=pair)) == pair
    clock.now += graph.COVERAGE_TTL_S + 1


def test_misses_during_one_count_make_no_count_of_their_own(clock):
    shared = _Shared()
    _held_then_expired(clock, shared)
    leader = _Conn(shared, answer=(7, 9), released=False)
    lt, lout = _in_thread(lambda: graph.coverage(leader))
    assert leader.entered.wait(TIMEOUT)
    outs = [_call(lambda: graph.coverage(_Conn(shared, answer=(0, 0)))) for _ in range(5)]
    assert shared.counts == 2, "every miss counted: the herd is back"        # the first fill and the leader
    assert outs == [{"value": (1, 2)}] * 5                                    # the held pair, at once
    leader.release.set()
    lt.join(TIMEOUT)
    assert lout == {"value": (7, 9)}
    assert graph.coverage(_Conn(shared, answer=(0, 0))) == (7, 9)             # held now, no count
    assert shared.counts == 2


def test_with_nothing_held_a_miss_during_the_count_is_unavailable_at_once(clock):
    shared = _Shared()
    leader = _Conn(shared, answer=(4, 6), released=False)
    lt, lout = _in_thread(lambda: graph.coverage(leader))
    assert leader.entered.wait(TIMEOUT)
    outs = [_call(lambda: graph.coverage(_Conn(shared, answer=(0, 0)))) for _ in range(4)]
    assert shared.counts == 1, "a miss with nothing held started its own count"
    assert all(isinstance(o.get("error"), _UNAVAILABLE) for o in outs), outs
    leader.release.set()
    lt.join(TIMEOUT)
    assert lout == {"value": (4, 6)}


def test_a_failed_cold_count_is_unavailable_and_is_not_retried_until_the_retry_time(clock):
    shared = _Shared()
    cancel = psycopg.errors.QueryCanceled("statement timeout")
    with pytest.raises(_UNAVAILABLE) as caught:
        graph.coverage(_Conn(shared, answer=cancel))
    assert caught.value.__cause__ is cancel
    assert shared.counts == 1
    clock.now += getattr(graph, "COVERAGE_RETRY_S", 10.0) - 1
    for _ in range(3):
        with pytest.raises(_UNAVAILABLE):
            graph.coverage(_Conn(shared, answer=(0, 0)))
    assert shared.counts == 1, "a failing cold count became one count per read"
    clock.now += 2
    assert graph.coverage(_Conn(shared, answer=(2, 3))) == (2, 3)
    assert shared.counts == 2
    clock.now += graph.COVERAGE_TTL_S + 1
    assert graph.coverage(_Conn(shared, answer=cancel)) == (2, 3)            # a pair held: served, not raised


def test_the_next_expiry_counts_again(clock):
    shared = _Shared()
    assert graph.coverage(_Conn(shared, answer=(1, 1))) == (1, 1)
    clock.now += graph.COVERAGE_TTL_S + 1
    assert graph.coverage(_Conn(shared, answer=(2, 2))) == (2, 2)
    clock.now += graph.COVERAGE_TTL_S + 1
    assert graph.coverage(_Conn(shared, answer=(3, 3))) == (3, 3)
    assert shared.counts == 3, "the in-flight mark outlived its count"


def test_forgetting_the_held_pairs_during_a_count_does_not_admit_a_second_count(clock):
    shared = _Shared()
    leader = _Conn(shared, answer=(6, 7), released=False)
    lt, lout = _in_thread(lambda: graph.coverage(leader))
    assert leader.entered.wait(TIMEOUT)
    graph.forget_coverage()
    out = _call(lambda: graph.coverage(_Conn(shared, answer=(0, 0))))
    assert shared.counts == 1, "the reset dropped the running count's mark and a second count started"
    assert isinstance(out.get("error"), _UNAVAILABLE), out
    leader.release.set()
    lt.join(TIMEOUT)
    assert lout == {"value": (6, 7)}


def test_the_views_serve_an_unavailable_pair_as_null_and_incomplete(monkeypatch):
    from apps.mesh import views

    def unavailable(conn, **_kw):
        raise _UNAVAILABLE("no pair")

    monkeypatch.setattr(views.graph, "coverage", unavailable)
    assert views._coverage(object()) == {"projected": None, "total": None, "complete": False}
    monkeypatch.setattr(views.graph, "coverage", lambda conn, **_kw: (3, 4))
    assert views._coverage(object()) == {"projected": 3, "total": 4}
