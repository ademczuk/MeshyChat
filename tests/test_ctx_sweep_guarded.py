"""The transcript-context orphan sweep is optional housekeeping that can never take the walk's time (19 Nov 2026).
Database-free.

WHY. On production from Sat 14 Nov 2026 (time withheld), ctx_embed_catch_up failed on every tick with QueryCanceled after
30 s inside _sweep_orphans (its anti-join over mesh_ctx_vectors, 933k rows and 4.6 GB). The tick rolled back whole,
swept_at with it, so the sweep was due again next tick and the walk behind it never ran: on Thu 19 Nov the index was
6,114 manifests behind and transcript search found nothing newer than 14 Nov.

WHAT IS PINNED, with a fake connection, cursor and clock (tests/test_ctx_index_job.py has the walk against Postgres):
  * one housekeeping window (SWEEP_TIMEOUT_MS, never more than a third of the tick's time left): the sweep gets it less
    COOLDOWN_LIMIT_MS, the cool-down mark the rest; every sweep statement first gets the time left as its limit;
  * under MIN_SWEEP_S of window, or with a message locale that cannot tell a timeout from a cancel, no SQL runs and
    nothing is marked;
  * the sweep's due check comes first and takes no lock; its space lock is TRIED, and a writer holding it skips the
    sweep with no mark;
  * a sweep out of time is rolled back alone and marked inside what is left of the window (a 1.9 s mark in a 1 s
    window gets a 1 s limit), and a mark with too little time left is not attempted;
  * an explicit cancel and a lock timeout of the sweep stand; a lock timeout of the mark is logged;
  * the timeout test reads the exact message.
"""
from __future__ import annotations

import contextlib
import logging

import psycopg
import pytest

from apps.meshsem import ctxjob

TIMEOUT_MSG = "canceling statement due to statement timeout"
USER_MSG = "canceling statement due to user request"


class _Space:
    name = "space-test"


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class _Cur:
    """Records statements; `cost` maps a statement prefix to seconds it moves the clock; `raise_on` maps a prefix to
    an exception raised by that statement; `row` overrides fetchone's answer."""

    def __init__(self, log, clock, cost=None, raise_on=None, **row):
        self.log, self.clock = log, clock
        self.cost, self.raise_on = cost or {}, raise_on or {}
        self.row = {"was": "30s", "was_lock": "0", "lc": "en_US.utf8", "due": True, "got": True,
                    "kept_seqs": None, "kept_at": None, "live": []}
        self.row.update(row)
        self.rowcount = 0

    def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        self.log.append(("sql", flat, params))
        for prefix, exc in self.raise_on.items():
            if flat.startswith(prefix):
                raise exc
        for prefix, seconds in self.cost.items():
            if flat.startswith(prefix):
                self.clock.now += seconds

    def fetchone(self):
        return dict(self.row)


class _Conn:
    def __init__(self, log):
        self.log = log

    @contextlib.contextmanager
    def transaction(self):
        self.log.append(("savepoint",))
        try:
            yield
        except BaseException as exc:
            self.log.append(("rollback to savepoint", type(exc).__name__))
            raise
        self.log.append(("release savepoint",))


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(ctxjob, "_now", c)
    return c


def _sql(log):
    return [e[1] for e in log if e[0] == "sql"]


def _limits(log):
    """The sweep's per-statement limits (_sweep_limit): one set_config of statement_timeout alone."""
    return [e[2][0] for e in log if e[0] == "sql" and e[1].startswith("SELECT set_config('statement_timeout'")
            and "lock_timeout" not in e[1]]


RESTORE = " ".join(ctxjob._RESTORE_LIMITS.split())
OPEN = " ".join(ctxjob._OPEN_WINDOW.split())


def _marks(log):
    return [e for e in log if e[0] == "sql" and "INSERT INTO ctx_index_state (space, swept_at)" in e[1]]


def _mark_limit(log):
    for e in log:
        if e[0] == "sql" and e[1].startswith("SELECT set_config('statement_timeout', %s, true), set_config("):
            return e[2]
    return None


def test_every_sweep_statement_first_gets_the_time_left_and_the_mark_keeps_its_reserve(clock):
    log = []
    cur = _Cur(log, clock, cost={"DELETE FROM mesh_ctx_vectors": 3.0})
    assert ctxjob._sweep_guarded(_Conn(log), cur, _Space(), deadline=None) == 0
    statements = _sql(log)
    work = [s for s in statements if not s.startswith("SELECT set_config") and s != OPEN]
    for w in work:
        assert statements[statements.index(w) - 1].startswith("SELECT set_config('statement_timeout'"), w[:60]
    limits = [int(x) for x in _limits(log)]
    assert limits[0] == ctxjob.SWEEP_TIMEOUT_MS - ctxjob.COOLDOWN_LIMIT_MS, "the mark's reserve comes off the sweep"
    assert limits == sorted(limits, reverse=True) and min(limits) <= limits[0] - 3000
    assert statements[-1] == RESTORE and log[-2][2] == ("30s", "0"), "the limits read on entry come back"


