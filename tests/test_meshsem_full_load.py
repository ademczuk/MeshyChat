"""A FULL in-process index load runs its one statement under fullload.FULL_LOAD_TIMEOUT_MS, then restores the
transaction's own timeout; the incremental read keeps the request's (apps/meshsem/fullload.py).

7 Nov 2026: on a HQD short of memory the mail index's full load hit the request's 30 s statement timeout three times
(QueryCanceled on /v1/mesh/search and /v1/mesh/context), so the index never loaded and mail search stayed down.
No database here: a cursor that records statements stands in for Postgres."""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from apps.meshsem import fullload, graphsearch, lexical, search, spaces  # noqa: E402

T0 = dt.datetime(2026, 11, 7, 9, 0, tzinfo=dt.timezone.utc)


class _Cur:
    """Answers current_setting with the request's timeout, the full load with `full`, anything else with []."""

    def __init__(self, full):
        self.full, self.sql, self.params = full, [], []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        self.params.append(params)

    def fetchone(self):
        assert "current_setting('statement_timeout')" in self.sql[-1]
        return {"t": "30s"}

    def fetchall(self):
        return list(self.full) if "DESC LIMIT" in self.sql[-1] else []


class _Conn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self, row_factory=None):
        return self.cur


class _Space:
    name, dims = "test-space/4", 4


def _timeouts(cur):
    return [p[0] for s, p in zip(cur.sql, cur.params) if "set_config('statement_timeout'" in s]


def _vec(*xs):
    return spaces.encode(np.asarray(xs, dtype=np.float32))


def test_a_full_vector_load_runs_under_the_long_timeout_and_restores_the_requests():
    rows = [{"src_id": "b", "vec": _vec(0, 1, 0, 0), "embedded_at": T0 + dt.timedelta(seconds=2)},
            {"src_id": "a", "vec": _vec(1, 0, 0, 0), "embedded_at": T0 + dt.timedelta(seconds=1)}]
    cur = _Cur(rows)
    idx = search.VectorIndex(_Space, "shared/mesh-chat")
    idx.refresh(_Conn(cur), ceiling=10)
    assert idx.n == 2 and idx.ids == ["a", "b"], "oldest first in the buffer, as before"
    assert _timeouts(cur) == [f"{fullload.FULL_LOAD_TIMEOUT_MS}ms", "30s"]
    sets = [i for i, s in enumerate(cur.sql) if "set_config('statement_timeout'" in s]
    load = next(i for i, s in enumerate(cur.sql) if "DESC LIMIT" in s)
    assert sets[0] < load < sets[1] == len(cur.sql) - 1, "set just before the load, restored right after it"

    # control: the next refresh is incremental and leaves the request's timeout alone
    cur2 = _Cur([])
    idx.refresh(_Conn(cur2), ceiling=10)
    assert _timeouts(cur2) == [] and not any("DESC LIMIT" in s for s in cur2.sql)


def test_a_full_lexical_load_runs_under_the_long_timeout_and_restores_the_requests():
    rows = [{"src_id": "b", "text_sha256": "2" * 64, "indexed_at": T0 + dt.timedelta(seconds=2),
             "lexemes": ["beta"], "tfs": [1]},
            {"src_id": "a", "text_sha256": "1" * 64, "indexed_at": T0 + dt.timedelta(seconds=1),
             "lexemes": ["alpha"], "tfs": [1]}]
    cur = _Cur(rows)
    idx = lexical.LexicalIndex(_Space.name, "shared/mesh-chat")
    idx.refresh(_Conn(cur), ceiling=10)
    assert idx.n == 2
    assert _timeouts(cur) == [f"{fullload.FULL_LOAD_TIMEOUT_MS}ms", "30s"]
    cur2 = _Cur([])
    idx.refresh(_Conn(cur2), ceiling=10)
    assert _timeouts(cur2) == []


def test_the_full_load_timeout_comes_from_the_env_and_nonsense_keeps_the_default(monkeypatch):
    monkeypatch.delenv("MESHY_SEMANTIC_FULL_LOAD_TIMEOUT_MS", raising=False)
    assert fullload.timeout_ms() == fullload.FULL_LOAD_TIMEOUT_MS == 180_000
    monkeypatch.setenv("MESHY_SEMANTIC_FULL_LOAD_TIMEOUT_MS", "60000")
    assert fullload.timeout_ms() == 60_000
    for bad in ("0", "999", "-5", "two minutes", "1.5", " ", str(2 ** 31)):
        monkeypatch.setenv("MESHY_SEMANTIC_FULL_LOAD_TIMEOUT_MS", bad)
        assert fullload.timeout_ms() == 180_000, bad


