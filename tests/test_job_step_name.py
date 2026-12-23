"""A failed background job says which fixed step it was in (29 Nov 2026).

ctx_embed_catch_up failed several times in a row with a statement timeout, and nothing recorded which step it was in. Now
a job says which step it is in (apps/jobs/step.py), never on the exception, and after a failure the runner adds it to
last_error and to its log line. Only fixed words that the job declares are stored, never query text, values, ids or
content. These tests use no database of their own.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "meshychat.settings")
import django  # noqa: E402

django.setup()

from apps.jobs import registry, runner  # noqa: E402
from apps.jobs import step as job_step  # noqa: E402
from apps.meshsem import ctxjob  # noqa: E402


class Boom(Exception):
    pass


DECLARED = frozenset({"select_manifests", "load_items"})


class _Sneaky(str):
    """Equal to a declared name, but printed as something else (Codex on 20c6b3f6)."""

    def __str__(self):
        return "a secret"

    __format__ = lambda self, _spec: "a secret"


class _OtherSet(frozenset):
    pass


# ============================================================ what the runner stores
def test_the_step_comes_after_the_type_and_before_the_message():
    message = "canceling [statement]: due to [step load_items] statement timeout"
    assert runner.error_text(Boom(message), runner.step_marker(DECLARED, None)) == "Boom: " + message, "CONTROL: no step, the same text as before"
    text = runner.error_text(Boom(message), runner.step_marker(DECLARED, "select_manifests"))
    assert text == "Boom:[step select_manifests] " + message
    assert text.split(":", 1)[0] == "Boom", "the error type is still everything before the first colon"
    stored = runner.error_text(Boom("x" * 5000), runner.step_marker(DECLARED, "load_items"))
    assert len(stored) == 2000 == runner.LAST_ERROR_MAX, "written out, so that a change of the limit is noticed"
    assert stored == ("Boom:[step load_items] " + "x" * 5000)[:2000]


@pytest.mark.parametrize("name", [
    "customer_notes", "kxxx", "state",                       # each has the right form, but this job doesn't declare it
    "SELECT 1", "Load_items", "", "load_items\n", "load_items]", b"load_items", 5, None, ["load_items"], _Sneaky("load_items"),
])
def test_only_a_name_the_job_declares_is_stored(name):
    assert runner.step_marker(DECLARED, name) == ""
    assert runner.step_marker(DECLARED, "load_items") == "[step load_items]", "CONTROL"


@pytest.mark.parametrize("steps", [
    {"load_items"}, ["load_items"], None, _OtherSet({"load_items"}), frozenset(), frozenset({_Sneaky("load_items")}),
    frozenset({"load_items", 5}), frozenset({"load_items", "Bad"}), frozenset({"load_items", _Sneaky("state")}),      # one bad name spoils the list
])
def test_only_an_exact_frozenset_of_exact_names_counts(steps):
    """Codex on 9d016e7e: a set can change after it was checked, and run_due can be given an object that was never checked."""
    assert runner.step_marker(steps, "load_items") == ""


@pytest.mark.parametrize("name", ["Load", "a" * 41, "", "two words", "seq5", "ok\n"])
def test_a_name_of_the_wrong_form_is_refused_twice(name):
    with pytest.raises(ValueError, match="step name"):
        _job(steps=frozenset({name}))
    assert runner.step_marker(frozenset({name}), name) == "", "and the runner refuses it too, if the registry never saw it"


def _job(run=lambda *_args: 0, **kwargs):
    return registry.Job(name="step_test", interval_secs=60, timeout_secs=1, jitter_frac=0.1, max_batch=1, run=run, **kwargs)


@pytest.mark.parametrize("steps", [{"load_items"}, ["load_items"], ("load_items",), _OtherSet({"load_items"}), None])
def test_a_job_must_declare_an_exact_frozenset(steps):
    assert _job(steps=frozenset({"a" * 40, "load_items"})).steps, "CONTROL: 40 letters is the limit"
    with pytest.raises(ValueError, match="must be a frozenset"):
        _job(steps=steps)
    for member in (_Sneaky("load_items"), 5):
        with pytest.raises(ValueError, match="step name"):
            _job(steps=frozenset({member}))


def test_the_longest_failure_line_fits_whole_with_the_longest_name_allowed():
    line = "x" * ctxjob.FAILURE_LINE_MAX
    for name in (max(ctxjob.STEPS, key=len), "a" * 40):
        text = runner.error_text(ctxjob.CtxJobFailed(line), runner.step_marker(frozenset({name}), name))
        assert text == f"CtxJobFailed:[step {name}] {line}", "nothing is missing"


# ============================================================ the step is never on the exception
class _Hostile(Exception):
    """Cancels the job if anything reads or writes its step, or asks for its class through the instance (Codex on
    9d016e7e). asyncio.CancelledError is not an Exception, so "except Exception" doesn't catch it."""
    touched: list = []

    def __getattribute__(self, name):
        if name in ("job_step", "__class__"):
            _Hostile.touched.append(("read", name))
            raise asyncio.CancelledError
        return super().__getattribute__(name)

    def __setattr__(self, name, value):
        _Hostile.touched.append(("write", name))
        raise asyncio.CancelledError