def test_the_window_is_never_more_than_a_third_of_the_ticks_time_left(clock):
    assert ctxjob._sweep_budget(None) == ctxjob.SWEEP_TIMEOUT_MS / 1000.0
    assert ctxjob._sweep_budget(clock.now + 6.0) == pytest.approx(2.0)
    assert ctxjob._sweep_budget(clock.now - 1.0) == 0.0


def test_a_window_too_short_runs_no_sql_and_marks_nothing(clock):
    log = []
    assert ctxjob._sweep_guarded(_Conn(log), _Cur(log, clock), _Space(), deadline=clock.now + 1.2) == 0
    assert log == [], "no housekeeping SQL at all, so no cool-down for work that never ran"


@pytest.mark.parametrize("lc", ["de_DE.UTF-8", "fr_FR.utf8", "", None])
def test_a_locale_that_cannot_tell_a_timeout_from_a_cancel_skips_housekeeping(clock, caplog, lc):
    log = []
    with caplog.at_level(logging.WARNING, logger="meshychat.meshsem.ctxjob"):
        assert ctxjob._sweep_guarded(_Conn(log), _Cur(log, clock, lc=lc), _Space()) == 0
    assert not any(s.startswith("DELETE") or "advisory" in s for s in _sql(log)) and not _marks(log)
    assert RESTORE not in _sql(log), "the skip runs no statement under the reduced limit"
    assert log[-1] == ("rollback to savepoint", "_SweepSkipped"), "the savepoint takes the window's limit back"
    assert "lc_messages" in caplog.text


@pytest.mark.parametrize("lc", ["C", "POSIX", "C.UTF-8", "en_US.utf8", "en_GB.UTF-8"])
def test_c_and_english_locales_are_accepted(lc):
    assert ctxjob._locale_ok(lc)


def test_not_due_returns_before_any_lock(clock):
    log = []
    assert ctxjob._sweep_guarded(_Conn(log), _Cur(log, clock, due=False), _Space()) == 0
    assert not any("advisory" in s for s in _sql(log)), "a sweep in its cool-down must not touch the space lock"


def test_a_writer_holding_the_space_lock_skips_the_sweep_without_a_mark(clock, caplog):
    log = []
    with caplog.at_level(logging.INFO, logger="meshychat.meshsem.ctxjob"):
        assert ctxjob._sweep_guarded(_Conn(log), _Cur(log, clock, got=False), _Space()) == 0
    assert any("pg_try_advisory_xact_lock" in s for s in _sql(log)), "tried, never waited for"
    assert not any(s.startswith("SELECT pg_advisory_xact_lock") for s in _sql(log))
    assert not _marks(log) and not any(s.startswith("DELETE") for s in _sql(log))
    assert "held by a writer" in caplog.text


@pytest.mark.parametrize("how,expect_ms", [("statement limit", 2000), ("no time left", 1500)])
def test_a_sweep_out_of_time_is_rolled_back_alone_and_marked_inside_the_window(clock, caplog, how, expect_ms):
    log = []
    if how == "statement limit":
        cur = _Cur(log, clock, raise_on={"DELETE FROM mesh_ctx_vectors": psycopg.errors.QueryCanceled(TIMEOUT_MSG)})
    else:
        cur = _Cur(log, clock, cost={"DELETE FROM mesh_ctx_vectors": 6.5})     # past the sweep's 6 s share
    with caplog.at_level(logging.WARNING, logger="meshychat.meshsem.ctxjob"):
        assert ctxjob._sweep_guarded(_Conn(log), cur, _Space()) == 0
    assert len([e for e in log if e[0] == "rollback to savepoint"]) == 1
    assert len(_marks(log)) == 1
    assert _mark_limit(log) == (str(expect_ms), str(expect_ms)), "the mark's statement and lock wait share its limit"
    assert "ran out of its" in caplog.text
    if how == "no time left":
        assert not any(s.startswith("DELETE FROM mesh_ctx_lexical") for s in _sql(log)), "no statement past the budget"


def test_a_short_window_gives_a_slow_mark_only_the_time_left(clock):
    # deadline 3 s away: window 1 s, too short to keep a mark reserve; the sweep is cut at once; a mark that would
    # take 1.9 s gets a 1 s limit, so Postgres ends it inside the window.
    log = []
    cur = _Cur(log, clock, raise_on={"DELETE FROM mesh_ctx_vectors": psycopg.errors.QueryCanceled(TIMEOUT_MSG)},
               cost={"INSERT INTO ctx_index_state (space, swept_at)": 1.9})
    assert ctxjob._sweep_guarded(_Conn(log), cur, _Space(), deadline=clock.now + 3.0) == 0
    assert _mark_limit(log) == ("1000", "1000")


def test_a_mark_with_too_little_time_left_is_not_attempted(clock, caplog):
    log = []
    cur = _Cur(log, clock, cost={"DELETE FROM mesh_ctx_vectors": 7.9})       # 0.1 s left of the 8 s window
    with caplog.at_level(logging.WARNING, logger="meshychat.meshsem.ctxjob"):
        assert ctxjob._sweep_guarded(_Conn(log), cur, _Space()) == 0
    assert not _marks(log) and "no time left for its cool-down mark" in caplog.text


