"""A claimed lease is released once, whatever goes wrong, unless the job's query may still be running (apps/jobs/runner.py).

Before this, an error between the claim and the release (opening or closing the work connection, the text of the job's own
exception, logging it) left the lease held until it ran out. It also ended the pass, so later jobs didn't run.

The first tests use stand-ins for the lease calls and the connections. The last ones use the test database.

Run:  .venv/Scripts/python.exe -m pytest tests/test_job_lease_release.py -q
"""
from __future__ import annotations

import asyncio
import gc
import logging
import os
import sys
import uuid
import weakref
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from apps.jobs import leases, registry, runner               # noqa: E402
from apps.jobs import step as job_step                       # noqa: E402

DSN = os.environ.get("MESHY_TEST_DSN",
                     "postgresql://meshychat_owner:change-me@127.0.0.1:5434/meshy_django")


class Boom(Exception):
    pass


class Stop(BaseException):
    """Stands in for a KeyboardInterrupt that must NOT come out. If it does, pytest reports a failed test. A real one
    would end the whole test run."""


class Unreadable(Exception):
    def __str__(self):
        raise ValueError("its text can't be read")


class NotText(Exception):
    def __str__(self):
        return 5


def _job(name, body):
    return registry.Job(name=name, interval_secs=60, timeout_secs=1, jitter_frac=0.1, max_batch=5, run=body,
                        steps=frozenset({"load_items"}))


class _Work:
    def __init__(self, close):
        self.close = close


class Bench:
    """run_due with stand-ins. `events` is what happened, in order. Each step named in `fails` raises its exception once."""

    def __init__(self, monkeypatch, *, fails=None, took_over_from=None, held=True, keep_errors=True):
        self.events, self.released, self.logged, self.failures_seen = [], [], [], []
        self.fails, self.keep_errors = dict(fails or {}), keep_errors
        takeovers = [took_over_from]
        for name, fake in {
            "register": lambda *_args: None,
            "claim": lambda *_args: self.step("claim") or SimpleNamespace(
                acquired=True, took_over_from=takeovers.pop() if takeovers else None),
            "read_state": lambda *_args: self.step("read_state") or {"consecutive_failures": 3},
            "release": self.release(held),
        }.items():
            monkeypatch.setattr(runner.leases, name, fake)
        for level in ("warning", "exception", "error"):
            monkeypatch.setattr(runner.log, level, self.log(level))
        self.clock_reads, real_end = 0, job_step.end
        monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=self.clock))
        monkeypatch.setattr(runner.job_step, "end", lambda token: real_end(token) or self.fail("step end"))
        monkeypatch.setattr(runner.schedule, "next_delay_secs", lambda *_args: self.step("delay") or 60.0)
        monkeypatch.setattr(runner.schedule, "backoff_delay_secs",
                            lambda _interval, failures, _jitter: self.failures_seen.append(failures) or self.step("delay") or 120.0)

    def step(self, name):
        self.events.append(name)
        self.fail(name)

    def fail(self, name):
        exc = self.fails.pop(name, None)
        if exc is not None:
            raise exc

    def clock(self):
        """Read once before the body and once after it. "clock" is the second one."""
        self.clock_reads += 1
        if self.clock_reads % 2 == 0:
            self.fail("clock")
        return float(self.clock_reads)

    def release(self, held):
        def fake(_control, name, _holder, *, delay_secs, result, error=None):
            self.released.append((name, result, error, delay_secs))
            self.step("release")
            return held
        return fake

    def log(self, level):
        def fake(message, *args, exc_info=None):
            self.logged.append((level, message % args, exc_info if self.keep_errors else None))
            self.step("log " + level)
        return fake

    def connect(self, **kwargs):
        if "statement_timeout_ms" not in kwargs:
            return SimpleNamespace(close=lambda: self.step("control closed"))
        assert kwargs == {"statement_timeout_ms": 1000}
        self.step("connect")
        return _Work(lambda: self.step("close"))

    def run(self, *bodies):
        return runner.run_due(self.connect, jobs=[_job(f"job{i}", body) for i, body in enumerate(bodies, 1)], holder="h")

    def body(self, exc=None):
        def body(_conn, _job):
            self.events.append("body")
            if exc is not None:
                raise exc
            return 0
        return body