def test_the_hostile_exception_really_is_hostile(monkeypatch):
    monkeypatch.setattr(_Hostile, "touched", [])
    exc = _Hostile("CONTROL")
    with pytest.raises(asyncio.CancelledError):
        exc.job_step
    with pytest.raises(asyncio.CancelledError):
        exc.job_step = "state"
    with pytest.raises(asyncio.CancelledError):
        isinstance(exc, ctxjob.CtxJobFailed)
    assert _Hostile.touched == [("read", "job_step"), ("write", "job_step"), ("read", "__class__")]


def _run_due(monkeypatch, *jobs, claim=None):
    """run_due with stand-ins for the lease calls. Returns (what each release stored, the log lines, the outcomes)."""
    released, logged = [], []
    monkeypatch.setattr(runner.leases, "register", lambda *_args: None)
    monkeypatch.setattr(runner.leases, "claim", claim or (lambda *_args: SimpleNamespace(acquired=True, took_over_from=None)))
    monkeypatch.setattr(runner.leases, "read_state", lambda *_args: {})
    monkeypatch.setattr(runner.leases, "release", lambda *_args, **kwargs: released.append((kwargs["result"], kwargs["error"])) or True)
    monkeypatch.setattr(runner.log, "exception", lambda message, *args, **_kwargs: logged.append(message % args))
    outcomes = runner.run_due(lambda **_kwargs: SimpleNamespace(close=lambda: None), jobs=list(jobs), holder="test")
    return released, logged, outcomes


@pytest.mark.parametrize("kind", [Boom, _Hostile])
def test_the_failure_and_its_step_are_recorded_and_the_lease_is_freed(monkeypatch, kind):
    monkeypatch.setattr(_Hostile, "touched", [])

    def body(_conn, _job):
        job_step.at("load_items")
        raise kind("kept")

    released, logged, (outcome,) = _run_due(monkeypatch, _job(body, steps=DECLARED))
    stored = f"{kind.__name__}:[step load_items] kept"
    assert released == [("error", stored)] and outcome.error == stored
    assert logged == ["job step_test failed [step load_items]"], "the log and the stored text name the same step"
    assert _Hostile.touched == [], "nothing read or wrote the exception's step, or asked for its class through it"


def test_the_catch_up_job_passes_a_failure_on_untouched(monkeypatch):
    monkeypatch.setattr(_Hostile, "touched", [])
    original, got = _Hostile("the real failure"), None

    def fails(*_args, **_kwargs):
        raise original

    monkeypatch.setattr(ctxjob, "catch_up", fails)
    try:
        ctxjob.run_catch_up_job(None, SimpleNamespace(max_batch=1, timeout_secs=1))
    except _Hostile as exc:                                  # not pytest.raises, which may look at the exception
        got = exc
    assert got is original and _Hostile.touched == []


def test_a_message_can_not_imitate_a_step(monkeypatch):
    """Codex on 4c2c4c78: both of these used to be stored as "Boom: [step load_items] kept"."""
    def says_it(_conn, _job):
        job_step.at("load_items")
        raise Boom("kept")

    def imitates_it(_conn, _job):
        raise Boom("[step load_items] kept")

    released, _, _ = _run_due(monkeypatch, _job(says_it, steps=DECLARED), _job(imitates_it, steps=DECLARED))
    assert released == [("error", "Boom:[step load_items] kept"), ("error", "Boom: [step load_items] kept")]
    assert runner.error_text(Boom(""), "") == "Boom: ", "even an empty message has its space"