def _loaded(monkeypatch, make=lambda: search.VectorIndex(_Space, "shared/mesh-chat", skips_reload_when_short=True)):
    """An index with one full load behind it, its reconcile forced to say 'reload', its load stale; the recorder cursor.
    The default is the mail index's kind, the only one that follows the low-memory rule."""
    rows = [{"src_id": "b", "vec": _vec(0, 1, 0, 0), "embedded_at": T0 + dt.timedelta(seconds=2)},
            {"src_id": "a", "vec": _vec(1, 0, 0, 0), "embedded_at": T0 + dt.timedelta(seconds=1)}]
    cur = _Cur(rows)
    idx = make()
    idx.refresh(_Conn(cur), ceiling=10)
    monkeypatch.setattr(idx, "_reconcile", lambda cur_, ceiling: False)
    idx.loaded_mono -= search.FULL_RELOAD_S + 1
    return idx, cur


def _full_loads(cur):
    return sum("DESC LIMIT" in s for s in cur.sql)


def test_a_full_reload_is_skipped_below_the_memory_floor_and_the_loaded_index_keeps_serving(monkeypatch, caplog):
    """21 Nov 2026: a search burst raised HQD's production process by about 0.6 GB (the second buffer a full load builds)."""
    idx, cur = _loaded(monkeypatch)
    monkeypatch.setenv(search.RELOAD_MIN_AVAILABLE_ENV, "1200")
    monkeypatch.setattr(search, "available_memory_mb", lambda: 500.0)
    before = (idx.n, list(idx.ids), _full_loads(cur))
    with caplog.at_level("WARNING", logger=search.log.name):
        idx.refresh(_Conn(cur), ceiling=10)
        idx.refresh(_Conn(cur), ceiling=10)
    assert (idx.n, list(idx.ids), _full_loads(cur)) == before, "no second full load, and the loaded rows still serve"
    skipped = [r for r in caplog.records if "SKIPPED" in r.getMessage()]
    assert len(skipped) == 1, "said once per RELOAD_SKIP_LOG_EVERY_S, not once per search"
    assert "500 MiB available" in skipped[0].getMessage() and "1200" in skipped[0].getMessage()


def test_the_full_reload_runs_when_memory_is_above_the_floor_or_the_guard_is_off_or_unreadable(monkeypatch):
    for floor, available in (("1200", 4000.0), (None, 100.0), ("0", 100.0), ("1200", None), ("not a number", 100.0)):
        idx, cur = _loaded(monkeypatch)
        if floor is None:
            monkeypatch.delenv(search.RELOAD_MIN_AVAILABLE_ENV, raising=False)
        else:
            monkeypatch.setenv(search.RELOAD_MIN_AVAILABLE_ENV, floor)
        monkeypatch.setattr(search, "available_memory_mb", lambda available=available: available)
        loads = _full_loads(cur)
        idx.refresh(_Conn(cur), ceiling=10)
        assert _full_loads(cur) == loads + 1, f"floor={floor!r} available={available!r}: the full reload must run"


def test_the_first_load_is_never_skipped_for_memory(monkeypatch):
    monkeypatch.setenv(search.RELOAD_MIN_AVAILABLE_ENV, "1200")
    monkeypatch.setattr(search, "available_memory_mb", lambda: 100.0)
    cur = _Cur([{"src_id": "a", "vec": _vec(1, 0, 0, 0), "embedded_at": T0}])
    idx = search.VectorIndex(_Space, "shared/mesh-chat", skips_reload_when_short=True)
    idx.refresh(_Conn(cur), ceiling=10)
    assert idx.n == 1 and _full_loads(cur) == 1, "with nothing loaded yet there is nothing to keep serving"


def test_the_memory_floor_is_for_the_mail_index_only_and_graph_indexes_always_reload(monkeypatch, caplog):
    """Codex on #673: graph search's ChunkIndex inherits refresh(), and must not inherit the mail rule with it."""
    monkeypatch.setenv(search.RELOAD_MIN_AVAILABLE_ENV, "1200")
    monkeypatch.setattr(search, "available_memory_mb", lambda: 100.0)
    for make in (lambda: graphsearch.ChunkIndex(_Space, "shared/decisions"),
                 lambda: search.VectorIndex(_Space, "shared/mesh-chat")):
        with caplog.at_level("WARNING", logger=search.log.name):
            idx, cur = _loaded(monkeypatch, make)
            loads = _full_loads(cur)
            idx.refresh(_Conn(cur), ceiling=10)
        assert _full_loads(cur) == loads + 1, "an index that did not ask for the rule reloads"
    assert not [r for r in caplog.records if "SKIPPED" in r.getMessage()]
    # CONTROL: the same memory and floor do skip the mail index's kind.
    idx, cur = _loaded(monkeypatch)
    loads = _full_loads(cur)
    idx.refresh(_Conn(cur), ceiling=10)
    assert _full_loads(cur) == loads


