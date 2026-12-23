"""One tick: claim what is due, run it on its own connection, give it back.

E7, THE RULE THIS FILE EXISTS TO OBEY. "Background work never shares the request pool."
An hourly full-table audit on the request-serving pool with no yield and no timeout can
stall the fleet for 2.5 minutes every hour. So `run_due` takes a
CONNECTION FACTORY, never a connection. There is no parameter through which a caller can
hand it a live request's connection, which makes the rule structural instead of a line
in a docstring that a future caller has to read.

THE TIMEOUT IS THE DATABASE'S, NOT PYTHON'S. Each job body runs on a connection opened
with `statement_timeout` already set, so an overrunning query is cancelled by the server.
A Python-side wall-clock check cannot interrupt a blocking driver call; it can only
notice afterwards, which is exactly when the damage is done.

TWO CONNECTIONS PER CLAIMED JOB, ON PURPOSE. The control connection claims, heartbeats
and releases; the work connection runs the body under the tight timeout. Sharing one
would put release() under the job's timeout, so a job that times out would also fail to
record that it timed out, and the lease would lapse instead of being returned with its
error. The failure would then read as a crash rather than as a timeout.

EVERY CLAIMED LEASE GETS ONE RELEASE, unless something from its run may still be running on the server.
What is needed from a job is read before the claim. Between the claim and the release, an ordinary exception (opening or
closing the work connection, the job itself, its exception's own text, the delay) is recorded as this job's failure, or
only logged if the job was not affected. The pass goes on. All logging comes after the release, and an ordinary error
from it is ignored.

  * A BaseException that is not an Exception (KeyboardInterrupt, SystemExit, a cancellation) goes on up, and the lease is
    NOT released. psycopg tries to cancel the query. If that doesn't work in time, it closes the connection, and the query
    can run on until its statement_timeout. The lease outlives that timeout, so nobody starts the job again before then.
    The next claim then says that the holder did not release it, which is true.
  * If the release itself fails, that error goes on up too, after the job's failure is logged. It isn't tried again: if
    only the answer was lost, the lease is already free. Otherwise it runs out.
  * THE FIRST ONE WINS. While either of these is on its way up, nothing else that fails (the step reset, closing either
    connection, logging) may replace it.
  * If nothing else is on its way up, a KeyboardInterrupt or the like during the logging after a release goes on up, once
    the other lines are written. If it were ignored, `run_jobs --loop` would miss a request to stop.

ASSUMPTION: a job's exceptions come from our own code and its libraries. One whose text can't be read is handled. One whose
class runs code when its name is read, or whose text changes the job's step, is not.

LIMITS:
  * if the work connection is lost during a query, the lease is still released, although that query may run on. Holding
    it would change when jobs run again, so that is for a change of its own;
  * the takeover line also comes after the release. So it never names a job that kills this process on every run.
"""
from __future__ import annotations

import dataclasses
import logging
import socket
import os
import time
import uuid

from apps.jobs import leases, registry, schedule
from apps.jobs import step as job_step
from apps.jobs.result import TickResult

log = logging.getLogger(__name__)

#: The most characters of "<type>: <message>" kept in background_job_leases.last_error. A job that writes a long failure
#: line must fit it here (apps/meshsem/ctxjob.py FAILURE_LINE_MAX), or the end of the line is lost.
LAST_ERROR_MAX = 2000


def declared_steps(job):
    """The job's own list of step names. run_due can be given any object: if its list can't be read, it counts as
    declaring none, and the pass goes on. Read this before the lease is claimed."""
    try:
        return job.steps
    except Exception:
        return frozenset()


def step_marker(steps, name) -> str:
    """The text "[step <name>]" if the job declared this name, or an empty string. `steps` is the job's own list, and `name` is
    what the job said (apps/jobs/step.py). The whole list must be one the registry would accept: exactly a frozenset of
    exactly strs of the right form. Nothing here can run code that belongs to the job or to its exception."""
    if type(name) is not str or type(steps) is not frozenset:
        return ""
    if not all(type(declared) is str and job_step.NAME.fullmatch(declared) for declared in steps):
        return ""
    return f"[step {name}]" if name in steps else ""


def error_text(exc: BaseException, marker: str = "") -> str:
    """What last_error keeps: "<type>:[step <name>] <message>", or "<type>: <message>" without a step. The type ends at the
    first ":", as it always has. Only a real marker comes straight after that ":". A message always has a space before
    it, so it can't imitate one (Codex on #697). The marker comes first, so a long message can't push it past the limit.
    An exception's own text can raise. PostgreSQL can't store a NUL or half of a surrogate pair, and then the release would
    fail, so both are written as an escape."""
    name = type(exc).__name__
    try:
        text = f"{name}:{marker} {exc}"
    except Exception:
        text = f"{name}:{marker} (its message could not be read)"
    return text.replace("\0", "\\x00").encode("utf-8", "backslashreplace").decode("utf-8")[:LAST_ERROR_MAX]