def test_a_job_that_runs_another_job_keeps_its_own_step(monkeypatch):
    """Codex on 4c2c4c78: they shared one value. Both names are declared by both jobs, so either could have been stored."""
    def inner(_conn, _job):
        job_step.at("select_manifests")
        raise Boom("inner")

    def outer(_conn, _job):
        job_step.at("load_items")
        runner.run_due(lambda **_kwargs: SimpleNamespace(close=lambda: None), jobs=[_job_inner], holder="inner")
        assert job_step.current() == "load_items"
        raise Boom("outer")

    _job_inner = _job(inner, steps=DECLARED)
    before = job_step.begin()
    try:
        job_step.at("state")
        released, _, _ = _run_due(monkeypatch, _job(outer, steps=DECLARED))
        assert job_step.current() == "state", "and the runner puts back what its own caller had"
    finally:
        job_step.end(before)
    assert released == [("error", "Boom:[step select_manifests] inner"), ("error", "Boom:[step load_items] outer")]


def test_a_list_that_can_not_be_read_stops_nothing_and_is_read_before_the_claim(monkeypatch):
    """Codex on 4c2c4c78: it stopped the whole pass, so later jobs never ran."""
    events = []

    class Loose(SimpleNamespace):
        @property
        def steps(self):
            events.append("steps")
            raise RuntimeError("it can't be read")

    def body(_conn, _job):
        job_step.at("load_items")
        raise Boom("kept")

    loose = Loose(name="loose", interval_secs=60, timeout_secs=1, jitter_frac=0.1, max_batch=1, lease_secs=8, run=body)
    claim = lambda *_args: events.append("claim") or SimpleNamespace(acquired=True, took_over_from=None)
    released, _, outcomes = _run_due(monkeypatch, loose, _job(body, steps=DECLARED), claim=claim)
    assert events == ["steps", "claim", "claim"]
    assert released == [("error", "Boom: kept"), ("error", "Boom:[step load_items] kept")] and len(outcomes) == 2


def test_no_job_reports_another_jobs_step(monkeypatch):
    def says_and_works(_conn, _job):
        job_step.at("load_items")
        return 0

    def fails_at_once(_conn, _job):
        raise Boom("kept")

    released, _, _ = _run_due(monkeypatch, _job(says_and_works, steps=DECLARED), _job(fails_at_once, steps=DECLARED))
    assert released == [("ok", None), ("error", "Boom: kept")]


def test_an_object_that_declares_no_steps_stores_none(monkeypatch):
    """run_due takes any list of jobs, so one may never have been through the registry's checks."""
    def body(_conn, _job):
        job_step.at("load_items")
        raise Boom("kept")

    loose = SimpleNamespace(name="loose", interval_secs=60, timeout_secs=1, jitter_frac=0.1, max_batch=1, lease_secs=8, run=body)
    assert _run_due(monkeypatch, loose)[0] == [("error", "Boom: kept")]


def test_each_thread_has_its_own_step():
    """Some jobs tick on a thread of their own. Both threads have set their step before either one reads it."""
    both_set, seen = threading.Barrier(2, timeout=30), {}

    def work(name):
        job_step.at(name)
        both_set.wait()
        seen[name] = job_step.current()

    job_step.begin()
    threads = [threading.Thread(target=work, args=(name,)) for name in ("load_items", "state")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert seen == {"load_items": "load_items", "state": "state"} and job_step.current() is None


# ============================================================ the names are fixed
def test_every_step_is_a_fixed_name_from_the_list():
    tree = ast.parse((ROOT / "apps" / "meshsem" / "ctxjob.py").read_text(encoding="utf-8"))
    said = [n.args for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "at" and isinstance(n.func.value, ast.Name) and n.func.value.id == "job_step"]
    assert said and all(len(args) == 1 and isinstance(args[0], ast.Constant) for args in said), "every at() is given a literal"
    assert {args[0].value for args in said} == ctxjob.STEPS, "each name that is set is in the list, and each name in the list is set"
    uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "job_step"]
    assert len(uses) == len(said), "and this file does nothing else with job_step"