@pytest.mark.parametrize("failing, raised, stored, delay", [
    (None, None, ("ok", None), 60.0),                                         # control: nothing fails
    ("log warning", None, ("ok", None), 60.0),
    ("read_state", None, ("error", "Boom: read_state"), 120.0),
    ("connect", None, ("error", "Boom: connect"), 120.0),
    ("clock", None, ("ok", None), 60.0),
    ("step end", None, ("ok", None), 60.0),
    ("close", None, ("ok", None), 60.0),
    ("delay", None, ("error", "Boom: delay"), runner.FALLBACK_DELAY_SECS),
    ("close", Boom("body"), ("error", "Boom: body"), 120.0),
    ("delay", Boom("body"), ("error", "Boom: body"), runner.FALLBACK_DELAY_SECS),
    ("log exception", Boom("body"), ("error", "Boom: body"), 120.0),
    (None, Unreadable(), ("error", "Unreadable: (its message could not be read)"), 120.0),
    (None, NotText(), ("error", "NotText: (its message could not be read)"), 120.0),
])
def test_whatever_fails_the_lease_is_released_once_and_the_next_job_runs(monkeypatch, failing, raised, stored, delay):
    bench = Bench(monkeypatch, fails={failing: Boom(failing)} if failing else None, took_over_from="dead")
    first, second = bench.run(bench.body(raised), bench.body())
    assert bench.released == [("job1", *stored, delay), ("job2", "ok", None, 60.0)]
    assert (first.result, first.error) == stored and second.result == "ok"
    assert not bench.fails, "control: the step that should fail was reached"
    assert bench.events.count("body") == (1 if failing in ("read_state", "connect") else 2)
    assert bench.logged[0][:2] == ("warning", "job job1: took over an EXPIRED lease from dead; "
                                              "the previous holder did not release it")
    assert bench.events[-1] == "control closed"


def test_the_order_and_what_is_logged(monkeypatch):
    raised = Boom("body")

    def body(_conn, _job):
        job_step.at("load_items")
        bench.events.append("body")
        raise raised

    bench = Bench(monkeypatch, fails={"close": Boom("close")}, took_over_from="dead", held=False)
    before = job_step.current()
    (outcome,) = bench.run(body)
    assert job_step.current() == before
    assert bench.events == ["claim", "read_state", "connect", "body", "close", "delay", "release",
                            "log warning", "log exception", "log error", "log error", "control closed"]
    assert outcome.error == "Boom:[step load_items] body" and outcome.elapsed_s == 1.0
    assert [(level, text) for level, text, _ in bench.logged[1:]] == [
        ("exception", "job job1 failed [step load_items]"),
        ("error", "job job1: closing its work connection failed"),
        ("error", "job job1: released a lease we no longer held (holder=h)")]
    assert bench.logged[1][2] is raised and str(bench.logged[2][2]) == "close"


@pytest.mark.parametrize("failing, failures", [("read_state", 1), ("connect", 4)])
def test_a_job_that_never_started_backs_off_and_has_no_time(monkeypatch, failing, failures):
    """read_state gives the number of earlier failures, so without it the backoff starts again at 1."""
    bench = Bench(monkeypatch, fails={failing: Boom(failing)})
    (outcome,) = bench.run(bench.body())
    assert bench.failures_seen == [failures] and outcome.elapsed_s is None and outcome.rows is None
    assert "close" not in bench.events, "there was no connection to close"


@pytest.mark.parametrize("site, line", [
    ("close", "job job1: closing its work connection failed"),
    ("lost lease", "job job1: released a lease we no longer held (holder=h)")])
def test_an_error_line_that_can_not_be_logged_changes_nothing(monkeypatch, site, line):
    fails = {"log error": Boom("log"), **({"close": Boom("close")} if site == "close" else {})}
    bench = Bench(monkeypatch, fails=fails, held=site != "lost lease")
    outcomes = bench.run(bench.body(), bench.body())
    assert not bench.fails and bench.logged[0][:2] == ("error", line), "control: that line was tried, and it failed"
    assert [o.result for o in outcomes] == ["ok", "ok"]
    assert [name for name, *_ in bench.released] == ["job1", "job2"]


def test_a_clock_that_can_not_be_read_only_loses_the_time(monkeypatch):
    bench = Bench(monkeypatch, fails={"clock": OSError("clock")})
    first, second = bench.run(bench.body(), bench.body())
    assert (first.result, first.elapsed_s) == ("ok", None) and (second.result, second.elapsed_s) == ("ok", 1.0)