def test_index_for_gives_the_rule_to_the_mail_index_and_not_to_a_graph_index(monkeypatch):
    monkeypatch.delenv("MESHY_SEMANTIC_RESIDENT_DIMS", raising=False)
    monkeypatch.setattr(search, "_indexes", {})
    monkeypatch.setattr(search, "_graph_indexes", {})
    assert search.index_for(_Space).skips_reload_when_short is True
    assert graphsearch.index_for(_Space, "shared/decisions").skips_reload_when_short is False


def test_the_skip_is_said_again_by_a_new_index_and_not_by_the_same_one(monkeypatch, caplog):
    """The time is kept on the index. After forget() the next index says its first skip, whatever the last one said."""
    monkeypatch.setenv(search.RELOAD_MIN_AVAILABLE_ENV, "1200")
    monkeypatch.setattr(search, "available_memory_mb", lambda: 100.0)
    with caplog.at_level("WARNING", logger=search.log.name):
        for said in (1, 2):
            idx, cur = _loaded(monkeypatch)
            idx.refresh(_Conn(cur), ceiling=10)
            idx.refresh(_Conn(cur), ceiling=10)
            assert len([r for r in caplog.records if "SKIPPED" in r.getMessage()]) == said
        idx._skip_logged_mono -= search.RELOAD_SKIP_LOG_EVERY_S + 1      # and again once the interval has passed
        idx._retry_after_mono -= search.RELOAD_RETRY_S + 1             # and the retry time (Codex on #673)
        idx.refresh(_Conn(cur), ceiling=10)
    assert len([r for r in caplog.records if "SKIPPED" in r.getMessage()]) == 3


def test_a_skipped_reload_reads_nothing_more_until_the_retry_time_and_says_it_skipped(monkeypatch):
    """Codex on #673: after a skip, every refresh read the whole id and timestamp list again only to skip once more, and
    a caller could not tell a skip from a refresh."""
    idx, cur = _loaded(monkeypatch)
    monkeypatch.setattr(idx, "_reconcile", lambda cur_, ceiling: (cur_.execute("SELECT src_id, embedded_at"), False)[1])
    monkeypatch.setenv(search.RELOAD_MIN_AVAILABLE_ENV, "1200")
    monkeypatch.setattr(search, "available_memory_mb", lambda: 500.0)
    first = idx.refresh(_Conn(cur), ceiling=10)
    reads = len(cur.sql)
    second = idx.refresh(_Conn(cur), ceiling=10)
    assert len(cur.sql) == reads, "no read at all before the retry time"
    assert first == second == "skipped_short_of_memory" == search.SKIPPED_SHORT_OF_MEMORY
    idx._retry_after_mono -= search.RELOAD_RETRY_S + 1          # the retry time has passed, memory is still short
    assert idx.refresh(_Conn(cur), ceiling=10) == "skipped_short_of_memory" and len(cur.sql) > reads, "it tries again"
    monkeypatch.setattr(search, "available_memory_mb", lambda: 4000.0)
    idx._retry_after_mono -= search.RELOAD_RETRY_S + 1
    loads = _full_loads(cur)
    assert idx.refresh(_Conn(cur), ceiling=10) == "refreshed"
    assert _full_loads(cur) == loads + 1 and idx._retry_after_mono is None, "memory back: the full load runs"


def test_available_memory_is_in_mib_on_both_platforms(monkeypatch):
    """Codex on #673: the setting and the log said MB, but both conversions give MiB. 1,048,576 bytes on Windows and
    1,024 KiB in /proc/meminfo are each exactly one."""
    import ctypes
    import io
    import types

    class Kernel:
        def GlobalMemoryStatusEx(self, ref):                   # noqa: N802  (the Windows name)
            ref._obj.ullAvailPhys = 1_048_576
            return 1
    monkeypatch.setattr(search.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=Kernel()), raising=False)
    assert search.available_memory_mb() == 1.0
    monkeypatch.setattr(search.sys, "platform", "linux")
    monkeypatch.setattr(search, "open", lambda *a, **kw: io.StringIO("MemTotal: 2048 kB\nMemAvailable:    1024 kB\n"),
                        raising=False)
    assert search.available_memory_mb() == 1.0


def test_a_full_load_says_its_sizes_in_mib(monkeypatch, caplog):
    """Codex on #673 (P3): the swap log divided by 2**20 and said MB."""
    idx, cur = _loaded(monkeypatch)
    monkeypatch.delenv(search.RELOAD_MIN_AVAILABLE_ENV, raising=False)
    with caplog.at_level("INFO", logger=search.log.name):
        caplog.clear()                     # _loaded's own first load logs a swap too (gate fg673d: two lines, not one)
        assert idx.refresh(_Conn(cur), ceiling=10) == search.REFRESHED
    said = [r.getMessage() for r in caplog.records if "swapped in" in r.getMessage()]
    assert len(said) == 1 and "MiB" in said[0] and " MB" not in said[0], said
