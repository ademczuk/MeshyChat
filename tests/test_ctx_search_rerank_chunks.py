"""A transcript search with one eligible reranker reranks a pool over 40 documents in requests of at most RERANK_CHUNK,
and does not send a request that the ones before it show cannot finish in the time left (14 Dec 2026). Database-free.

WHY. The pool went to the reranker as one request of up to 100 documents. providers.rerank gives a request at most
15 s (RERANK_TIMEOUT_S), and a request that times out is a transport failure that starts a 30 s cooldown
(RERANK_COOLDOWN_S): until it ends, mail search, card search, context and hints in that process get no reranking
from that provider either. The reranker is moving from an RTX 5090 (about 0.3 s per 40 documents) to a GTX 1070,
measured at 4.4 s per 40 documents of about 1,500 characters on its CUDA build and 13.7 s on the Vulkan build used
first. By the first rate one request of 100 completes as well (about 11 s); by the second, 100 documents need about
34 s however they are sent. What requests of 20 add, and what this file pins, is the forecast: the requests already
made show how long one takes (the slowest so far), and when the next may need more than what is left of the 20 s
budget, it is not sent. The pool stays in fused order, nothing times out, and no cooldown starts. Only the next request
is forecast, never the rest of the pool, so a pool of 100 whose first request waits 3 s in a queue at the CUDA rate is
still reranked. Where splitting would lose what the single request had, the single request stays: a pool of 40 or
fewer (a long first request would be the only forecast), and any pool when two or more rerankers are eligible (the
single request fails over to the next one; a chunked one is pinned to the first).

WHAT IS PINNED, through ctxsearch.search itself, with the store stubbed and a fake providers.rerank and clock
(tests/test_ctx_search.py has the search against Postgres and a model host). The fake honors the time it is given, as
the real call does: a request that needs more than min(RERANK_TIMEOUT_S, budget_s) returns no scores, and the fake
counts it as a timeout. One test pins that on the fake itself.
  * 100 documents go as 5 requests of 20, 41 as 20, 20 and 1, and the scores are joined in document order: the order
    and every rerank_score are the ones a single request over the whole pool gives;
  * every request after the first is restricted to the provider that answered the first, and all of them share ONE
    budget (RERANK_BUDGET_S), each given what is left of it;
  * a request that does not run, the first or a later one, leaves the whole pool in fused order, with no partial
    scores: rerank ran false, no rerank_score, and nothing is asked after it;
  * THE PACE-AWARE STOP: a reranker that takes 7 s per 20 documents gets TWO requests for a pool of 100 and not the
    third, which may need 7 s with 6 s left; the attempt that says why carries the numbers, and nothing timed out;
    the forecast is the slowest request's whole time, not the latest's, and a later request slower than the first
    moves it; a short last request is forecast whole too, so a fixed cost per request does not send it to a timeout;
    a first request held up by a 3 s queue wait does not stop a pool of 100 the rest of the requests fit; a first
    request of 12 s stops the pool before the second; what splitting still costs (a long first request in a pool of
    60) is pinned as such; a reranker that needs the whole budget and no more still gets every request;
  * once the budget is spent no further request starts, and the pool stays in fused order;
  * a pool over 40 left in fused order is logged once, with its last attempt, the documents scored before the stop,
    and no query or document text;
  * through providers.rerank itself and model hosts on 127.0.0.1: with ONE host, five HTTP requests of 20, and when it
    starts to answer 503, nothing after the failed request; with TWO hosts the pool is one request and keeps its
    failover, both when the first answers 503 and when it is too slow for the pool (it times out and the second scores
    all 100); a slow single reranker is asked twice, and the small rerank after that search is still sent to it (no
    cooldown), while the single request of 100 at that pace does start the cooldown (the control inside that test);
    with no reranker declared nothing is asked and nothing is logged;
  * 40 documents or fewer, or any pool unless exactly one reranker is eligible, are exactly one request, with the
    arguments the single call had; a pool of 40 whose first request waited 9 s is reranked as the single request was.
CONTROLS, which pass before the change too (15 of the 39 cases): the last two items, the test of the fake itself, the
three cases with no log line, the search with no reranker declared, and the two real-call tests with two hosts. The
attempts of a search are not in its response, so some assertions read them from the helper.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import inspect
import logging
import re
import types

import pytest

from apps.meshsem import ctxindex, ctxsearch, providers
from apps.modelhost import registry
from tests.fixtures.meshsem_fake import FakeModelHost

QUERY = "which build of the reranker is on the old card"
WHEN = _dt.datetime(2026, 12, 14, 9, 0, tzinfo=_dt.timezone.utc)
LOGGER = "meshychat.meshsem.ctxsearch"
#: The real call's parameters, taken before any test replaces it: the fake refuses a call the real one would refuse.
RERANK_SIGNATURE = inspect.signature(providers.rerank)


class _Space:
    name = "space-test"


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _NoDatabase:
    """The serving connection search() is handed. It gives out a cursor that is None, so any statement fails."""

    @contextlib.contextmanager
    def cursor(self, row_factory=None):
        yield None


@contextlib.contextmanager
def _server_internal(conn):
    yield conn


def _text(i: int) -> str:
    return f"document {i}"


def _score(doc: str) -> float:
    """One score per document, all different and not in fused order, so a score joined out of place moves a hit."""
    return float(int(doc.rsplit(" ", 1)[1]) * 37 % 101)


class _Reranker:
    """providers.rerank, recorded as (args, kwargs). `answers` is the provider id that scores; `cost` is the seconds a
    request of 20 documents takes on the clock (a request of n takes n/20 of it), or a list with the seconds of each
    request in turn; `fail_at` is the request, counted from 1, that is answered HTTP 503.

    It honors the time it is given, as the real call does: a request has min(RERANK_TIMEOUT_S, budget_s), and one that
    needs more returns NO scores. The clock then moves by what the request was given, the attempt is the failure the
    real transport reports, and `timed_out` counts it: the real call starts the provider's cooldown there."""

    def __init__(self, clock, *, answers="rerank-a", cost=0.0, fail_at=None):
        self.clock, self.answers, self.cost, self.fail_at = clock, answers, cost, fail_at
        self.calls: list[tuple[tuple, dict]] = []
        self.timed_out = 0

    def __call__(self, *args, **kwargs):
        bound = RERANK_SIGNATURE.bind(*args, **kwargs)
        bound.apply_defaults()
        self.calls.append((args, kwargs))
        documents, budget = bound.arguments["documents"], bound.arguments["budget_s"]
        if budget <= 0:
            return self._no_scores("not_tried", "budget spent")
        given = min(providers.RERANK_TIMEOUT_S, budget)
        needs = self.cost[len(self.calls) - 1] if isinstance(self.cost, list) else self.cost * len(documents) / 20
        if needs > given:
            self.clock.now += given
            self.timed_out += 1
            return self._no_scores("failed", "transport: TimeoutError")
        self.clock.now += needs
        if len(self.calls) == self.fail_at:
            return self._no_scores("failed", "HTTP 503")
        return providers.Reranked([_score(d) for d in documents], self.answers,
                                  [{"id": self.answers, "verdict": "ran", "ms": 0}])

    def _no_scores(self, verdict: str, reason: str) -> providers.Reranked:
        return providers.Reranked(None, None, [{"id": self.answers, "verdict": verdict, "reason": reason}])

    def sizes(self) -> list[int]:
        return [len(args[1]) for args, _kwargs in self.calls]


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(ctxsearch, "time", types.SimpleNamespace(monotonic=c))
    return c