@pytest.mark.parametrize("control_error", [None, Boom, Stop])
@pytest.mark.parametrize("log_error", [None, Boom, Stop, SystemExit])
@pytest.mark.parametrize("lost_kind", [Boom, KeyboardInterrupt])
def test_a_release_that_fails_goes_on_up_and_the_jobs_own_failure_is_logged(monkeypatch, lost_kind, log_error, control_error):
    raised, lost = Boom("body"), lost_kind("release")
    fails = {"release": lost, "close": Boom("close")}
    if log_error is not None:
        fails["log exception"] = log_error("log")
    if control_error is not None:
        fails["control closed"] = control_error("control")
    bench = Bench(monkeypatch, fails=fails)
    with pytest.raises(lost_kind) as got:
        bench.run(bench.body(raised), bench.body())
    assert got.value is lost and not bench.fails, "each of the others really failed, and none replaced it"
    assert [(level, text) for level, text, _ in bench.logged] == [
        ("exception", "job job1 failed"), ("error", "job job1: closing its work connection failed")], "both lines are tried"
    assert bench.logged[0][2] is raised
    assert len(bench.released) == 1 and bench.events.count("claim") == 1, "it is tried once, and the pass ends"
    assert bench.events[-1] == "control closed"


@pytest.mark.parametrize("control_fails", [False, True])
def test_a_stop_during_the_logging_is_not_lost(monkeypatch, control_fails):
    """Ctrl-C can arrive there. If it were ignored, run_jobs --loop would go on."""
    stop = KeyboardInterrupt("stop")
    fails = {"log exception": stop, "close": Boom("close"), "log error": SystemExit("a later one")}
    if control_fails:
        fails["control closed"] = Boom("control")
    bench = Bench(monkeypatch, fails=fails)
    with pytest.raises(KeyboardInterrupt) as got:
        bench.run(bench.body(Boom("body")), bench.body())
    assert got.value is stop and not bench.fails
    assert [name for name, *_ in bench.released] == ["job1"], "its lease was released first"
    assert bench.events[-4:] == ["release", "log exception", "log error", "control closed"], "the other line is still tried"


@pytest.mark.parametrize("raised", [None, Boom("body")])
def test_an_interrupt_while_the_time_is_read_still_closes_the_connection(monkeypatch, raised):
    stop = Stop("clock")
    bench = Bench(monkeypatch, fails={"clock": stop})
    with pytest.raises(Stop) as got:
        bench.run(bench.body(raised), bench.body())
    assert got.value is stop and bench.released == []
    assert bench.events == ["claim", "read_state", "connect", "body", "close", "control closed"]


@pytest.mark.parametrize("end_fails", [None, Boom, Stop])
def test_an_interrupt_while_the_step_is_read_still_puts_the_outer_step_back(monkeypatch, end_fails):
    stop = Stop("marker")

    def body(_conn, _job):
        job_step.at("load_items")
        raise Boom("body")

    bench = Bench(monkeypatch, fails={"marker": stop, **({"step end": end_fails("end")} if end_fails else {})})
    monkeypatch.setattr(runner, "step_marker", lambda *_args: bench.fail("marker") or "")
    outer = job_step.begin()
    try:
        job_step.at("outer_step")
        with pytest.raises(Stop) as got:
            bench.run(body, bench.body())
        assert job_step.current() == "outer_step"
    finally:
        job_step.end(outer)
    assert got.value is stop and bench.released == [] and not bench.fails
    assert bench.events == ["claim", "read_state", "connect", "close", "control closed"]


ALL = ("close", "clock", "step end", "control closed")


@pytest.mark.parametrize("where, second", [
    ((), Boom), *[(where, second) for where in [*[(w,) for w in ALL], ALL] for second in (Boom, Stop)]])
@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit, GeneratorExit, asyncio.CancelledError])
def test_an_interrupted_jobs_lease_is_not_released_on_purpose(monkeypatch, kind, where, second):
    """Its query may still be running on the server. The lease outlives the query's timeout."""
    raised = kind()

    def body(_conn, _job):
        job_step.at("load_items")
        raise raised

    bench = Bench(monkeypatch, fails={w: second(w) for w in where}, took_over_from="dead")
    before = job_step.current()
    with pytest.raises(kind) as got:
        bench.run(body, bench.body())
    assert got.value is raised, "nothing that fails afterwards can replace it"
    assert bench.released == [] and bench.logged == []
    assert bench.events == ["claim", "read_state", "connect", "close", "control closed"]
    assert set(bench.fails) <= {"clock"}, "the others were reached and failed; the clock isn't read any more"
    assert job_step.current() == before