def test_the_registered_job_declares_exactly_this_list():
    (job,) = [j for j in registry.JOBS if j.name == "ctx_embed_catch_up"]
    assert job.run is ctxjob.run_catch_up_job and job.steps is ctxjob.STEPS and type(ctxjob.STEPS) is frozenset
    for name in ctxjob.STEPS:
        assert runner.step_marker(job.steps, name) == f"[step {name}]", "the runner accepts every one of them"
    assert all(not j.steps for j in registry.JOBS if j is not job), "no other job declares any"


# ============================================================ each step, in the real order of a tick
class _Cursor:
    def __init__(self, fail, manifests):
        self.fail, self.manifests = fail, manifests

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, _params=None):
        if self.fail == "select" and sql is ctxjob._SELECT_MANIFESTS:
            raise Boom
        if self.fail == "write_state" and sql.startswith("UPDATE ctx_index_state SET watermark_seq = %s, stuck_seq"):
            raise Boom
        if self.fail == "gate" and "SET gate_open = FALSE" in sql:
            raise Boom
        if self.fail == "lexical" and sql.startswith("DELETE FROM mesh_ctx_lexical"):
            raise Boom

    def fetchall(self):
        return self.manifests

    def fetchone(self):
        return {"watermark_seq": 0, "walk_epoch": 0}


def _tick(monkeypatch, fail, *, manifests=True, todo=False, behind=False, gate_open=False, derivation=None, unreadable=False,
          real_replay=False, outage=None):
    """Run the real run_catch_up_job with stand-ins for what it calls. The one named by fail raises Boom. Afterwards,
    job_step.current() is what the runner would read."""
    job_step.begin()

    def stub(name, value=None):
        def call(*_args, **_kwargs):
            if fail == name:
                raise Boom
            return value() if callable(value) else value
        return call

    commits = []

    begins = []

    @contextlib.contextmanager
    def writer(_conn):
        begins.append(1)
        if fail == f"begin {len(begins)}":
            raise Boom
        yield
        commits.append(1)
        if fail == f"commit {len(commits)}":
            raise Boom

    def deadline():
        raise ctxjob._Deadline({})

    def no_provider():
        raise ctxjob.providers.EmbedUnavailable("none admitted", [])

    def items():
        if unreadable:
            raise ctxjob.Unreadable("a fixed reason")
        return ("seat", "src", 1, 1), []

    state = {"gate_open": gate_open, "lexical_derivation": ctxjob.lexical.DERIVATION if derivation is None else derivation,
             "watermark_seq": 0, "walk_epoch": 0}
    monkeypatch.setattr(ctxjob.rls, "projection_writer", writer)
    monkeypatch.setattr(ctxjob.store, "configured_space", stub("space", SimpleNamespace(name="step-test")))
    monkeypatch.setattr(ctxjob.store, "forbidden_rows_open", lambda: False)
    monkeypatch.setattr(ctxjob, "enabled", lambda: True)
    monkeypatch.setattr(ctxjob, "_yield_since", {})
    monkeypatch.setattr(ctxjob, "_deadline_stuck", {})
    for name, value in (("_check_config", "ns"), ("_sweep_guarded", 0), ("_mail_behind", behind), ("_ensure_state", state),
                        ("_load_items", items), ("_known", set), ("_reference", None if outage == "reference" else object), ("_plan", ([], [], [("d", "t")] if todo else [])),
                        ("_embed", deadline if fail == "_keep_vectors" else no_provider if outage == "embed" else dict), ("_keep_vectors", None), ("_space_lock", None),
                        ("_write_manifest", (0, 0)), ("turn_chunks", list), ("_commit_failure", 5), ("_replay", (0, "provider_unavailable" if outage == "replay" else None, 0))):
        if not (real_replay and name == "_replay"):
            monkeypatch.setattr(ctxjob, name, stub(name, value))
    if fail in ("Report", "early Report"):
        monkeypatch.setattr(ctxjob, "Report", stub(fail))
    rows = [{"seq": 5, "id": "x", "value": {}}] if manifests else []
    conn = SimpleNamespace(cursor=lambda **_kwargs: _Cursor(fail, rows))
    return ctxjob.run_catch_up_job(conn, SimpleNamespace(max_batch=8, timeout_secs=30.0))