def _eligible(monkeypatch, rerankers: int) -> None:
    """providers.content_providers("rerank") answers `rerankers` eligible rerankers, as a declared registry would."""
    monkeypatch.setattr(providers, "content_providers", lambda kind, space=None: (
        [types.SimpleNamespace(id=f"rerank-{c}", kind=kind) for c in "abc"[:rerankers]], []))


def _search(monkeypatch, reranker, n: int, *, k: int = 50, rerankers: int = 1) -> dict:
    """ctxsearch.search over a pool of `n` readable chunks that only the lexical arm found, document i at fused rank
    i. Everything that would read the database is replaced, and the rerank call site is the real one. With a fake
    `reranker`, `rerankers` is how many are eligible (one, unless a test says otherwise); `reranker` None leaves
    providers.rerank and the registry as they are."""
    hits = [ctxindex.Hit(chunk_id=i + 1, src_id=f"manifest-{i}", seat="seat-a", src="session-a", gen=1, batch=i + 1,
                         first_ord=0, last_ord=0, char_start=0, char_end=10, time_first=WHEN, time_last=WHEN,
                         score=float(n - i)) for i in range(n)]
    monkeypatch.setattr(ctxsearch, "store", types.SimpleNamespace(
        forbidden_rows_open=lambda: True, read_state=lambda cur, space: None,
        reference_of=lambda state, space: None))                 # no reference: the vector arm does not run
    monkeypatch.setattr(ctxsearch, "dbconn", types.SimpleNamespace(request_server_internal=_server_internal))
    monkeypatch.setattr(ctxsearch, "_run_lexical_arm",
                        lambda c, space, ns, q, f, **kw: (hits, {"ran": True, "candidates": n, "truncated": False}))
    monkeypatch.setattr(ctxsearch, "_texts", lambda cur, ns, cands: ({h.chunk_id: _text(h.chunk_id - 1) for h in cands},
                                                                     {h.chunk_id: ["user_text"] for h in cands}))
    monkeypatch.setattr(ctxsearch, "_unindexed_newer", lambda cur, space, ns, f: (0, False))
    monkeypatch.setattr(ctxsearch, "_walk_behind", lambda cur, space, ns: False)
    if reranker is not None:
        monkeypatch.setattr(providers, "rerank", reranker)
        _eligible(monkeypatch, rerankers)
    return ctxsearch.search(_NoDatabase(), _Space(), "shared/ctx-test", QUERY, ctxindex.Filters(), k=k)


