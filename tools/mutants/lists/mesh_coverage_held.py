"""A failed coverage count must not fail the read it rides on: each mutant must fail an assertion."""
G = "apps/mesh/graph.py"
T = ["tests/test_mesh_coverage_held.py"]

MUTANTS = [
    ("coverage:C1 the count keeps its parallel workers", G,
     'cur.execute("SET LOCAL max_parallel_workers_per_gather = 0")', 'pass', T),
    ("coverage:C2 the read keeps the count's setting", G,
     """cur.execute("SELECT set_config('max_parallel_workers_per_gather', %s, true)", (workers_were,))""", 'pass', T),
    ("coverage:C3 no savepoint, a failed count poisons the read", G,
     'with conn.transaction(), conn.cursor() as cur:', 'with conn.cursor() as cur:', T),
    ("coverage:C4 a failed count with nothing held returns nothing", G,
     '            raise CoverageUnavailable("the coverage count failed (%s)" % type(exc).__name__) from exc\n',
     '            return (0, 0)\n', T),
    ("coverage:C5 a failed count is retried on every read", G,
     '            _coverage_held[key] = (_clock(), held[1])\n        return held[1]',
     '            pass\n        return held[1]', T),
    ("coverage:C6 any exception is taken for a database error", G,
     'except psycopg.Error as exc:', 'except Exception as exc:', T),
]

# One count at a time (19 Nov 2026): each mutant must fail an assertion of the single-flight file.
S = ["tests/test_mesh_coverage_single_flight.py"]
MUTANTS += [
    ("coverage:C7 every miss counts again (the herd)", G,
     '        if key in _coverage_inflight:\n', '        if False:\n', S),
    ("coverage:C8 a miss with nothing held during a count starts its own count", G,
     '            raise CoverageUnavailable("a coverage count is running in this process and no pair is held")\n',
     '            pass\n', S),
    ("coverage:C9 the in-flight mark is never removed", G,
     '            if _coverage_inflight.get(key) is mark:\n                del _coverage_inflight[key]\n',
     '            pass\n', S),
    ("coverage:C10 a miss during a count with a pair held is refused instead of served", G,
     '        if key in _coverage_inflight:\n            if held is not None:\n                return held[1]\n',
     '        if key in _coverage_inflight:\n', S),
    # PR 665 runtime review (53d405): no read waits; a failed cold count is paced; a reset keeps running marks.
    ("coverage:C11 a failed cold count is retried on every read", G,
     '                _coverage_failed[key] = _clock()\n', '                pass\n', S),
    ("coverage:C12 forget_coverage drops the running counts' marks", G,
     '        _coverage_held.clear()\n', '        _coverage_held.clear()\n        _coverage_inflight.clear()\n', S),
    ("coverage:C13 a failed cold count raises the database error, not CoverageUnavailable", G,
     '            raise CoverageUnavailable("the coverage count failed (%s)" % type(exc).__name__) from exc\n',
     '            raise\n', S),
    ("coverage:C14 the views let CoverageUnavailable become a 500", "apps/mesh/views.py",
     '    except graph.CoverageUnavailable:\n        return {"projected": None, "total": None, "complete": False}\n',
     '    except ImportError:\n        raise\n', S),
    ("coverage:C15 the retry time never ends", G,
     ' and _clock() - failed_at < COVERAGE_RETRY_S:\n', ':\n', S),
]
