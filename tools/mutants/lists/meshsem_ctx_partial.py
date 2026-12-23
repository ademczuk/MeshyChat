"""Mutants for partial answers past the time budget, newest first (PR A, 11 Dec 2026; oxxxxxx).

- A1 the vector windows go oldest first; A2 a budget past after the first vector batch still raises;
- A3 the lexical probes do the same (A3); A4 the coverage line never says PARTIAL;
- A5 a sharded search drops the shards it had loaded when the next one runs out of time (DB test).
"""
CTXINDEX = "apps/meshsem/ctxindex.py"
CTXSEARCH = "apps/meshsem/ctxsearch.py"
TESTS = ["tests/test_ctx_search.py"]
NODB = ["tests/test_ctx_partial_nodb.py"]     # the entries that need no database (A9, A10)

MUTANTS = [
    ("ctx-partial:A1 windows oldest first", CTXINDEX,
     '    for r in sorted(rows, key=lambda r: r["time_last"], reverse=True):',
     '    for r in sorted(rows, key=lambda r: r["time_last"]):',
     TESTS),
    ("ctx-partial:A2 a late vector deadline still fails the arm", CTXINDEX,
     "        except Deadline as exc:\n            if n == 0:\n                raise",
     "        except Deadline as exc:\n            if True:\n                raise",
     TESTS),
    ("ctx-partial:A3 a late lexical deadline still fails the arm", CTXSEARCH,
     "        except ctxindex.Deadline as exc:\n            if n == 0:\n                raise",
     "        except ctxindex.Deadline as exc:\n            if True:\n                raise",
     TESTS),
    ("ctx-partial:A4 the coverage line hides a partial answer", CTXSEARCH,
     "    if partial:\n        why = ",
     "    if False:\n        why = ",
     TESTS),
    ("ctx-partial:A5 a sharded search drops its loaded shards at the deadline", CTXINDEX,
     "        if stopped is not None and cov.scored == 0:",
     "        if stopped is not None:",
     TESTS + NODB),
    ("ctx-partial:A6 only a partly scored vector arm counts as partial", CTXSEARCH,
     '    budget_reasons = [a.get("reason") or "an arm ran out of time" for a in (vector_arm, lex_detail) if a.get("timed_out")]',
     '    budget_reasons = [a.get("reason") or "an arm ran out of time" for a in (vector_arm,) if a.get("partial")]',
     TESTS),
    ("ctx-partial:A7 a partial fetch with nothing usable answers empty", CTXINDEX,
     "    if stopped is not None and not kept:",
     "    if False:",
     TESTS),
    ("ctx-partial:A8 a cold-shard deadline drops the later warm shards", CTXINDEX,
     "                    stopped = str(exc)                   # PR A: later WARM shards still run (Codex P2a on #733)\n"
     "                    cov.shards_skipped.append(key[2:])\n                    continue",
     "                    raise",
     TESTS),
    ("ctx-partial:A9 loaded shards with nothing scored and a deadline answer empty", CTXINDEX,
     "        if stopped is not None and cov.scored == 0:",
     "        if False:",
     NODB),
    ("ctx-partial:A10 an empty answer with no deadline raises", CTXINDEX,
     "        if stopped is not None and cov.scored == 0:",
     "        if cov.scored == 0:",
     NODB),
]