def _helper(monkeypatch, reranker, n: int) -> providers.Reranked:
    """What the search does not put in its response: the helper's own answer, with every attempt made."""
    monkeypatch.setattr(providers, "rerank", reranker)
    _eligible(monkeypatch, 1)
    return ctxsearch._rerank_chunked(QUERY, [_text(i) for i in range(n)])


def _reranked_order(n: int, k: int) -> list[int]:
    """The documents a single request over the whole pool puts first: best score first, the fused rank on a tie."""
    return sorted(range(n), key=lambda i: (-_score(_text(i)), i))[:k]


def _assert_reranked(body: dict, n: int, k: int, provider: str) -> None:
    """The answer of a search whose rerank ran: the order and every score of one request over the whole pool."""
    best = _reranked_order(n, k)
    assert [(h["text"], h["rerank_score"]) for h in body["hits"]] == [(_text(i), _score(_text(i))) for i in best]
    assert body["arms"]["rerank"] == {"requested": True, "ran": True, "provider": provider}
    assert body["method"] == "lexical+rerank"


def _assert_fused_order(body: dict, k: int) -> None:
    """The answer of a search whose rerank did not run: the fused order, no rerank_score, and it says so."""
    assert body["arms"]["rerank"] == {"requested": True, "ran": False, "provider": None}
    assert body["method"] == "lexical"
    assert [h["text"] for h in body["hits"]] == [_text(i) for i in range(k)]
    assert all(h["rerank_score"] is None for h in body["hits"])


def _log_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


