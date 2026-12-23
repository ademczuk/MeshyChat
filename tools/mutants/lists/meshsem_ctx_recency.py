"""Mutants for the sharded search's order across seats (rule 4; #731 and its replacement of 11 Dec 2026).

- R1 drops the seats' newest-turn times: inside a round the seats go by id, and a late backfill with the highest ids
  takes the slot.
- R2 never reads the newest turns (the same effect through an empty read).
- R3 walks the plan in its stored order (month, seat name): the first seat by name takes the slot.
- R4 drops the rounds: a busy seat's second shard goes before a quiet seat's only one.
- R6 forgets which shard holds the seat's newest turn: inside a seat a backfill with the highest ids goes first
  (Codex on #738).
- R7 reads only where two seats share a month: a single seat's backfill goes before its live shard.
- R5 runs the read without the sort pin: the plan is the planner's again. The plan test reads enable_sort on the
  connection at the moment the statement runs, so an absent or ineffective pin fails it.
"""
CTXINDEX = "apps/meshsem/ctxindex.py"
TESTS = ["tests/test_ctx_vector_store.py"]

MUTANTS = [
    ("ctx-recency:R1 by id, not by the seat's newest turn", CTXINDEX,
     "    head = sorted(probe, key=lambda j: (plan[j][1], -turn[j], newest.get((plan[j][0], plan[j][1]), plan[j][1]),\n"
     "                                        plan[j][3]), reverse=True)",
     "    head = sorted(probe, key=lambda j: (plan[j][1], -turn[j], plan[j][3]), reverse=True)",
     TESTS),
    ("ctx-recency:R2 no recency read", CTXINDEX,
     "    if pairs:\n        bounds = [_month_bounds(month) for _seat, month in pairs]",
     "    if False:\n        bounds = [_month_bounds(month) for _seat, month in pairs]",
     TESTS),
    ("ctx-recency:R3 the plan's stored order", CTXINDEX,
     "        order = _recency_order(cur, space, namespace, plan, matching)",
     "        order = range(len(plan))",
     TESTS),
    ("ctx-recency:R4 no rounds, a seat's shards together", CTXINDEX,
     "        turn[i] = rounds[pair]",
     "        turn[i] = 0",
     TESTS),
    ("ctx-recency:R6 a seat's first shard by id, not the one holding its newest turn", CTXINDEX,
     "        return turn_id is not None and plan[j][2] <= turn_id <= plan[j][3]",
     "        return False",
     TESTS),
    ("ctx-recency:R7 no read for a seat alone in its month", CTXINDEX,
     "    pairs = sorted(pair for pair, count in shards_of.items() if count > 1 or len(seats_in[pair[1]]) > 1)",
     "    pairs = sorted(pair for pair, count in shards_of.items() if len(seats_in[pair[1]]) > 1)",
     TESTS),
    ("ctx-recency:R5 the read without the sort pin", CTXINDEX,
     "        with _sorts_off(cur):\n            cur.execute(_RECENCY_SQL,",
     "        if True:\n            cur.execute(_RECENCY_SQL,",
     TESTS),
]