@pytest.mark.parametrize("fail, step, kwargs", [
    ("space", "start", {}),
    ("begin 1", "read_begin", {}),
    ("_check_config", "settings", {}),
    ("_sweep_guarded", "orphan_sweep", {}),
    ("_mail_behind", "mail_check", {}),
    ("commit 1", "read_commit", {"behind": True}),           # it gave way to mail, and then its commit failed
    ("_ensure_state", "state", {}),
    ("gate", "gate_change", {"gate_open": True}),
    ("lexical", "rebuild_lexical", {"derivation": "another"}),
    ("select", "select_manifests", {}),
    ("_load_items", "load_items", {}),
    ("turn_chunks", "known_vectors", {}),                    # building the digests, before the query
    ("_known", "known_vectors", {}),
    ("commit 1", "read_commit", {}),
    ("_reference", "reference", {}),
    ("_plan", "plan", {}),
    ("_embed", "embed", {"todo": True}),
    ("_keep_vectors", "keep_vectors", {"todo": True}),
    ("begin 2", "write_begin", {}),
    ("_space_lock", "write_lock", {}),
    ("_write_manifest", "write_manifest", {}),
    ("write_state", "write_state", {}),
    ("commit 2", "write_commit", {}),
    ("_commit_failure", "record_failure", {"unreadable": True}),
    ("commit 2", "record_failure", {"unreadable": True}),    # the real commit after it
    ("_replay", "replay", {}),
    ("commit 2", "replay", {"manifests": False, "real_replay": True}),
    ("Report", "report", {}),
])
def test_a_failure_names_the_step_it_happened_in(monkeypatch, fail, step, kwargs):
    with pytest.raises(Boom) as got:
        _tick(monkeypatch, fail, **kwargs)
    assert job_step.current() == step and step in ctxjob.STEPS
    marker = runner.step_marker(ctxjob.STEPS, job_step.current())
    assert runner.error_text(got.value, marker).startswith(f"Boom:[step {step}]")


def test_a_report_that_fails_before_the_early_commit_is_not_blamed_on_it(monkeypatch):
    with pytest.raises(Boom) as got:
        _tick(monkeypatch, "early Report", behind=True)
    assert job_step.current() == "mail_check"


@pytest.mark.parametrize("outage, kwargs", [("reference", {"todo": True}), ("embed", {"todo": True}), ("replay", {"manifests": False})])
@pytest.mark.parametrize("overdue", [False, True])
def test_a_provider_outage_says_where_it_was_found(monkeypatch, outage, kwargs, overdue):
    """Codex on 20c6b3f6: the tick ends normally after an outage, and the job raised its error without a step."""
    if overdue:
        monkeypatch.setattr(ctxjob, "YIELD_MAX_S", -1)       # mail has been overdue for too long, so the tick walks anyway
    with pytest.raises(ctxjob.CtxJobFailed) as got:
        _tick(monkeypatch, None, outage=outage, behind=overdue, **kwargs)
    assert job_step.current() == outage
    assert ("has been overdue" in str(got.value)) is overdue and "no admitted embed provider" in str(got.value)


def test_an_overdue_tick_without_an_outage_says_report(monkeypatch):
    monkeypatch.setattr(ctxjob, "YIELD_MAX_S", -1)
    with pytest.raises(ctxjob.CtxJobFailed) as got:
        _tick(monkeypatch, None, manifests=False, behind=True)
    assert job_step.current() == "report" and "has been overdue" in str(got.value)


def test_a_later_failure_is_not_blamed_on_an_earlier_outage(monkeypatch):
    with pytest.raises(Boom) as got:
        _tick(monkeypatch, "_replay", outage="embed", todo=True)
    assert job_step.current() == "replay"


def test_every_step_in_the_list_is_tested_above():
    tested = {case[1] for case in test_a_failure_names_the_step_it_happened_in.pytestmark[0].args[1]}
    assert tested == ctxjob.STEPS


def test_a_tick_that_works_is_unchanged(monkeypatch):
    """CONTROL: with nothing failing, the same stand-ins finish a whole tick, so each failure above is the planted one."""
    result = _tick(monkeypatch, None)
    assert result.rows == 1, "one manifest was indexed"
    assert _tick(monkeypatch, None, unreadable=True).rows == 0
    assert _tick(monkeypatch, None, behind=True).rows == 0