@pytest.mark.parametrize("exc", [psycopg.errors.LockNotAvailable("lock timeout"),
                                 psycopg.errors.QueryCanceled(TIMEOUT_MSG)])
def test_a_cool_down_mark_that_cannot_be_written_in_time_is_logged_not_raised(clock, caplog, exc):
    log = []
    cur = _Cur(log, clock, raise_on={"DELETE FROM mesh_ctx_vectors": psycopg.errors.QueryCanceled(TIMEOUT_MSG),
                                     "INSERT INTO ctx_index_state (space, swept_at)": exc})
    with caplog.at_level(logging.WARNING, logger="meshychat.meshsem.ctxjob"):
        assert ctxjob._sweep_guarded(_Conn(log), cur, _Space()) == 0
    assert "runs again next tick" in caplog.text
    assert len([e for e in log if e[0] == "rollback to savepoint"]) == 2


@pytest.mark.parametrize("exc", [psycopg.errors.QueryCanceled(USER_MSG), psycopg.errors.LockNotAvailable("lock")])
def test_an_explicit_cancel_or_a_lock_timeout_of_the_sweep_stands(clock, exc):
    log = []
    cur = _Cur(log, clock, raise_on={"DELETE FROM mesh_ctx_vectors": exc})
    with pytest.raises(type(exc)):
        ctxjob._sweep_guarded(_Conn(log), cur, _Space())
    assert not _marks(log), "a cancel or a lock timeout is not the sweep running out of its time: no cool-down"


@pytest.mark.parametrize("error", [psycopg.errors.DiskFull("no space"), ValueError("a bug in this code")])
def test_any_other_error_of_the_sweep_stands(clock, monkeypatch, error):
    log = []

    def fails(cur, space, until=None):
        raise error

    monkeypatch.setattr(ctxjob, "_sweep_orphans", fails)
    with pytest.raises(type(error)):
        ctxjob._sweep_guarded(_Conn(log), _Cur(log, clock), _Space())
    assert not _marks(log)


def test_the_timeout_test_reads_the_exact_message():
    assert ctxjob._statement_timed_out(psycopg.errors.QueryCanceled(TIMEOUT_MSG))
    assert not ctxjob._statement_timed_out(psycopg.errors.QueryCanceled(USER_MSG))


def test_catch_up_calls_the_guarded_sweep_with_its_deadline():
    import inspect
    src = inspect.getsource(ctxjob.catch_up)
    assert "_sweep_guarded(conn, cur, space, deadline)" in src and "_sweep_orphans(cur" not in src


def test_the_first_statement_of_housekeeping_reads_the_limits_and_locale_and_opens_the_window(clock):
    # codex-bxxxxx-cli 1d7241, codex-kxxx-cli 2b353d: one statement, no table and no lock, comes before the window: it
    # reads the current limits and the locale and sets the window. The locale is known before anything can time out.
    log = []
    ctxjob._sweep_guarded(_Conn(log), _Cur(log, clock), _Space(), deadline=None)
    assert log[0] == ("savepoint",)
    assert log[1] == ("sql", OPEN, (str(ctxjob.SWEEP_TIMEOUT_MS),))
    assert OPEN.startswith("WITH w AS MATERIALIZED (SELECT current_setting('statement_timeout')") and "lc_messages" in OPEN
    assert " FROM " not in OPEN.split("MATERIALIZED (", 1)[1].split(") SELECT", 1)[0], "the window statement reads no table"


def test_a_callers_own_session_limits_come_back_exactly(clock):
    # codex-kxxx-cli 2b353d: a caller's session-level SET statement_timeout / lock_timeout must survive the sweep.
    log = []
    ctxjob._sweep_guarded(_Conn(log), _Cur(log, clock, was="250ms", was_lock="75ms"), _Space())
    restores = [e for e in log if e[0] == "sql" and e[1] == RESTORE]
    assert restores and restores[-1][2] == ("250ms", "75ms")


def test_a_preflight_cut_by_the_inherited_limit_rolls_back_the_housekeeping_and_the_walk_goes_on(clock, caplog):
    log = []
    cur = _Cur(log, clock, raise_on={"WITH w AS MATERIALIZED": psycopg.errors.QueryCanceled(TIMEOUT_MSG)})
    with caplog.at_level(logging.WARNING, logger="meshychat.meshsem.ctxjob"):
        assert ctxjob._sweep_guarded(_Conn(log), cur, _Space()) == 0
    assert log[-1] == ("rollback to savepoint", "QueryCanceled")
    assert "housekeeping ran out of its" in caplog.text


def test_an_explicit_cancel_of_the_preflight_stands(clock):
    log = []
    cur = _Cur(log, clock, raise_on={"WITH w AS MATERIALIZED": psycopg.errors.QueryCanceled(USER_MSG)})
    with pytest.raises(psycopg.errors.QueryCanceled):
        ctxjob._sweep_guarded(_Conn(log), cur, _Space())


def test_the_restore_puts_back_what_was_read_not_the_start_values():
    assert "reset_val" not in ctxjob._RESTORE_LIMITS and ctxjob._RESTORE_LIMITS.count("%s") == 2