def default_holder() -> str:
    """Identifies WHICH worker holds a lease, stably within a process.

    host and pid so a stuck lease can be traced to a machine and a process; a short
    random suffix because a pid is reused and two workers on one host can otherwise
    collide on a name and each believe it holds the other's lease.
    """
    return f"{socket.gethostname()}/{os.getpid()}/{uuid.uuid4().hex[:8]}"


@dataclasses.dataclass(frozen=True)
class Outcome:
    job: str
    claimed: bool
    result: str | None = None          #: "ok" | "error" | None when not claimed
    rows: int | None = None
    error: str | None = None
    took_over_from: str | None = None  #: set when this claim displaced a dead holder
    more_work_pending: bool = False    #: the body hit its bound or said it stopped early
    #: Seconds the body ran (monotonic), None when it was not claimed. The loop's log shows it for a slow body, so a
    #: pass that holds every other job can be named (10 Nov 2026: mesh_edges_catch_up, registered at 60 s, ran every
    #: 2 to 5 minutes on production and the log could not say which job held the pass).
    elapsed_s: float | None = None


#: When the delay itself can't be worked out. It has no jitter, because the jitter may be what failed.
FALLBACK_DELAY_SECS = 300.0

#: How soon a tick that reported more work pending is due again (jittered, E7). One
#: second, so "due again" means the next pass of the loop that ticks it (`run_jobs --loop`
#: every 30 s, `run_call_worker` every 5 s) rather than a tight loop of its own.
FOLLOW_UP_SECS = 1.0


def _read_body_result(value, job) -> tuple[int | None, bool]:
    """(rows, more_work_pending) from what a body returned (STATUS D18).

    A `TickResult` is the body's own answer and is read as given: only the body knows it
    stopped on a bound that is not rows read. A plain int keeps the original rule, rows
    at the declared bound means the log may hold more.
    """
    if isinstance(value, TickResult):
        return value.rows, bool(value.more_work_pending)
    return value, (value is not None and value >= job.max_batch)


@dataclasses.dataclass(frozen=True)
class _Settings:
    """What the runner needs from a job, read once BEFORE the claim. If something can't be read, no lease is held."""
    name: str
    lease_secs: int
    timeout_ms: int
    interval_secs: float
    jitter_frac: float
    max_batch: int
    steps: object

    @classmethod
    def read(cls, job) -> "_Settings":
        return cls(name=job.name, lease_secs=job.lease_secs, timeout_ms=int(job.timeout_secs * 1000),
                   interval_secs=job.interval_secs, jitter_frac=job.jitter_frac, max_batch=job.max_batch,
                   steps=declared_steps(job))


def _quietly(call, *args) -> None:
    """Make one clean-up call while another exception is on its way up, and let nothing replace that one."""
    try:
        call(*args)
    except BaseException:
        pass


def _attempt(call, *args) -> Exception | None:
    """Make one call when nothing is on its way up. Returns an ordinary error instead of raising it. Anything else is
    raised, so a request to stop isn't lost."""
    try:
        call(*args)
    except Exception as exc:
        return exc
    return None


def _elapsed(started: float) -> float | None:
    """Seconds since `started`, or None if the clock can't be read."""
    try:
        return round(time.monotonic() - started, 2)
    except Exception:
        return None


def _run_body(job, work, settings: _Settings) -> tuple[int | None, bool, Exception | None, str]:
    """(rows, more, its ordinary failure, that failure's step marker). Anything else it raises goes straight up."""
    token = job_step.begin()
    try:
        try:
            rows, more = _read_body_result(job.run(work, job), settings)
        except Exception as exc:
            # The step is read before anything touches the exception, and only once, so that the log and the stored text
            # say the same. The exception isn't kept in a variable here: its traceback holds this frame.
            return None, False, exc, step_marker(settings.steps, job_step.current())
        return rows, more, None, ""
    except BaseException:                                    # an interrupt, in the body or while reading the step
        _quietly(job_step.end, token)
        token = None
        raise
    finally:
        if token is not None:                                # nothing is on its way up
            _attempt(job_step.end, token)