@pytest.mark.parametrize("setting", ["name", "lease_secs", "timeout_secs", "interval_secs", "jitter_frac", "max_batch"])
def test_a_job_whose_settings_can_not_be_read_holds_no_lease(monkeypatch, setting):
    class Loose(SimpleNamespace):
        def __getattribute__(self, name):
            if name == setting:
                raise Boom(setting)
            return super().__getattribute__(name)

    bench = Bench(monkeypatch)
    loose = Loose(name="loose", interval_secs=60, timeout_secs=1, jitter_frac=0.1, max_batch=1, lease_secs=8, run=bench.body())
    with pytest.raises(Boom, match=setting):
        runner.run_due(bench.connect, jobs=[loose], holder="h")
    assert bench.events == ["control closed"], "nothing was claimed"


def test_the_failed_jobs_connection_is_not_kept_alive(monkeypatch):
    seen = []

    def body(conn, _job):
        seen.append(weakref.ref(conn))
        raise Boom("body")

    bench = Bench(monkeypatch, keep_errors=False)
    was_on = gc.isenabled()
    gc.disable()                                             # so only dropping the reference can free it
    try:
        bench.run(body)
        assert len(seen) == 1 and seen[0]() is None
    finally:
        if was_on:
            gc.enable()


@pytest.mark.parametrize("message, kept", [
    ("a\0b", "a\\x00b"), ("a\ud800b", "a\\ud800b"), ("plain", "plain"), ("gr\u00fc\u00df", "gr\u00fc\u00df")])
def test_the_text_can_always_be_stored(message, kept):
    assert runner.error_text(Boom(message), "[step load_items]") == f"Boom:[step load_items] {kept}"


def test_the_stored_text_still_has_its_limit():
    for text in ("\0", "\ud800", "x"):
        assert len(runner.error_text(Boom(text * 5000))) == runner.LAST_ERROR_MAX


# ------------------------------------------------------------------- with the test database

@pytest.fixture()
def conn():
    with psycopg.connect(DSN, autocommit=True) as c:
        yield c


@pytest.fixture()
def names(conn):
    found = ["test_release_" + uuid.uuid4().hex[:12] for _ in range(2)]
    yield found
    conn.execute("DELETE FROM background_job_leases WHERE job_name = ANY(%s)", (found,))


def _connect(**_kwargs):
    return psycopg.connect(DSN, autocommit=True)


def test_a_connection_that_can_not_be_opened_frees_the_lease_and_counts_as_a_failure(conn, names):
    refused = [Boom("no connection")]

    def connect(**kwargs):
        if kwargs and refused:
            raise refused.pop()
        return _connect()

    first, second = runner.run_due(connect, jobs=[_job(n, lambda _c, _j: 0) for n in names], holder="h")
    assert first.result == "error" and second.result == "ok"
    state = leases.read_state(conn, names[0])
    assert (state["holder"], state["leased_until"]) == (None, None)
    assert (state["last_result"], state["last_error"]) == ("error", "Boom: no connection")
    assert state["consecutive_failures"] == 1 and state["next_run_at"] > state["last_finished_at"]


@pytest.mark.parametrize("message", ["a\0b", "a\ud800b"])
def test_a_message_postgresql_can_not_store_still_frees_the_lease(conn, names, message, caplog):
    # The runner's log.exception carries the message into pytest's captured log. A lone surrogate there can't cross
    # pytest-xdist's UTF-8 wire between workers (execnet DumpError, INTERNALERROR, the whole parallel session ends), so
    # this test keeps that one logger's records out of the capture. It asserts on the lease row and the outcome only.
    caplog.set_level(logging.CRITICAL, logger=runner.log.name)
    with pytest.raises((psycopg.DataError, UnicodeEncodeError)):
        conn.execute("SELECT %s::text", (message,))          # control: as it is, it can't be sent

    def body(_conn, _job):
        raise Boom(message)

    (outcome,) = runner.run_due(_connect, jobs=[_job(names[0], body)], holder="h")
    state = leases.read_state(conn, names[0])
    assert state["holder"] is None and state["last_error"] == outcome.error
    assert outcome.error.startswith("Boom: a\\") and outcome.error.endswith("b")


def test_an_interrupted_jobs_lease_is_still_held_in_the_database(conn, names):
    def body(_conn, _job):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        runner.run_due(_connect, jobs=[_job(names[0], body)], holder="h")
    held, live = conn.execute("SELECT holder, leased_until > now() FROM background_job_leases WHERE job_name = %s",
                              (names[0],)).fetchone()
    assert (held, live) == ("h", True)
    assert not leases.claim(conn, names[0], "other", 5).acquired