@pytest.mark.parametrize("n, sizes", [(100, [20, 20, 20, 20, 20]), (41, [20, 20, 1])])
def test_a_pool_goes_in_requests_of_20_and_the_scores_join_in_document_order(monkeypatch, clock, n, sizes):
    rr = _Reranker(clock)
    k = min(n, 50)
    body = _search(monkeypatch, rr, n, k=k)
    assert rr.sizes() == sizes
    assert [d for args, _kw in rr.calls for d in args[1]] == [_text(i) for i in range(n)], "each once, in pool order"
    assert {args[0] for args, _kw in rr.calls} == {QUERY}
    best = _reranked_order(n, k)
    assert best != list(range(k)), "the fixture's reranked order must differ from its fused order"
    assert {i // 20 for i in best} == set(range(len(sizes))), "and take hits from every request"
    _assert_reranked(body, n, k, "rerank-a")


def test_every_request_after_the_first_asks_only_the_provider_that_answered_it_under_one_budget(monkeypatch, clock):
    """The first request is open to the eligible reranker, and every later one is pinned to the one that answered it:
    two rerankers' scores do not share a scale. (With more than one eligible the pool is one request, below.)"""
    rr = _Reranker(clock, answers="rerank-b", cost=3.0)
    body = _search(monkeypatch, rr, 100)
    assert rr.sizes() == [20] * 5
    assert [kw.get("provider_ids") for _args, kw in rr.calls] == [None] + [{"rerank-b"}] * 4
    # ONE budget: each request gets what is left of the 20 s the single request had, 3 s a request here.
    assert [kw["budget_s"] for _args, kw in rr.calls] == pytest.approx([20.0, 17.0, 14.0, 11.0, 8.0])
    assert body["arms"]["rerank"] == {"requested": True, "ran": True, "provider": "rerank-b"}


@pytest.mark.parametrize("fail_at", [1, 3])
def test_a_request_that_does_not_run_leaves_the_whole_pool_in_fused_order(monkeypatch, clock, fail_at):
    """The first request or a later one. After the first the scores that did come back (40 of them at the third) order
    nothing, and no other reranker is asked for the rest: the requests are pinned."""
    rr = _Reranker(clock, fail_at=fail_at)
    body = _search(monkeypatch, rr, 100)
    assert rr.sizes() == [20] * fail_at, "nothing is asked after the request that did not run"
    _assert_fused_order(body, 50)
    got = _helper(monkeypatch, _Reranker(clock, fail_at=fail_at), 100)
    assert (got.ran, got.scores, got.provider_id) == (False, None, None)
    assert [a["verdict"] for a in got.attempts] == ["ran"] * (fail_at - 1) + ["failed"]


def test_the_fake_reranker_gives_no_scores_to_a_request_that_needs_more_time_than_it_is_given(clock):
    """The fixture, not the search: every budget assertion in this file rests on it. 20 documents need 7 s here."""
    rr = _Reranker(clock, cost=7.0)
    docs = [_text(i) for i in range(20)]
    short = rr(QUERY, docs, budget_s=6.0)
    assert (short.ran, short.scores, rr.timed_out, clock.now) == (False, None, 1, 1006.0)
    assert short.attempts == [{"id": "rerank-a", "verdict": "failed", "reason": "transport: TimeoutError"}]
    enough = rr(QUERY, docs, budget_s=7.0)
    assert (enough.ran, rr.timed_out, clock.now) == (True, 1, 1013.0)
    # With no budget of its own a request has the per-request timeout: 100 documents need 35 s and get 15.
    whole = rr(QUERY, [_text(i) for i in range(100)])
    assert (whole.ran, rr.timed_out, clock.now) == (False, 2, 1013.0 + providers.RERANK_TIMEOUT_S)
    assert rr(QUERY, docs, budget_s=0.0).attempts[-1]["reason"] == "budget spent" and clock.now == 1028.0


def _stop(need: str, left: str, unscored: str) -> str:
    """The reason of the not_tried attempt a pace-aware stop records."""
    return (f"the next request may need {need}s (the slowest request so far), and {left}s of the budget is left; "
            f"{unscored} documents unscored")


@pytest.mark.parametrize("n, cost, asked, reason", [
    # 7 s for each 20: two requests run (14 s), and the third would need 7 s with 6 s left. Unpaced, it was sent with
    # 6 s and timed out.
    pytest.param(100, 7.0, 2, _stop("7.00", "6.00", "60 of 100"), id="7-s-per-20"),
    # The forecast is the SLOWEST request's, not the latest: 9 s, then 3 s. By the latest, the third request would be
    # sent with 8 s left and need 9.
    pytest.param(60, [9.0, 3.0, 9.0], 2, _stop("9.00", "8.00", "20 of 60"), id="the-slowest-not-the-latest"),
    # A later request slower than the first moves it: 1 s, then 6 s a request. By the first alone, the fifth would be
    # sent with 1 s left and time out.
    pytest.param(100, [1.0, 6.0, 6.0, 6.0, 6.0], 4, _stop("6.00", "1.00", "20 of 100"), id="a-later-request-is-slower"),
    # Four requests run and the LAST is not sent: each of the first four needs 4 s of the 20, 16, 12 and 8 s left, the
    # fourth takes 4.5 s, and the fifth would need 4.5 s with 3.5 s left.
    pytest.param(100, [4.0, 4.0, 4.0, 4.5, 4.5], 4, _stop("4.50", "3.50", "20 of 100"),
                 id="stops-before-the-last-request"),
    # A short last request is forecast at the slowest request's whole time, not scaled to its 5 documents: 9 s with 2 s
    # left.
    pytest.param(45, 9.0, 2, _stop("9.00", "2.00", "5 of 45"), id="a-short-last-request-is-forecast-whole"),
    # THE FIXED COST (the Codex read of #751): 1.6 s a request plus 0.16 s a document, so 4.8 s for 20 and 1.76 s for
    # the last 1, with 0.8 s left. Scaled by size, that request was forecast at 0.24 s, sent, and timed out.
    pytest.param(81, [4.8, 4.8, 4.8, 4.8, 1.76], 4, _stop("4.80", "0.80", "1 of 81"),
                 id="a-fixed-cost-per-request"),
    # A stop before the SECOND request: 12 s for the first 20, and 20 more may need 12 s with 8 s left.
    pytest.param(100, 12.0, 1, _stop("12.00", "8.00", "80 of 100"), id="stops-before-the-second-request"),
    # WHAT SPLITTING STILL COSTS: a first request that waited 7 s on 2.2 s of work is 9.2 s, and it is the forecast.
    # Two requests run and the third is not sent with 8.6 s left. The single request of 60 needed 13.6 s of 15 and was
    # reranked. Pinned so the cost stays visible.
    pytest.param(60, [9.2, 2.2, 2.2], 2, _stop("9.20", "8.60", "20 of 60"),
                 id="a-long-first-request-still-counts-at-60")])
def test_a_reranker_too_slow_for_the_pool_gets_only_the_requests_that_fit_and_nothing_times_out(monkeypatch, clock, n,
                                                                                                cost, asked, reason):
    rr = _Reranker(clock, cost=cost)
    k = min(n, 50)
    body = _search(monkeypatch, rr, n, k=k)
    assert rr.sizes() == [20] * asked
    assert rr.timed_out == 0, "a request was started that could not finish: the real call starts the cooldown there"
    _assert_fused_order(body, k)
    again = _Reranker(clock, cost=cost)
    got = _helper(monkeypatch, again, n)
    assert (got.ran, got.scores, got.provider_id) == (False, None, None)
    assert [a["verdict"] for a in got.attempts] == ["ran"] * asked + ["not_tried"]
    assert got.attempts[-1] == {"id": "rerank-a", "verdict": "not_tried", "reason": reason}
    assert (again.sizes(), again.timed_out) == ([20] * asked, 0)


@pytest.mark.parametrize("n, cost, sizes", [
    pytest.param(100, 3.0, [20] * 5, id="3-s-per-20"),
    pytest.param(100, 4.0, [20] * 5, id="4-s-per-20-is-exactly-the-budget"),
    pytest.param(80, 5.0, [20] * 4, id="80-at-5-s-per-20-is-exactly-the-budget"),
    # THE QUEUE WAIT: 3 s of wait on the first request, then 2.2 s a request, the GTX 1070's CUDA rate. A forecast of
    # the whole pool from the first request (5.2 s) puts the 80 left at 20.8 s with 14.8 s left and drops the pool;
    # the single request of 100 needed 14 s of 15. Each next request fits, so all five run in 14 s.
    pytest.param(100, [5.2, 2.2, 2.2, 2.2, 2.2], [20] * 5, id="a-queue-wait-on-the-first-request"),
    # A short last request is sent when the slowest request's whole time fits: 3 s with 8 s left.
    pytest.param(81, 3.0, [20, 20, 20, 20, 1], id="a-short-last-request-that-fits")])
def test_a_reranker_fast_enough_for_the_pool_gets_every_request(monkeypatch, clock, n, cost, sizes):
    """The pace-aware stop does not fire on a pool that fits. At 4 s per 20 documents for 100, and at 5 s for 80, the
    next request needs exactly what is left before the last request, and that request ends as the budget does."""
    rr = _Reranker(clock, cost=cost)
    k = min(n, 50)
    body = _search(monkeypatch, rr, n, k=k)
    assert rr.sizes() == sizes
    assert rr.timed_out == 0
    _assert_reranked(body, n, k, "rerank-a")
    got = _helper(monkeypatch, _Reranker(clock, cost=cost), n)
    assert got.ran and [a["verdict"] for a in got.attempts] == ["ran"] * len(sizes)


def test_a_spent_budget_starts_no_further_request(monkeypatch, clock):
    """3 s, 3 s, then 14 s: before the third request the next 20 documents needed 3 s of the 14 s left, so it was sent,
    and it took all 14. The budget is spent to the second, with 40 documents unscored: nothing more is asked."""
    costs = [3.0, 3.0, 14.0]
    rr = _Reranker(clock, cost=costs)
    body = _search(monkeypatch, rr, 100)
    assert rr.sizes() == [20] * 3
    assert rr.timed_out == 0
    _assert_fused_order(body, 50)
    got = _helper(monkeypatch, _Reranker(clock, cost=costs), 100)
    assert (got.ran, got.scores, got.provider_id) == (False, None, None)
    assert got.attempts[-1] == {"id": "rerank-a", "verdict": "not_tried", "reason": "budget spent"}
    assert [a["verdict"] for a in got.attempts] == ["ran"] * 3 + ["not_tried"]


@pytest.mark.parametrize("kwargs, last, scored", [
    pytest.param({"cost": 7.0}, "rerank-a not_tried: the next request may need 7.00s", 40,
                 id="too-slow-for-the-pool"),
    pytest.param({"fail_at": 3}, "rerank-a failed: HTTP 503", 40, id="the-third-request-fails"),
    pytest.param({"fail_at": 1}, "rerank-a failed: HTTP 503", 0, id="the-first-request-fails")])
def test_a_pool_over_40_left_in_fused_order_is_logged_once_with_its_last_attempt_and_no_text(monkeypatch, clock,
                                                                                            caplog, kwargs, last,
                                                                                            scored):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        body = _search(monkeypatch, _Reranker(clock, **kwargs), 100)
    _assert_fused_order(body, 50)
    lines = _log_lines(caplog)
    assert len(lines) == 1, lines
    assert "100 documents stays in fused order" in lines[0] and last in lines[0], lines[0]
    assert f", {scored} scored before it stopped;" in lines[0], lines[0]
    assert QUERY not in lines[0] and re.search(r"document \d", lines[0]) is None, "a query or a document is in the log"


@pytest.mark.parametrize("n, kwargs, ran", [
    pytest.param(100, {}, True, id="reranked"),
    pytest.param(100, {"cost": 3.0}, True, id="reranked-at-3-s-per-20"),
    pytest.param(20, {"fail_at": 1}, False, id="one-request-of-20-fails")])
def test_nothing_is_logged_for_a_pool_that_was_reranked_or_for_one_request_that_failed(monkeypatch, clock, caplog, n,
                                                                                      kwargs, ran):
    """Controls: these pass before the change too. A pool of 20 or fewer is the one request it always was."""
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        body = _search(monkeypatch, _Reranker(clock, **kwargs), n, k=min(n, 50))
    assert body["arms"]["rerank"]["ran"] is ran
    assert _log_lines(caplog) == []


def _declare(monkeypatch, *hosts) -> None:
    """Rerank providers in this order, one per (id, model host), with no cooldown left from another test."""
    monkeypatch.setattr(registry, "declared", lambda: (
        [registry.Provider(id=pid, kind="rerank", base_url=host.base_url) for pid, host in hosts], []))
    providers.forget()


def _scripted(**kw) -> FakeModelHost:
    """A model host on 127.0.0.1 (tests/fixtures/meshsem_fake.py) that answers this file's scores."""
    host = FakeModelHost(**kw)
    host.rerank_table.update({(QUERY, _text(i)): _score(_text(i)) for i in range(100)})
    return host


def _sent(host) -> list[int]:
    return [len(p["documents"]) for p in host.rerank_requests()]


def test_through_the_real_provider_call_with_no_reranker_declared_nothing_is_asked_or_logged(monkeypatch, clock, caplog):
    """providers.rerank answers with no attempt at all. The pool stays in fused order, and that is not a line in the
    log for every search of a server that has no reranker. A control: it passes before the change too."""
    _declare(monkeypatch)
    try:
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            body = _search(monkeypatch, None, 100)
        _assert_fused_order(body, 50)
        assert _log_lines(caplog) == []
    finally:
        providers.forget()


def test_through_the_real_provider_call_one_reranker_gets_requests_of_20_and_a_failed_one_stops_the_pool(monkeypatch,
                                                                                                       clock):
    """providers.rerank itself, over HTTP, against ONE declared model host: five requests of 20, every document once, in
    pool order. Then the host answers 503 from the third request of the second search on: an answer, so no cooldown
    starts, the pool stays in fused order, and nothing is asked after the request that failed."""
    host = _scripted()
    try:
        _declare(monkeypatch, ("only", host))
        body = _search(monkeypatch, None, 100)
        sent = host.rerank_requests()
        assert [(len(p["documents"]), p["top_n"]) for p in sent] == [(20, 20)] * 5
        assert [d for p in sent for d in p["documents"]] == [_text(i) for i in range(100)]
        _assert_reranked(body, 100, 50, "only")

        host.rerank_fail_after = len(sent) + 2           # two more requests are answered, then every one gets 503
        body = _search(monkeypatch, None, 100)
        assert _sent(host)[len(sent):] == [20, 20, 20]
        _assert_fused_order(body, 50)
    finally:
        providers.forget()
        host.close()


def test_through_the_real_provider_call_two_rerankers_keep_the_single_request_and_its_failover(monkeypatch, clock):
    """Two model hosts declared: the pool is ONE request, the call it was before the chunking, so its failover stays.
    The first declared host answers 503 to everything, and the second scores the whole pool. (The case where the first
    is too SLOW for the pool is the next test.)"""
    first, second = _scripted(rerank="down"), _scripted()
    try:
        _declare(monkeypatch, ("first", first), ("second", second))
        body = _search(monkeypatch, None, 100)
        assert _sent(first) == [100]
        assert _sent(second) == [100]
        _assert_reranked(body, 100, 50, "second")
    finally:
        providers.forget()
        first.close()
        second.close()


def _slow_transport(monkeypatch, clock, host, cost: float) -> None:
    """Under the real providers.rerank, the transport of a reranker that takes `cost` seconds per 20 documents on the
    fake clock. A request given at least the time it needs goes to `host` as it is, and the clock moves by that
    time. A request given less is one the real transport times out: it goes to the host while the host answers
    nothing, with 0.2 real seconds standing for the time it was given, so the failure is the transport's own
    (ProviderUnreachable), and the clock moves by the time it was given."""
    real = providers.post_content

    def post(provider, path, payload, timeout, **kw):
        needs = cost * len(payload["documents"]) / 20
        if needs <= timeout:
            clock.now += needs
            return real(provider, path, payload, timeout, **kw)
        clock.now += timeout
        host.rerank_mode = "hang"
        try:
            return real(provider, path, payload, 0.2, **kw)
        finally:
            host.rerank_mode = "good"

    monkeypatch.setattr(providers, "post_content", post)


def _slow_transports(monkeypatch, clock, slow: dict) -> None:
    """_slow_transport with a cost for each provider: `slow` maps a provider id to (its host, seconds per 20
    documents)."""
    real = providers.post_content

    def post(provider, path, payload, timeout, **kw):
        host, cost = slow[provider.id]
        needs = cost * len(payload["documents"]) / 20
        if needs <= timeout:
            clock.now += needs
            return real(provider, path, payload, timeout, **kw)
        clock.now += timeout
        host.rerank_mode = "hang"
        try:
            return real(provider, path, payload, 0.2, **kw)
        finally:
            host.rerank_mode = "good"

    monkeypatch.setattr(providers, "post_content", post)


def test_through_the_real_provider_call_a_first_reranker_too_slow_for_the_pool_fails_over_to_the_second(monkeypatch,
                                                                                                       clock):
    """The Codex read of #751: the first declared reranker takes 7 s per 20 documents, the second 0.2 s. As one request,
    the first times out at 15 s and the second scores all 100 in what is left. Chunked and pinned to the first, two
    requests would run on it, the third would not be sent, and the pool would stay in fused order on every search, with
    no cooldown to send the next search to the second."""
    first, second = _scripted(), _scripted()
    try:
        _declare(monkeypatch, ("first", first), ("second", second))
        _slow_transports(monkeypatch, clock, {"first": (first, 7.0), "second": (second, 0.2)})
        body = _search(monkeypatch, None, 100)
        assert _sent(second) == [100]
        _assert_reranked(body, 100, 50, "second")
        after = providers.rerank(QUERY, [_text(0)], provider_ids={"first"})
        assert [a["verdict"] for a in after.attempts] == ["not_tried"], after.attempts
        assert after.attempts[0]["reason"].startswith("cooling down"), after.attempts
    finally:
        providers.forget()
        first.close()
        second.close()


def test_through_the_real_provider_call_a_reranker_too_slow_for_the_pool_does_not_start_the_cooldown(monkeypatch, clock):
    """7 s per 20 documents. The search sends two requests, does not send the third with 6 s left, and leaves the pool
    in fused order, so no request timed out, and the next rerank in the process is still sent to the reranker. THE CONTROL, in the same process and over the same
    transport: the single request of 100 the search made before does time out, and the rerank after it is not sent."""
    host = _scripted()
    try:
        _declare(monkeypatch, ("slow", host))
        _slow_transport(monkeypatch, clock, host, 7.0)
        body = _search(monkeypatch, None, 100)
        after = providers.rerank(QUERY, [_text(0)])
        assert after.ran and [a["verdict"] for a in after.attempts] == ["ran"], (
            "the search left the reranker cooling down", after.attempts)
        assert _sent(host) == [20, 20, 1], "two requests of the search, then the small rerank"
        _assert_fused_order(body, 50)

        whole = providers.rerank(QUERY, [_text(i) for i in range(100)])
        assert not whole.ran and [a["verdict"] for a in whole.attempts] == ["failed"], whole.attempts
        skipped = providers.rerank(QUERY, [_text(0)])
        assert not skipped.ran and [a["verdict"] for a in skipped.attempts] == ["not_tried"], skipped.attempts
        assert skipped.attempts[0]["reason"].startswith("cooling down"), skipped.attempts
    finally:
        providers.forget()
        host.close()


@pytest.mark.parametrize("n, rerankers", [(1, 1), (20, 1), (21, 1), (40, 1), (100, 2), (100, 3), (100, 0)])
def test_40_documents_or_fewer_or_not_one_reranker_are_one_request_with_the_arguments_the_single_call_had(
        monkeypatch, clock, n, rerankers):
    """The control: before chunking the call was providers.rerank(q, texts), two positional arguments and no budget or
    provider of its own. A pool of RERANK_ONE_REQUEST_MAX (40) or fewer still is, and so is a pool of any size unless
    exactly one reranker is eligible: with two or more the single request keeps its failover (the real call, above),
    and with none it asks nothing. Every case passes on the old call site too."""
    rr = _Reranker(clock)
    k = min(n, 50)
    body = _search(monkeypatch, rr, n, k=k, rerankers=rerankers)
    assert rr.calls == [((QUERY, [_text(i) for i in range(n)]), {})]
    _assert_reranked(body, n, k, "rerank-a")


def test_a_pool_of_40_whose_first_request_waited_is_reranked_as_the_single_request_did(monkeypatch, clock):
    """The Codex read of #751: 40 documents, k=10, a 9 s queue wait on 4.4 s of work. Split in two, the first
    request took 11.2 s, the second was not sent with 8.8 s left, and document 30, the best score, fell out of the top
    10. As one request it takes 13.4 s of the 15 and is reranked."""
    rr = _Reranker(clock, cost=[13.4])
    body = _search(monkeypatch, rr, 40, k=10)
    assert rr.sizes() == [40] and rr.timed_out == 0
    _assert_reranked(body, 40, 10, "rerank-a")
    assert body["hits"][0]["text"] == _text(30)