def _log_run(name: str, holder: str, *, took_over_from, failure, marker: str, close_failure, held) -> BaseException | None:
    """Log what there is to say about one run, after its release. Every line is tried. Returns the first exception that is
    not an ordinary one, so that the caller decides about it."""
    lines = []
    if took_over_from is not None:
        # Not an error, and not silence either. A job taken over on every tick
        # is a job dying on every tick, and that must not read as healthy.
        lines.append((log.warning, "job %s: took over an EXPIRED lease from %s; the previous holder "
                                   "did not release it", (name, took_over_from), None))
    if failure is not None:
        lines.append((log.exception, "job %s failed%s", (name, " " + marker if marker else ""), failure))
    if close_failure is not None:
        lines.append((log.error, "job %s: closing its work connection failed", (name,), close_failure))
    if held is False:
        # We ran the body but no longer held the lease when we tried to give it
        # back, which means somebody else has already taken the job. Worth a
        # loud line: it is the observable symptom of a lease that is too short
        # for the work.
        lines.append((log.error, "job %s: released a lease we no longer held (holder=%s)", (name, holder), None))
    stop = None
    for write, message, args, exc_info in lines:
        try:
            write(message, *args, exc_info=exc_info)
        except Exception:
            pass
        except BaseException as exc:
            if stop is None:
                stop = exc
    return stop


def _next_delay(settings: _Settings, *, ok: bool, more: bool, prior_failures: int) -> float:
    if ok and more:
        # STATUS D18: a tick that reports more pending is due again at once (the
        # next pass of whatever loop ticks it), not a full interval later. Still
        # jittered (E7), and still one bounded batch per tick (B5): what changes is
        # how soon the next batch starts, never how big it is.
        return schedule.next_delay_secs(min(settings.interval_secs, FOLLOW_UP_SECS), settings.jitter_frac)
    if ok:
        return schedule.next_delay_secs(settings.interval_secs, settings.jitter_frac)
    return schedule.backoff_delay_secs(settings.interval_secs, prior_failures + 1, settings.jitter_frac)


def _run_claimed(control, connect, job, settings: _Settings, holder: str, claim) -> Outcome:
    """Run one job we hold the lease of, and release it once. See the top of this file for what goes on up instead."""
    name = settings.name
    rows, more, prior_failures = None, False, 0
    work = elapsed = failure = None
    marker = ""
    try:
        state = leases.read_state(control, name) or {}
        prior_failures = int(state.get("consecutive_failures") or 0)
        work = connect(statement_timeout_ms=settings.timeout_ms)
        started = time.monotonic()
        rows, more, failure, marker = _run_body(job, work, settings)
        elapsed = _elapsed(started)                          # in here, so that an interrupt still closes the connection
    except Exception as exc:
        failure = exc
    except BaseException:
        if work is not None:
            _quietly(work.close)
        raise                                                # and no release: the query may still be running

    # Before the release: closing also ends this session's locks, which the next run may need. A failed close doesn't
    # change the job's own result.
    close_failure = None if work is None else _attempt(work.close)
    try:
        delay = _next_delay(settings, ok=failure is None, more=more, prior_failures=prior_failures)
    except Exception as exc:
        delay = FALLBACK_DELAY_SECS
        if failure is None:                                  # not "failure or exc", which could run the exception's code
            failure = exc
    result = "ok" if failure is None else "error"
    # Type plus message: a bare message loses whether this was a timeout,
    # a programming error, or the database refusing.
    error = None if failure is None else error_text(failure, marker)

    told = {"took_over_from": claim.took_over_from, "failure": failure, "marker": marker, "close_failure": close_failure}
    failure = close_failure = None                           # their tracebacks can hold this frame, and so the connection
    try:
        held = leases.release(control, name, holder, delay_secs=delay, result=result, error=error)
    except BaseException:
        _quietly(lambda: _log_run(name, holder, **told, held=None))
        told.clear()
        raise
    stop = _log_run(name, holder, **told, held=held)
    told.clear()
    if stop is not None:
        raise stop

    return Outcome(
        job=name, claimed=True, result=result, rows=rows, error=error,
        took_over_from=claim.took_over_from,
        more_work_pending=(result == "ok" and more),
        elapsed_s=elapsed,
    )


def run_due(connect, *, jobs=None, holder: str | None = None) -> list[Outcome]:
    """Run every registered job that is due. Returns one Outcome per job, always.

    An Outcome for a job that was NOT claimed is included rather than omitted, so a
    caller can tell "checked, not due" apart from "never looked at it". An empty list
    would be indistinguishable from a registry that failed to load.
    """
    jobs = registry.JOBS if jobs is None else jobs
    holder = holder or default_holder()
    outcomes: list[Outcome] = []

    control = connect()
    try:
        for job in jobs:
            settings = _Settings.read(job)                   # before the claim
            leases.register(control, settings.name)
            claim = leases.claim(control, settings.name, holder, settings.lease_secs)
            if claim.acquired:
                outcomes.append(_run_claimed(control, connect, job, settings, holder, claim))
            else:
                outcomes.append(Outcome(job=settings.name, claimed=False))
    except BaseException:
        _quietly(control.close)
        raise
    control.close()
    return outcomes
