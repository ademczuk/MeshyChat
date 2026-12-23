"""Which step a background job is in, for its failure line.

The job says so here, and after a failure the runner reads it here. The step never travels on the exception: reading or
writing an exception's attribute can run any code, so it could lose the failure or bring data along (Codex on #697).

A ContextVar, because jobs also run on threads of their own: each thread has its own value.
"""
from __future__ import annotations

import re
from contextvars import ContextVar, Token

#: The form of every step name: fixed words in the source.
NAME = re.compile(r"[a-z_]{1,40}")
_now: ContextVar[str | None] = ContextVar("meshy_job_step", default=None)


def begin() -> Token:
    """The runner calls this before each job, so that no job reports an earlier job's step. Give the result to end()."""
    return _now.set(None)


def end(token: Token) -> None:
    """The runner calls this after each job, once it has read the step. It puts back what was there before begin(), so a
    job that runs another job keeps its own step."""
    _now.reset(token)


def at(name: str) -> None:
    """The job calls this just BEFORE each step. The runner stores only names the job has declared (Job.steps)."""
    _now.set(name)


def current() -> str | None:
    return _now.get()
