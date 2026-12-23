"""v1.1 step 6, PR B: the transcript-context index job (apps/meshsem/ctxjob.py over sql_meshychat/047).

One test per acceptance line of docs/design/context-v1.1-transcript-ingest.md step 6, plus pxx's 2a94c2 additions, each
against a control. Providers are the deterministic fake of tests/fixtures/meshsem_fake.py over real HTTP, as in
tests/test_meshsem_embedjob.py, whose fixtures this reuses. Each test writes its OWN context namespace (made the
configured one under tests/test_ctx_commit_order.py's lock) and its own fake space, so the watermark starts at 0 and
the walk sees only this test's manifests. Rows are inserted as the database owner (signed bytes, no context validation):
the walker reads what memory.write would have stored.

Run:  pytest tests/test_ctx_index_job.py -q -p no:cacheprovider
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.test_meshsem_embedjob import DSN, Env, app, env, owner  # noqa: E402,F401  (fixtures; django.setup)
from apps.meshsem import ctxjob, graphtext  # noqa: E402
from tests import test_mesh_authorship as mesh  # noqa: E402
from tests.fixtures import signed_rows as sr  # noqa: E402

CONFIG_LOCK = (1835233133, 990)          # tests/test_ctx_commit_order.py's: the config is one shared row
T0 = "2026-10-24T08:00:00.000Z"
LONG = "\n\n".join(f"Paragraph {i}. " + "The quick brown fox jumps over the lazy dog. " * 12 for i in range(6))


# ------------------------------------------------------------------ the text rules (no database)

def _item(ordinal, kind, text, time=T0):
    return {"ordinal": ordinal, "item": kind, "text": text, "time": time}


def test_a_turn_starts_at_each_user_text_and_omitted_items_carry_nothing():
    items = [_item(0, "assistant_text", "before any user"), _item(1, "user_text", "question one"),
             _item(2, "assistant_text", "answer one"), {"ordinal": 3, "item": "omitted", "time": T0},
             _item(4, "user_text", "question two"), _item(5, "tool_exchange", "ran a tool")]
    chunks = ctxjob.turn_chunks(items)
    assert [(c.first_ord, c.last_ord) for c in chunks] == [(0, 0), (1, 2), (4, 5)]
    assert chunks[1].text == "[user_text]\nquestion one\n\n[assistant_text]\nanswer one"
    assert all("omitted" not in c.text for c in chunks)
    assert [c.chunk_no for c in chunks] == [0, 1, 2]
    # Control: input order does not matter, ordinals decide.
    assert ctxjob.turn_chunks(list(reversed(items))) == chunks


def test_a_long_turn_is_cut_with_overlap_and_each_chunk_names_the_items_it_covers():
    items = [_item(10, "user_text", "short question"), _item(11, "assistant_text", LONG),
             _item(12, "assistant_text", "the last word")]
    chunks = ctxjob.turn_chunks(items)
    assert len(chunks) > 1 and all(len(c.text) <= graphtext.MAX_CHARS for c in chunks)
    assert chunks[0].first_ord == 10 and chunks[-1].last_ord == 12
    for a, b in zip(chunks, chunks[1:]):
        assert b.char_start == a.char_end - ctxjob.CHUNK_OVERLAP
    # Provenance is exact: each chunk's text is its span of the deterministic turn text.
    turn = "\n\n".join(f"[{v['item']}]\n{v['text']}" for v in items)
    assert all(turn[c.char_start:c.char_end] == c.text for c in chunks)


def test_offsets_are_code_points_and_round_trip_non_ascii_text():
    """pxx 3231fb INFO: accents, CJK, emoji, combining marks and Thai keep exact spans."""
    text = "Café, naïve façade. 漢字テキスト. 🙂👍🏽 e\u0301 ภาษาไทย. " * 40
    chunks = ctxjob.turn_chunks([_item(0, "user_text", "q"), _item(1, "assistant_text", text)])
    turn = "[user_text]\nq\n\n[assistant_text]\n" + text
    assert len(chunks) > 1 and all(turn[c.char_start:c.char_end] == c.text for c in chunks)


def test_a_malformed_manifest_is_unreadable_not_a_crash():
    for bad in (None, {"kind": "item"}, {"kind": "manifest", "seat": "s"},
                {"kind": "manifest", "seat": "s", "src": "x", "gen": 1, "batch": 1, "items": [[2, None], [1, None]]}):
        with pytest.raises(ctxjob.Unreadable):
            ctxjob.manifest_coordinates(bad)


# ------------------------------------------------------------------ the walk (database, fake providers)

@pytest.fixture()
def world(owner, env, monkeypatch):
    """A context namespace made the configured one, the job switched on with the gate open, and a writer."""
    ns = f"shared/ctxjob-{uuid.uuid4().hex[:10]}"
    owner.execute("SELECT pg_advisory_lock(%s, %s)", CONFIG_LOCK)
    prior = owner.execute("SELECT namespace FROM ctx_index_config WHERE id = 1").fetchone()[0]
    try:
        owner.execute("UPDATE ctx_index_config SET namespace = %s WHERE id = 1", (ns,))
        monkeypatch.setenv("MESHY_CONTEXT_NAMESPACE", ns)
        monkeypatch.setenv("MESHY_CONTEXT_INDEX", "true")
        monkeypatch.setattr(ctxjob, "_mail_behind", lambda cur: False)
        monkeypatch.setattr(ctxjob, "_yield_since", {})
        monkeypatch.setattr(ctxjob, "_deadline_stuck", {})
        monkeypatch.setattr(ctxjob, "SWEEP_EVERY_S", 0)        # every tick sweeps, and fresh orphans go at once,
        monkeypatch.setattr(ctxjob, "ORPHAN_GRACE_S", 0)       # unless a test sets the production values
        env.settings([env.embed("same", env.hosts["same"])], gate=True)
        author = mesh._peer(owner, "cxj")
        mesh._admit(owner, ns, author)
        yield {"ns": ns, "author": author, "env": env, "owner": owner, "src": uuid.uuid4().hex}
    finally:
        owner.execute("UPDATE ctx_index_config SET namespace = %s WHERE id = 1", (prior,))
        owner.execute("SELECT pg_advisory_unlock(%s, %s)", CONFIG_LOCK)


def _row(w, key, value, **override):
    a = w["author"]
    return sr.row(a["peer_id"], a["owner_id"], w["ns"], key, value, author_label=a["fallback"], **override)


def _batch(w, batch, texts, *, first=None, write_items=True, conn=None, commit=True, manifest_override=None, gen=1):
    """Write a batch's items and its manifest; returns the manifest's id. texts: [(kind, text)]."""
    seat, src = w["author"]["fallback"], w["src"]
    first = (batch - 1) * 100 if first is None else first
    entries, values = [], []
    for i, (kind, text) in enumerate(texts):
        o = first + i
        v = {"schema": "context.v1", "kind": "item", "seat": seat, "src": src, "gen": gen, "batch": batch,
             "ordinal": o, "item": kind, "dialect": "claude", "adapter_version": "1.23", "time": T0, "text": text,
             "text_sha256": hashlib.sha256(text.encode()).hexdigest()}
        values.append((f"ctx/{seat}/{src}/{gen:04d}/{batch:06d}/{o:010d}", v))
        entries.append([o, v["text_sha256"]])
    manifest = {"schema": "context.v1", "kind": "manifest", "seat": seat, "src": src, "gen": gen, "batch": batch,
                "first": first, "last": first + len(texts) - 1, "items": entries,
                "counts": {"written": len(texts), "omitted_secret": 0, "omitted_client_name": 0, "omitted_too_large": 0}}
    c = conn or psycopg.connect(DSN, autocommit=True)
    try:
        if write_items:
            for key, v in values:
                sr.insert(c, _row(w, key, v))
        mid = sr.insert(c, _row(w, f"ctxm/{seat}/{src}/{gen:04d}/{batch:06d}", manifest, **(manifest_override or {})))
        if conn is not None and commit:
            conn.commit()
    finally:
        if conn is None:
            c.close()
    return mid


def _tick(app_conn, w, **kw):
    return ctxjob.catch_up(app_conn, space=w["env"].space, **kw)


def _state(w):
    return w["owner"].execute("SELECT watermark_seq, stuck_seq, stuck_attempts FROM ctx_index_state WHERE space = %s",
                              (w["env"].space.name,)).fetchone()


def _seq(w, mid):
    return w["owner"].execute("SELECT seq FROM ctx_commit_order WHERE memory_id = %s", (mid,)).fetchone()[0]


def _chunks(w, mid=None):
    q = "SELECT src_id, chunk_no, first_ord, last_ord, text_sha256 FROM mesh_ctx_chunks WHERE space = %s"
    args = [w["env"].space.name]
    if mid is not None:
        q += " AND src_id = %s"
        args.append(mid)
    return w["owner"].execute(q + " ORDER BY src_id, chunk_no", args).fetchall()


def _current_violations(w) -> int:
    """sql_meshychat/051's invariant (pxx e0cf57): a chunk is `current` exactly when its gen is its source's newest
    indexed gen. Rows of a source with no ctx_source_gen row count as violations: the walker always records one."""
    return w["owner"].execute(
        "SELECT count(*) FROM mesh_ctx_chunks c LEFT JOIN ctx_source_gen s ON s.space = c.space "
        "AND s.namespace = c.namespace AND s.seat = c.seat AND s.src = c.src "
        "WHERE c.space = %s AND (s.gen IS NULL OR c.current <> (c.gen = s.gen))",
        (w["env"].space.name,)).fetchone()[0]


def _current_by_gen(w) -> dict:
    return {(g, cur): n for g, cur, n in w["owner"].execute(
        "SELECT gen, current, count(*) FROM mesh_ctx_chunks WHERE space = %s GROUP BY gen, current",
        (w["env"].space.name,)).fetchall()}


def _vectors(w):
    return w["owner"].execute("SELECT count(*) FROM mesh_ctx_vectors WHERE space = %s",
                              (w["env"].space.name,)).fetchone()[0]


def _embed_calls(w):
    return sum(1 for path, payload in w["env"].hosts["same"].requests if path.endswith("/v1/embeddings")
               and any("[user_text]" in str(x) for x in (payload or {}).get("input", [])))


def test_off_by_default_reads_and_writes_nothing(app, world, monkeypatch):
    _batch(world, 1, [("user_text", "hello"), ("assistant_text", "hi")])
    monkeypatch.delenv("MESHY_CONTEXT_INDEX")
    report = _tick(app, world)
    assert report.stopped == "disabled" and report.manifests_read == 0
    assert _chunks(world) == [] and _state(world) is None, "a disabled tick created state or rows"


def test_a_config_that_names_another_namespace_refuses_to_walk(app, world, monkeypatch):
    monkeypatch.setenv("MESHY_CONTEXT_NAMESPACE", "shared/somewhere-else")
    with pytest.raises(ctxjob.ConfigMismatch):
        _tick(app, world)


def test_committed_manifests_are_walked_once_in_commit_order_with_provenance(app, world):
    """Transaction A starts first and commits after B: both are walked exactly once (design acceptance line 1)."""
    a_conn = psycopg.connect(DSN)
    try:
        a = _batch(world, 1, [("user_text", "first question"), ("assistant_text", "first answer")], conn=a_conn,
                   commit=False)
        b = _batch(world, 2, [("user_text", "second question"), ("assistant_text", "second answer")])
        r1 = _tick(app, world)
        assert r1.manifests_indexed == 1 and _state(world)[0] == _seq(world, b), "B is walked at its commit"
        a_conn.commit()
    finally:
        a_conn.close()
    r2 = _tick(app, world)
    assert r2.manifests_indexed == 1 and _state(world)[0] == _seq(world, a) > _seq(world, b)
    rows = _chunks(world)
    assert {r[0] for r in rows} == {a, b} and len(rows) == 2, rows
    assert [(r[2], r[3]) for r in _chunks(world, a)] == [(0, 1)], "first_ord..last_ord of batch 1's one turn"
    r3 = _tick(app, world)
    assert r3.manifests_read == 0 and len(_chunks(world)) == 2, "control: a third tick re-walks nothing"


def test_a_duplicate_chunk_makes_no_embed_call(app, world):
    _batch(world, 1, [("user_text", "same words"), ("assistant_text", "same reply")])
    _tick(app, world)
    calls, vectors = _embed_calls(world), _vectors(world)
    _batch(world, 2, [("user_text", "same words"), ("assistant_text", "same reply")])
    report = _tick(app, world)
    assert report.manifests_indexed == 1 and report.embedded == 0 and report.reused == 1
    assert _embed_calls(world) == calls, "a chunk whose digest has a vector was embedded again"
    assert _vectors(world) == vectors and len(_chunks(world)) == 2, "two occurrences, one shared vector"


def test_an_embedder_outage_never_advances_the_watermark_and_the_backlog_drains(app, world):
    world["env"].hosts["same"].mode = "down"
    m = _batch(world, 1, [("user_text", "while the GPU is away"), ("assistant_text", "still here")])
    for _ in range(3):
        report = _tick(app, world)
        assert report.stopped == "provider_unavailable" and report.manifests_indexed == 0
        assert report.attempts, "the provider outage carries what each provider did (the job names it in last_error)"
    assert (_state(world)[0] or 0) == 0 and _chunks(world) == [], "an unembedded manifest was walked past"
    world["env"].hosts["same"].mode = "same"
    report = _tick(app, world)
    assert report.manifests_indexed == 1 and _state(world)[0] == _seq(world, m), "control: it drains once back"


def test_a_poison_manifest_is_dead_lettered_together_with_the_watermark_and_later_ones_walk(app, world):
    bad = _batch(world, 1, [("user_text", "this item never arrives")], write_items=False)
    good = _batch(world, 2, [("user_text", "a later question"), ("assistant_text", "its answer")])
    for attempt in range(1, ctxjob.MAX_ATTEMPTS):
        report = _tick(app, world)
        assert report.manifests_indexed == 0 and report.stopped == "unreadable_retry"
        assert _state(world)[1:] == (_seq(world, bad), attempt), "a transient count or a skipped manifest"
    report = _tick(app, world)
    dead = world["owner"].execute("SELECT state, attempts FROM ctx_dead_letter WHERE seq = %s",
                                  (_seq(world, bad),)).fetchone()
    assert dead == ("dead", ctxjob.MAX_ATTEMPTS)
    assert report.dead_lettered == 1 and report.manifests_indexed == 1
    assert _state(world)[0] == _seq(world, good), "the later manifest is walked after the dead letter"
    assert _chunks(world, bad) == [], "a dead-lettered manifest wrote nothing"


def test_a_dead_letter_marked_replay_is_walked_once_repaired(app, world):
    bad = _batch(world, 1, [("user_text", "late item")], write_items=False)
    for _ in range(ctxjob.MAX_ATTEMPTS):
        _tick(app, world)
    seq = _seq(world, bad)
    assert world["owner"].execute("SELECT state FROM ctx_dead_letter WHERE seq = %s", (seq,)).fetchone()[0] == "dead"
    # Repair: the missing item arrives (the manifest itself is immutable), and an operator marks the row for replay.
    seat, src = world["author"]["fallback"], world["src"]
    v = {"schema": "context.v1", "kind": "item", "seat": seat, "src": src, "gen": 1, "batch": 1, "ordinal": 0,
         "item": "user_text", "dialect": "claude", "adapter_version": "1.23", "time": T0, "text": "late item",
         "text_sha256": hashlib.sha256(b"late item").hexdigest()}
    with psycopg.connect(DSN, autocommit=True) as c:
        sr.insert(c, _row(world, f"ctx/{seat}/{src}/0001/000001/0000000000", v))
    world["owner"].execute("UPDATE ctx_dead_letter SET state = 'replay' WHERE seq = %s", (seq,))
    report = _tick(app, world)
    assert report.replayed == 1
    assert world["owner"].execute("SELECT state FROM ctx_dead_letter WHERE seq = %s", (seq,)).fetchone()[0] == "done"
    assert len(_chunks(world, bad)) == 1, "the replayed manifest is indexed"


def test_a_deleted_manifest_leaves_no_orphaned_vector_after_the_next_tick(app, world):
    """pxx 2a94c2 point 1: a manifest row deleted outside the walker cascades its chunks; the next tick removes the
    vectors no occurrence names any more. Control: a vector another occurrence still uses stays."""
    m1 = _batch(world, 1, [("user_text", "only in batch one")])
    _batch(world, 2, [("user_text", "shared text")])
    m3 = _batch(world, 3, [("user_text", "shared text")])
    _tick(app, world)
    assert _vectors(world) == 2
    world["owner"].execute("DELETE FROM shared_memory WHERE id = ANY(%s)", ([m1, m3],))
    assert world["owner"].execute("SELECT ctx_vectors_orphaned(%s)", (world["env"].space.name,)).fetchone()[0] == 1
    report = _tick(app, world)
    assert report.orphans_swept == 1 and _vectors(world) == 1, "the shared vector must survive, the orphan must go"


def test_a_sweep_past_its_limit_does_not_stop_the_walk(app, world, monkeypatch):
    """Production, Sat 14 Nov 2026 (time withheld) onwards: the orphan sweep ran into the job's statement timeout on every
    tick, the tick rolled back whole (swept_at with it), and the walk never ran again (6,114 manifests behind on Thu 19
    Nov). The sweep is now optional housekeeping in its own savepoint inside one window. Here Postgres really cancels it
    AFTER it took the space lock (Codex on #667), and:
      * from a second connection, while the tick's transaction is still open, this space's lock is no longer held;
      * the statement limit the tick had before the sweep is back;
      * the manifest is still indexed;
      * the cool-down mark is set, and the next tick's sweep stops at its due check (swept_at is not touched again)."""
    m = _batch(world, 1, [("user_text", "indexed despite a slow sweep")])
    real_try = ctxjob._try_space_lock
    calls = {"try": 0}
    seen = {}

    def lock_then_stall(cur, space):
        got = real_try(cur, space)
        calls["try"] += 1
        if calls["try"] == 1:
            cur.execute("SELECT pg_sleep(2)")
        return got

    def before_sweep(cur):
        seen["limit_before"] = cur.execute("SELECT current_setting('statement_timeout') AS v").fetchone()["v"]
        return real_check(cur)

    def after_sweep(cur):
        seen["limit_after"] = cur.execute("SELECT current_setting('statement_timeout') AS v").fetchone()["v"]
        # This space's sweep lock only: two-int advisory key classid 1835233134, objid = hashtext(space) unsigned.
        seen["locks"] = world["owner"].execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = 1835233134 "
            "AND objid = mod(hashtext(%s)::bigint + 4294967296, 4294967296)::oid AND granted",
            (world["env"].space.name,)).fetchone()[0]
        return False

    real_check = ctxjob._check_config
    monkeypatch.setattr(ctxjob, "SWEEP_TIMEOUT_MS", 1500)      # window 1.5 s: the sweep gets 0.5 s, the mark 1 s
    monkeypatch.setattr(ctxjob, "COOLDOWN_LIMIT_MS", 1000)
    monkeypatch.setattr(ctxjob, "SWEEP_EVERY_S", 3600)
    monkeypatch.setattr(ctxjob, "_try_space_lock", lock_then_stall)
    monkeypatch.setattr(ctxjob, "_check_config", before_sweep)
    monkeypatch.setattr(ctxjob, "_mail_behind", after_sweep)
    report = _tick(app, world)
    assert seen["locks"] == 0, "the cancelled sweep's space lock must be released with its savepoint"
    assert seen["limit_after"] == seen["limit_before"], "the sweep's limit must not outlive it"
    assert report.manifests_indexed == 1 and len(_chunks(world, m)) == 1, "the slow sweep stopped the walk"
    assert report.orphans_swept == 0
    space = world["env"].space.name
    first = world["owner"].execute("SELECT swept_at FROM ctx_index_state WHERE space = %s", (space,)).fetchone()[0]
    assert first is not None, "a cancelled sweep must wait SWEEP_EVERY_S, not run again on the next tick"
    _tick(app, world)
    again = world["owner"].execute("SELECT swept_at FROM ctx_index_state WHERE space = %s", (space,)).fetchone()[0]
    assert again == first, "the next tick's sweep went past its due check (a full sweep sets swept_at again)"
    assert calls["try"] == 1, "in its cool-down the sweep must not even try the space lock"


def test_a_writer_holding_the_space_lock_makes_the_sweep_give_way_at_once(app, world, monkeypatch):
    """codex-bxxxxx-cli on #667: the optional sweep must yield to a writer, not wait for it. A second session holds the
    space's advisory lock in an open transaction; the guarded sweep, in the job's own transaction context
    (rls.projection_writer, so the due row is visible), TRIES the lock, gets False, returns 0 well inside a second
    and marks nothing. The try is observed, so an earlier skip (locale, window, not due) cannot pass this test
    (codex-kxxx-cli 0aba0c)."""
    import time as _time
    from psycopg.rows import dict_row
    from apps.core import rls
    lc = world["owner"].execute("SELECT current_setting('lc_messages')").fetchone()[0]
    if not ctxjob._locale_ok(lc):
        pytest.skip(f"this database's lc_messages {lc!r} makes the sweep skip before its lock (by design)")
    space = world["env"].space
    world["owner"].execute("INSERT INTO ctx_index_state (space) VALUES (%s) ON CONFLICT (space) DO UPDATE "
                           "SET swept_at = NULL", (space.name,))
    real_try = ctxjob._try_space_lock
    tries = []
    monkeypatch.setattr(ctxjob, "_try_space_lock", lambda cur, sp: tries.append(real_try(cur, sp)) or tries[-1])
    with psycopg.connect(DSN) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(1835233134, hashtext(%s))", (space.name,))
        with rls.projection_writer(app), app.cursor(row_factory=dict_row) as cur:
            t0 = _time.monotonic()
            swept = ctxjob._sweep_guarded(app, cur, space, deadline=ctxjob._now() + 30.0)
            took = _time.monotonic() - t0
        holder.rollback()
    assert tries == [False], f"the sweep must reach its lock and find it held (tries: {tries})"
    assert swept == 0 and took < 1.0, f"the sweep waited {took:.2f} s for a writer's lock"
    assert world["owner"].execute("SELECT swept_at FROM ctx_index_state WHERE space = %s",
                                  (space.name,)).fetchone()[0] is None, "a skipped sweep must not be marked"


def test_a_callers_session_limits_survive_the_sweep_into_the_walk(app, world, monkeypatch):
    """codex-kxxx-cli 2b353d: the housekeeping puts back exactly the limits it found, a caller's session-level SETs
    included, so the walk after it runs under the caller's limits. Read inside the open tick (the _mail_behind hook)."""
    _batch(world, 1, [("user_text", "walked under the caller's limits")])
    app.execute("SET statement_timeout = '25s'")
    app.execute("SET lock_timeout = '750ms'")
    seen = {}

    def after_sweep(cur):
        seen["limits"] = cur.execute("SELECT current_setting('statement_timeout') AS s, "
                                     "current_setting('lock_timeout') AS l").fetchone()
        return False

    monkeypatch.setattr(ctxjob, "_mail_behind", after_sweep)
    try:
        report = _tick(app, world)
    finally:
        app.execute("RESET statement_timeout")
        app.execute("RESET lock_timeout")
    assert (seen["limits"]["s"], seen["limits"]["l"]) == ("25s", "750ms")
    assert report.manifests_indexed == 1


def test_with_the_gate_closed_nothing_is_embedded_and_opening_it_rewalks(app, world):
    world["env"].settings([world["env"].embed("same", world["env"].hosts["same"])], gate=None)
    m = _batch(world, 1, [("user_text", "kept out by the gate")])
    report = _tick(app, world)
    assert report.gate_open is False and report.embedded == 0 and _chunks(world) == []
    assert _state(world)[0] == _seq(world, m), "the gate skips text; it never stalls the walk"
    # Opening the gate restarts the walk, so the manifest walked past while closed is indexed (Codex on #390).
    world["env"].settings([world["env"].embed("same", world["env"].hosts["same"])], gate=True)
    report = _tick(app, world)
    assert report.gate_open is True and report.manifests_indexed == 1 and len(_chunks(world, m)) == 1


def test_the_job_yields_while_the_mail_embedder_is_behind(app, world, monkeypatch):
    _batch(world, 1, [("user_text", "can wait")])
    monkeypatch.setattr(ctxjob, "_mail_behind", lambda cur: True)
    report = _tick(app, world)
    assert report.stopped == "yield_to_mail" and report.manifests_read == 0 and _chunks(world) == []
    monkeypatch.setattr(ctxjob, "_mail_behind", lambda cur: False)
    assert _tick(app, world).manifests_indexed == 1, "control: it walks once the mail is caught up"


def test_a_second_walker_moving_the_watermark_mid_tick_writes_nothing(app, world, monkeypatch):
    _batch(world, 1, [("user_text", "contended")])
    real = ctxjob.providers.embed_in_space

    def racing(*a, **kw):
        got = real(*a, **kw)
        if a and a[1]:                                    # the content call, not the canary-only reference call
            world["owner"].execute("INSERT INTO ctx_index_state (space, watermark_seq) VALUES (%s, 999999999) "
                                   "ON CONFLICT (space) DO UPDATE SET watermark_seq = 999999999",
                                   (world["env"].space.name,))
        return got

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", racing)
    with pytest.raises(ctxjob.ConcurrentWalk):
        _tick(app, world)
    assert _chunks(world) == [], "a tick that lost the race wrote chunks"


def test_the_job_is_registered_bounded_and_after_the_mail_embedder():
    from apps.jobs import registry
    job = registry.by_name("ctx_embed_catch_up")
    assert job.run is ctxjob.run_catch_up_job and job.max_batch == ctxjob.MAX_MANIFESTS
    names = [j.name for j in registry.JOBS]
    assert names.index("ctx_embed_catch_up") > names.index("mesh_embed_catch_up")


# ------------------------------------------------------------------ pxx 3231fb, round 2

def test_a_vector_swept_between_planning_and_writing_stops_the_tick_and_writes_nothing(app, world, monkeypatch):
    """Point 1: B plans to REUSE A's vector; before B writes, A's manifest is deleted and the sweep runs. B must not
    commit a chunk naming a missing vector: the tick stops (transient), and the next tick re-embeds and indexes B."""
    a = _batch(world, 1, [("user_text", "the same words")])
    _tick(app, world)
    b = _batch(world, 2, [("user_text", "the same words")])
    real = ctxjob._plan

    def plan_then_sweep(*args, **kw):
        out = real(*args, **kw)
        world["owner"].execute("DELETE FROM shared_memory WHERE id = %s", (a,))
        with world["owner"].cursor(row_factory=ctxjob.dict_row) as cur:
            assert ctxjob._sweep_orphans(cur, world["env"].space) == 1
        return out

    monkeypatch.setattr(ctxjob, "_plan", plan_then_sweep)
    report = _tick(app, world)
    assert report.stopped == "vector_swept" and _chunks(world, b) == []
    monkeypatch.setattr(ctxjob, "_plan", real)
    report = _tick(app, world)
    assert report.manifests_indexed == 1 and report.embedded == 1 and len(_chunks(world, b)) == 1


def test_an_item_deleted_while_embedding_is_not_indexed(app, world, monkeypatch):
    """Point 2: the write transaction re-checks the planned items."""
    m = _batch(world, 1, [("user_text", "about to vanish"), ("assistant_text", "gone soon")])
    seat, src = world["author"]["fallback"], world["src"]
    real = ctxjob._embed

    def embed_then_delete(*args, **kw):
        out = real(*args, **kw)
        world["owner"].execute("DELETE FROM shared_memory WHERE namespace = %s AND key = %s",
                               (world["ns"], f"ctx/{seat}/{src}/0001/000001/0000000001"))
        return out

    monkeypatch.setattr(ctxjob, "_embed", embed_then_delete)
    report = _tick(app, world)
    assert report.manifests_indexed == 0 and report.stopped == "unreadable_retry"
    assert _chunks(world, m) == [] and _state(world)[1:] == (_seq(world, m), 1), "counted as an attempt, not indexed"


def test_a_replay_row_already_done_by_another_walker_is_not_rewritten(app, world, monkeypatch):
    """Point 3: the claim is taken in the write transaction."""
    bad = _batch(world, 1, [("user_text", "late item two")], write_items=False)
    for _ in range(ctxjob.MAX_ATTEMPTS):
        _tick(app, world)
    seq = _seq(world, bad)
    seat, src = world["author"]["fallback"], world["src"]
    v = {"schema": "context.v1", "kind": "item", "seat": seat, "src": src, "gen": 1, "batch": 1, "ordinal": 0,
         "item": "user_text", "dialect": "claude", "adapter_version": "1.23", "time": T0, "text": "late item two",
         "text_sha256": hashlib.sha256(b"late item two").hexdigest()}
    with psycopg.connect(DSN, autocommit=True) as c:
        sr.insert(c, _row(world, f"ctx/{seat}/{src}/0001/000001/0000000000", v))
    world["owner"].execute("UPDATE ctx_dead_letter SET state = 'replay' WHERE seq = %s", (seq,))
    real = ctxjob._plan

    def plan_then_other_walker_finishes(*args, **kw):
        out = real(*args, **kw)
        world["owner"].execute("UPDATE ctx_dead_letter SET state = 'done' WHERE seq = %s", (seq,))
        return out

    monkeypatch.setattr(ctxjob, "_plan", plan_then_other_walker_finishes)
    report = _tick(app, world)
    assert report.replayed == 0 and _chunks(world, bad) == [], "a replay row another walker finished was rewritten"


def test_the_first_manifest_goes_whole_and_a_later_one_stops_at_the_embed_bound(app, world):
    """Point 5, the bound: the first manifest of a tick is embedded whole (else a manifest larger than the bound
    would never index); the second stops the tick when it would pass the bound."""
    _batch(world, 1, [("user_text", "one"), ("assistant_text", "a"), ("user_text", "two"), ("assistant_text", "b")])
    _batch(world, 2, [("user_text", "three")])
    report = _tick(app, world, embed_per_tick=1)
    assert report.manifests_indexed == 1 and report.embedded == 2 and report.stopped == "embed_bound"


def test_the_deadline_is_checked_before_every_embed_call(app, world, monkeypatch):
    """Point 5, the deadline: with one text per call and a deadline already spent, nothing is embedded or written."""
    monkeypatch.setattr(ctxjob, "SUB_BATCH", 1)
    _batch(world, 1, [("user_text", "slow one"), ("assistant_text", "x"), ("user_text", "slow two")])
    report = _tick(app, world, deadline_s=0.0)
    assert report.stopped == "deadline" and _chunks(world) == []


def test_a_mail_job_overdue_past_the_limit_is_walked_anyway_and_reported_as_an_error(app, world, monkeypatch):
    """Point 6: yielding is bounded; past YIELD_MAX_S the index walks and the job reports an error."""
    m = _batch(world, 1, [("user_text", "starved")])
    monkeypatch.setattr(ctxjob, "_mail_behind", lambda cur: True)
    assert _tick(app, world).stopped == "yield_to_mail"
    monkeypatch.setattr(ctxjob, "YIELD_MAX_S", 0)
    with pytest.raises(ctxjob.CtxJobFailed, match="overdue"):
        _tick(app, world)
    assert _state(world)[0] == _seq(world, m), "the walk ran before the error was raised"


def test_an_overdue_tick_that_also_finds_no_provider_still_says_what_each_provider_did(app, world, monkeypatch):
    """Codex on #673: the overdue error was raised before the report was returned, so it hid the provider outage."""
    m = _batch(world, 1, [("user_text", "starved, and the GPU is away")])
    monkeypatch.setattr(ctxjob, "_mail_behind", lambda cur: True)
    assert _tick(app, world).stopped == "yield_to_mail"
    monkeypatch.setattr(ctxjob, "YIELD_MAX_S", 0)
    world["env"].hosts["same"].mode = "down"
    with pytest.raises(ctxjob.CtxJobFailed) as got:
        _tick(app, world)
    line = str(got.value)
    assert "overdue" in line and "then no admitted embed provider" in line and "no attempt was recorded" not in line, line
    assert (_state(world)[0] or 0) == 0, "nothing was indexed"
    world["env"].hosts["same"].mode = "same"                 # CONTROL: with the provider back, only the overdue part is said
    with pytest.raises(ctxjob.CtxJobFailed) as got:
        _tick(app, world)
    assert "overdue" in str(got.value) and "no admitted" not in str(got.value)
    assert _state(world)[0] == _seq(world, m)


def test_a_newest_gen_with_no_chunks_is_still_recorded_as_the_sources_gen(app, world):
    """pxx 51fbd8 point 2: gen 2 whose only item is an omission writes no chunk, but ctx_source_gen says 2, which is
    what retrieval filters on, so gen 1 stops being served."""
    seat, src = world["author"]["fallback"], world["src"]
    _batch(world, 1, [("user_text", "gen one text")])
    v = {"schema": "context.v1", "kind": "item", "seat": seat, "src": src, "gen": 2, "batch": 1, "ordinal": 0,
         "item": "omitted", "omitted_reason": "secret", "dialect": "claude", "adapter_version": "1.23", "time": T0}
    m = {"schema": "context.v1", "kind": "manifest", "seat": seat, "src": src, "gen": 2, "batch": 1, "first": 0,
         "last": 0, "items": [[0, None]],
         "counts": {"written": 0, "omitted_secret": 1, "omitted_client_name": 0, "omitted_too_large": 0}}
    with psycopg.connect(DSN, autocommit=True) as c:
        sr.insert(c, _row(world, f"ctx/{seat}/{src}/0002/000001/0000000000", v))
        gen2 = sr.insert(c, _row(world, f"ctxm/{seat}/{src}/0002/000001", m))
    report = _tick(app, world)
    assert report.manifests_indexed == 2 and _chunks(world, gen2) == []
    assert world["owner"].execute("SELECT gen FROM ctx_source_gen WHERE namespace = %s AND seat = %s AND src = %s",
                                  (world["ns"], seat, src)).fetchone()[0] == 2
    # 051: the omissions-only newest gen retires every gen-1 row from `current` too (pxx e0cf57).
    by_gen = _current_by_gen(world)
    assert by_gen.get((1, False), 0) >= 1 and by_gen.get((1, True), 0) == 0, by_gen
    assert _current_violations(world) == 0


def test_an_older_gen_written_after_a_newer_one_is_not_current(app, world):
    """sql_meshychat/051 (pxx e0cf57): gen 2 is indexed first, then a gen-1 manifest of the same source. The
    ctx_source_gen upsert keeps 2 (GREATEST), and the flip is keyed on that, so the gen-1 rows just inserted (DEFAULT
    true) end the transaction not current. CONTROL: the gen-1 rows were written, so the flip had rows to act on."""
    _batch(world, 1, [("user_text", "the newer gen")], gen=2)
    _tick(app, world)
    _batch(world, 1, [("user_text", "the older gen, walked last")], gen=1)
    report = _tick(app, world)
    assert report.manifests_indexed == 1
    by_gen = _current_by_gen(world)
    assert by_gen.get((1, False), 0) >= 1, f"control: the gen-1 rows were written ({by_gen})"
    assert by_gen.get((1, True), 0) == 0 and by_gen.get((2, True), 0) >= 1 and by_gen.get((2, False), 0) == 0, by_gen
    assert _current_violations(world) == 0


def test_a_new_gen_retires_the_older_rows_in_the_same_commit(app, world):
    """The flip commits with the upsert and the chunks: after the gen-2 tick, gen 1 is not current and gen 2 is, and the
    invariant holds. CONTROL: after the gen-1 tick alone, gen 1 is current."""
    _batch(world, 1, [("user_text", "first gen words")], gen=1)
    _tick(app, world)
    assert _current_by_gen(world).get((1, True), 0) >= 1 and _current_violations(world) == 0, "control"
    _batch(world, 1, [("user_text", "second gen words")], gen=2)
    _tick(app, world)
    by_gen = _current_by_gen(world)
    assert by_gen.get((1, True), 0) == 0 and by_gen.get((1, False), 0) >= 1 and by_gen.get((2, True), 0) >= 1, by_gen
    assert _current_violations(world) == 0


def test_two_seats_with_the_same_src_gen_and_batch_keep_their_own_chunks(app, world, owner):
    """Codex on #387: the batch replacement is bound to the seat."""
    a = _batch(world, 1, [("user_text", "seat one's words")])
    other = mesh._peer(owner, "cxj2")
    mesh._admit(owner, world["ns"], other)
    w2 = dict(world, author=other)
    b = _batch(w2, 1, [("user_text", "seat two's words")])
    report = _tick(app, world)
    assert report.manifests_indexed == 2 and len(_chunks(world, a)) == 1 and len(_chunks(world, b)) == 1


# ------------------------------------------------------------------ a reviewer's cross-family read of #386

def test_a_walker_from_before_a_reset_cannot_commit_even_at_the_same_position(app, world, monkeypatch):
    """a reviewer P2-3: a reset that puts the watermark back where a stale walker stands; the epoch refuses it."""
    _batch(world, 1, [("user_text", "epoch contended")])
    real = ctxjob.providers.embed_in_space

    def resetting(*a, **kw):
        got = real(*a, **kw)
        if a and a[1]:                                    # the content call: another walker reset the walk meanwhile
            world["owner"].execute("UPDATE ctx_index_state SET walk_epoch = walk_epoch + 1 WHERE space = %s",
                                   (world["env"].space.name,))
        return got

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", resetting)
    with pytest.raises(ctxjob.ConcurrentWalk):
        _tick(app, world)
    assert _chunks(world) == [], "a walker from an older epoch wrote chunks"
    assert _state(world)[0] is None, "the watermark moved under an older epoch"


def test_an_older_version_of_a_batch_never_overwrites_the_current_one(app, world):
    """a reviewer P2-2: replay or a re-walk of an old seq is skipped once its manifest row is no longer the head."""
    old = _batch(world, 1, [("user_text", "first version words")])
    world["owner"].execute("UPDATE shared_memory SET is_head = false WHERE id = %s", (old,))
    new = _batch(world, 1, [("user_text", "second version words")], first=50,
                 manifest_override={"version": 2, "parent_id": old})
    _tick(app, world)
    assert _chunks(world, old) == [] and len(_chunks(world, new)) == 1
    world["owner"].execute("UPDATE ctx_index_state SET watermark_seq = NULL WHERE space = %s",
                           (world["env"].space.name,))
    _tick(app, world, max_manifests=1)                    # a re-walk's first tick reaches only the old version
    assert _chunks(world, old) == [] and len(_chunks(world, new)) == 1, "the old version came back over the new"


def test_a_rewalk_passes_a_dead_lettered_manifest_without_stalling(app, world):
    """a reviewer P2-4: a dead manifest is replay's business; the walk does not retry it MAX_ATTEMPTS times again."""
    poison = _batch(world, 1, [("user_text", "never arrives")], write_items=False)
    for _ in range(ctxjob.MAX_ATTEMPTS):
        _tick(app, world)
    assert _state(world)[0] == _seq(world, poison), "control: the poison manifest is dead-lettered"
    good = _batch(world, 2, [("user_text", "after the poison")])
    world["owner"].execute("UPDATE ctx_index_state SET watermark_seq = NULL WHERE space = %s",
                           (world["env"].space.name,))
    report = _tick(app, world)
    assert report.manifests_indexed == 1 and _state(world)[0] == _seq(world, good)
    assert _state(world)[2] == 0, "the re-walk counted attempts on the dead manifest again"


@pytest.mark.parametrize("repair", [True, False])
def test_a_replay_planned_before_a_reset_writes_nothing(app, world, monkeypatch, repair):
    """pxx 69c96a: walk_epoch fences replay too, on the success write and on the failure write."""
    text = "replay fenced " + ("ok" if repair else "bad")
    bad = _batch(world, 1, [("user_text", text)], write_items=False)
    for _ in range(ctxjob.MAX_ATTEMPTS):
        _tick(app, world)
    seq = _seq(world, bad)
    if repair:
        seat, src = world["author"]["fallback"], world["src"]
        v = {"schema": "context.v1", "kind": "item", "seat": seat, "src": src, "gen": 1, "batch": 1, "ordinal": 0,
             "item": "user_text", "dialect": "claude", "adapter_version": "1.23", "time": T0, "text": text,
             "text_sha256": hashlib.sha256(text.encode()).hexdigest()}
        with psycopg.connect(DSN, autocommit=True) as c:
            sr.insert(c, _row(world, f"ctx/{seat}/{src}/0001/000001/0000000000", v))
    world["owner"].execute("UPDATE ctx_dead_letter SET state = 'replay' WHERE seq = %s", (seq,))
    before = world["owner"].execute("SELECT state, attempts FROM ctx_dead_letter WHERE seq = %s", (seq,)).fetchone()
    real = ctxjob._load_items

    def load_then_reset(*a, **kw):                        # only replay loads items here: the walk has nothing new
        try:
            return real(*a, **kw)
        finally:
            world["owner"].execute("UPDATE ctx_index_state SET walk_epoch = walk_epoch + 1 WHERE space = %s",
                                   (world["env"].space.name,))

    monkeypatch.setattr(ctxjob, "_load_items", load_then_reset)
    with pytest.raises(ctxjob.ConcurrentWalk):
        _tick(app, world)
    assert world["owner"].execute("SELECT state, attempts FROM ctx_dead_letter WHERE seq = %s",
                                  (seq,)).fetchone() == before, "the dead letter moved under an older epoch"
    assert _chunks(world, bad) == [], "a replay from an older epoch wrote chunks"


def test_a_manifest_cut_by_the_deadline_keeps_its_embedded_vectors_and_resumes(app, world, monkeypatch):
    """Codex on #386: sub-batches finished before the deadline are kept, so the next tick embeds only the rest."""
    monkeypatch.setattr(ctxjob, "SUB_BATCH", 1)
    monkeypatch.setattr(ctxjob, "ORPHAN_GRACE_S", 3600)   # production: the kept vectors are not swept meanwhile
    texts = [("user_text", f"turn {i} " + "x" * 3000) for i in range(3)]
    m = _batch(world, 1, texts)
    calls = []
    real = ctxjob.providers.embed_in_space

    def counting(*a, **kw):
        got = real(*a, **kw)
        if a and a[1]:
            calls.append(len(a[1]))
            if len(calls) == 1:                           # the deadline lands after the first content call
                monkeypatch.setattr(ctxjob, "_now", lambda: float("inf"))
        return got

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", counting)
    first = _tick(app, world, deadline_s=60)
    assert first.stopped == "deadline" and _chunks(world, m) == []
    kept = world["owner"].execute("SELECT count(*) FROM mesh_ctx_vectors WHERE space = %s",
                                  (world["env"].space.name,)).fetchone()[0]
    assert kept == 1, "the finished sub-batch was thrown away"
    monkeypatch.setattr(ctxjob, "_now", ctxjob.time.monotonic)            # the real clock and provider again
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", real)
    second = _tick(app, world)
    assert second.manifests_indexed == 1 and second.reused >= 1 and len(_chunks(world, m)) >= 1


def test_an_unfinished_manifests_kept_vectors_survive_a_sweep_past_the_grace(app, world, monkeypatch):
    """Codex on #389: a manifest embedded over more than ORPHAN_GRACE_S of ticks keeps its earliest kept vectors
    (sql_meshychat/050). CONTROL, in a rolled-back transaction: with the marker cleared the same sweep deletes them, so
    the marker is what spares them. Once the manifest is written the next sweep clears it."""
    from psycopg.rows import dict_row
    from apps.core import rls
    monkeypatch.setattr(ctxjob, "SUB_BATCH", 1)
    monkeypatch.setattr(ctxjob, "ORPHAN_GRACE_S", 3600)
    m = _batch(world, 1, [("user_text", f"turn {i} " + "y" * 3000) for i in range(3)])
    real = ctxjob.providers.embed_in_space
    calls = []

    def counting(*a, **kw):
        got = real(*a, **kw)
        if a and a[1]:
            calls.append(1)
            monkeypatch.setattr(ctxjob, "_now", lambda: float("inf"))      # the deadline lands after the first call
        return got

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", counting)
    assert _tick(app, world, deadline_s=60).stopped == "deadline" and _vectors(world) == 1
    space = world["env"].space.name
    seqs, kept_at = world["owner"].execute("SELECT kept_seqs, kept_at FROM ctx_index_state WHERE space = %s",
                                           (space,)).fetchone()
    assert seqs == [_seq(world, m)] and kept_at is not None
    # Two hours later, ticks still unfinished: the vector and the marker are both past the grace.
    world["owner"].execute("UPDATE mesh_ctx_vectors SET created_at = created_at - interval '2 hours' WHERE space = %s",
                           (space,))
    world["owner"].execute("UPDATE ctx_index_state SET kept_at = kept_at - interval '2 hours' WHERE space = %s", (space,))
    space_obj = world["env"].space
    # Each direct sweep starts due: its due check compares swept_at, written by the sweep before it in another
    # session's transaction, with this transaction's now(), which can be the earlier of the two (gate fg673d: the
    # control returned 0 inside the full run, 1 alone). The marker is what this test is about, not the cool-down.
    world["owner"].execute("UPDATE ctx_index_state SET swept_at = NULL WHERE space = %s", (space,))
    with rls.projection_writer(app):
        with app.cursor(row_factory=dict_row) as cur:
            assert ctxjob._sweep_orphans(cur, space_obj) == 0
    assert _vectors(world) == 1, "the sweep took an unfinished manifest's kept vector"
    with world["owner"].transaction():
        world["owner"].execute("UPDATE ctx_index_state SET kept_seqs = NULL, kept_at = NULL, swept_at = NULL "
                               "WHERE space = %s", (space,))
        with world["owner"].cursor(row_factory=dict_row) as cur:
            assert ctxjob._sweep_orphans(cur, space_obj) == 1, "control: without the marker the grace alone sweeps it"
        raise psycopg.Rollback()
    assert _vectors(world) == 1

    monkeypatch.setattr(ctxjob, "_now", ctxjob.time.monotonic)
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", real)
    resumed = _tick(app, world)
    assert resumed.manifests_indexed == 1 and resumed.reused >= 1, "the kept vector was not reused"
    _tick(app, world)                                                    # the next sweep sees the manifest finished
    assert world["owner"].execute("SELECT kept_seqs, kept_at FROM ctx_index_state WHERE space = %s",
                                  (space,)).fetchone() == (None, None)


def _kept_world(app, world, monkeypatch):
    """The state row, the production grace, and helpers: keep one vector for a seq, age everything, sweep, count."""
    import numpy as np
    from psycopg.rows import dict_row
    from apps.core import rls
    from apps.meshsem import spaces
    monkeypatch.setattr(ctxjob, "ORPHAN_GRACE_S", 3600)
    sp = world["env"].space
    o = world["owner"]
    o.execute("INSERT INTO ctx_index_state (space) VALUES (%s) ON CONFLICT (space) DO NOTHING", (sp.name,))

    def keep(sha, seq):
        ctxjob._keep_vectors(app, sp, {sha: spaces.encode(np.ones(sp.dims, dtype=np.float32))}, seq)

    def age():
        o.execute("UPDATE mesh_ctx_vectors SET created_at = created_at - interval '2 hours' WHERE space = %s", (sp.name,))
        o.execute("UPDATE ctx_index_state SET kept_at = kept_at - interval '2 hours' WHERE space = %s", (sp.name,))

    def sweep(conn=app):
        if conn is app:
            with rls.projection_writer(app):
                with app.cursor(row_factory=dict_row) as cur:
                    return ctxjob._sweep_orphans(cur, sp)
        with conn.cursor(row_factory=dict_row) as cur:
            return ctxjob._sweep_orphans(cur, sp)

    def has(sha):
        return o.execute("SELECT count(*) FROM mesh_ctx_vectors WHERE space = %s AND text_sha256 = %s",
                         (sp.name, sha)).fetchone()[0] == 1

    return sp, o, keep, age, sweep, has


def test_a_finished_replay_does_not_release_an_unfinished_main_manifests_kept_vectors(app, world, monkeypatch):
    """codex-pxx-cli round 2 P2-1: replay 50 keeps after main 100, then completes while 100 is still unfinished; 100's
    vector A survives the sweep past the grace. CONTROL, rolled back: with only replay 50 in the set (the single-seq
    marker before the fix) the same sweep deletes A."""
    sp, o, keep, age, sweep, has = _kept_world(app, world, monkeypatch)
    m50 = _batch(world, 1, [("user_text", "replayed")])
    m100 = _batch(world, 2, [("user_text", "still embedding")])
    s50, s100 = _seq(world, m50), _seq(world, m100)
    o.execute("UPDATE ctx_index_state SET watermark_seq = %s WHERE space = %s", (s50, sp.name))
    o.execute("INSERT INTO ctx_dead_letter (seq, memory_id, space, reason, attempts, state) VALUES "
              "(%s, %s, %s, 'r', 5, 'replay')", (s50, m50, sp.name))
    a, b = "a" * 64, "b" * 64
    keep(a, s100)
    keep(b, s50)
    assert o.execute("SELECT kept_seqs FROM ctx_index_state WHERE space = %s", (sp.name,)).fetchone()[0] == [s100, s50]
    o.execute("UPDATE ctx_dead_letter SET state = 'done' WHERE space = %s AND seq = %s", (sp.name, s50))
    age()
    with o.transaction():
        o.execute("UPDATE ctx_index_state SET kept_seqs = ARRAY[%s]::bigint[] WHERE space = %s", (s50, sp.name))
        sweep(o)
        assert not has(a), "control: a marker naming only the finished replay releases A"
        raise psycopg.Rollback()
    sweep()
    assert has(a), "a finished replay released an unfinished main manifest's kept vector"
    assert o.execute("SELECT kept_seqs FROM ctx_index_state WHERE space = %s", (sp.name,)).fetchone()[0] == [s100]


def test_a_deleted_kept_manifest_releases_the_marker(app, world, monkeypatch):
    """codex-pxx-cli round 2 P2-2: the kept manifest is deleted and no later manifest moves the watermark; the next
    sweep clears the marker and the grace applies again. CONTROL: before the delete the same sweep spares it."""
    sp, o, keep, age, sweep, has = _kept_world(app, world, monkeypatch)
    m = _batch(world, 1, [("user_text", "never finished")])
    a = "c" * 64
    keep(a, _seq(world, m))
    age()
    sweep()
    assert has(a), "control: while the manifest is still to walk, its kept vector is spared"
    o.execute("DELETE FROM shared_memory WHERE id = %s", (m,))
    sweep()
    assert o.execute("SELECT kept_seqs, kept_at FROM ctx_index_state WHERE space = %s",
                     (sp.name,)).fetchone() == (None, None)
    sweep()
    assert not has(a), "a gone manifest still pinned its kept vector"


def test_the_sweep_runs_at_most_every_sweep_interval(app, world, monkeypatch):
    """Codex on #386: the anti-join over the space's vectors is not paid on every tick."""
    monkeypatch.setattr(ctxjob, "SWEEP_EVERY_S", 3600)
    m = _batch(world, 1, [("user_text", "swept later")])
    _tick(app, world)                                     # sweeps (never swept yet) and indexes
    world["owner"].execute("DELETE FROM shared_memory WHERE id = %s", (m,))
    assert _tick(app, world).orphans_swept == 0, "swept again inside the interval"
    world["owner"].execute("UPDATE ctx_index_state SET swept_at = now() - interval '2 hours' WHERE space = %s",
                           (world["env"].space.name,))
    assert _tick(app, world).orphans_swept == 1, "the interval passed and the orphan stayed"


def test_ticks_that_cannot_embed_one_sub_batch_fail_loudly(app, world, monkeypatch):
    """pxx aad257: a provider slower than the tick makes no progress; after DEADLINE_STUCK_TICKS that is an error,
    not rows 0 reported as ok. Control: the ticks before it return normally."""
    _batch(world, 1, [("user_text", "too slow to embed")])
    real = ctxjob.providers.embed_in_space

    def slow(*a, **kw):
        if a and a[1]:                                    # the content call: the deadline passes before it returns
            monkeypatch.setattr(ctxjob, "_now", lambda: float("inf"))
            raise ctxjob._Deadline({})
        return real(*a, **kw)

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", slow)
    for _ in range(ctxjob.DEADLINE_STUCK_TICKS - 1):
        monkeypatch.setattr(ctxjob, "_now", ctxjob.time.monotonic)
        assert _tick(app, world).stopped == "deadline"
    monkeypatch.setattr(ctxjob, "_now", ctxjob.time.monotonic)
    with pytest.raises(ctxjob.CtxJobFailed):
        _tick(app, world)


def _slow_provider(monkeypatch, per_call_s):
    """A provider whose content calls each take `per_call_s` of a fake clock (the ctxjob._now seam), and that fails
    as EmbedUnavailable when the budget it is given is shorter, as embed_in_space's own timeout does."""
    real = ctxjob.providers.embed_in_space
    clock = {"t": ctxjob.time.monotonic()}

    def fake(*a, budget_s=20.0, **kw):
        if not (a and a[1]):                              # the reference call: not timed
            return real(*a, budget_s=budget_s, **kw)
        if budget_s < per_call_s:
            raise ctxjob.providers.EmbedUnavailable("timed out", [{"provider": "fake", "outcome": "timeout"}])
        clock["t"] += per_call_s
        return real(*a, budget_s=budget_s, **kw)

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", fake)
    monkeypatch.setattr(ctxjob, "_now", lambda: clock["t"])
    return clock


@pytest.mark.parametrize("path", ["walk", "replay"])
def test_a_call_that_does_not_fit_the_tick_keeps_what_finished_and_the_manifest_commits(app, world, monkeypatch,
                                                                                          path):
    """pxx 9a27ae: the provider's timeout (EmbedUnavailable) after finished sub-batches is progress, not an outage."""
    monkeypatch.setattr(ctxjob, "SUB_BATCH", 1)
    monkeypatch.setattr(ctxjob, "ORPHAN_GRACE_S", 3600)
    texts = [("user_text", f"slow turn {i} " + "y" * 3000) for i in range(4)]
    m = _batch(world, 1, texts, write_items=(path == "walk"))
    if path == "replay":                                  # dead-letter it, repair it, mark it for replay
        for _ in range(ctxjob.MAX_ATTEMPTS):
            _tick(app, world)
        seat, src = world["author"]["fallback"], world["src"]
        with psycopg.connect(DSN, autocommit=True) as c:
            for i, (kind, text) in enumerate(texts):
                v = {"schema": "context.v1", "kind": "item", "seat": seat, "src": src, "gen": 1, "batch": 1,
                     "ordinal": i, "item": kind, "dialect": "claude", "adapter_version": "1.23", "time": T0,
                     "text": text, "text_sha256": hashlib.sha256(text.encode()).hexdigest()}
                sr.insert(c, _row(world, f"ctx/{seat}/{src}/0001/000001/{i:010d}", v))
        world["owner"].execute("UPDATE ctx_dead_letter SET state = 'replay' WHERE seq = %s", (_seq(world, m),))
    clock = _slow_provider(monkeypatch, per_call_s=8.0)
    counts = []
    for _ in range(10):
        _tick(app, world, deadline_s=30)                 # each tick's deadline is _now() + 30 on the fake clock
        counts.append(world["owner"].execute("SELECT count(*) FROM mesh_ctx_vectors WHERE space = %s",
                                             (world["env"].space.name,)).fetchone()[0])
        if _chunks(world, m):
            break
    assert _chunks(world, m), f"the manifest never committed; vectors per tick {counts}"
    assert counts[0] >= 1 and len(counts) >= 2, f"control: the first tick was cut short and kept work ({counts})"


def test_a_chunk_spans_its_items_earliest_and_latest_time_not_their_order():
    """pxx 4dd00a: times need not increase with the ordinal; the since filter and retention read these bounds."""
    items = [{"ordinal": 0, "item": "user_text", "text": "asked at ten", "time": "2026-10-24T10:00:00Z"},
             {"ordinal": 1, "item": "assistant_text", "text": "answered at nine", "time": "2026-10-24T09:00:00Z"}]
    (c,) = ctxjob.turn_chunks(items)
    assert (c.time_first, c.time_last) == ("2026-10-24T09:00:00Z", "2026-10-24T10:00:00Z")
    assert (c.first_ord, c.last_ord) == (0, 1) and c.text.index("ten") < c.text.index("nine"), "text keeps ordinal order"


def test_an_item_with_a_bad_ordinal_dead_letters_instead_of_failing_the_tick(app, world):
    """pxx 4dd00a INFO: a row written around the validator is Unreadable, so the walk records it and moves on."""
    seat, src = world["author"]["fallback"], world["src"]
    m = _batch(world, 1, [("user_text", "bad ordinal")], write_items=False)
    v = {"schema": "context.v1", "kind": "item", "seat": seat, "src": src, "gen": 1, "batch": 1, "ordinal": "zero",
         "item": "user_text", "dialect": "claude", "adapter_version": "1.23", "time": T0, "text": "bad ordinal",
         "text_sha256": hashlib.sha256(b"bad ordinal").hexdigest()}
    with psycopg.connect(DSN, autocommit=True) as c:
        sr.insert(c, _row(world, f"ctx/{seat}/{src}/0001/000001/0000000000", v))
    for _ in range(ctxjob.MAX_ATTEMPTS):
        _tick(app, world)                                 # no exception escapes
    assert _state(world)[0] == _seq(world, m), "the manifest was dead-lettered and the walk moved past it"


def _replay_only(world, app, text):
    """A dead-lettered manifest, repaired and marked 'replay', with nothing else to walk. Returns its id."""
    bad = _batch(world, 1, [("user_text", text)], write_items=False)
    for _ in range(ctxjob.MAX_ATTEMPTS):
        _tick(app, world)
    seat, src = world["author"]["fallback"], world["src"]
    v = {"schema": "context.v1", "kind": "item", "seat": seat, "src": src, "gen": 1, "batch": 1, "ordinal": 0,
         "item": "user_text", "dialect": "claude", "adapter_version": "1.23", "time": T0, "text": text,
         "text_sha256": hashlib.sha256(text.encode()).hexdigest()}
    with psycopg.connect(DSN, autocommit=True) as c:
        sr.insert(c, _row(world, f"ctx/{seat}/{src}/0001/000001/0000000000", v))
    world["owner"].execute("UPDATE ctx_dead_letter SET state = 'replay' WHERE seq = %s", (_seq(world, bad),))
    return bad


def test_a_replay_only_tick_reports_a_provider_outage(app, world):
    """pxx 52bfc9: with only replay work and the embedder down, the tick says provider_unavailable, not ok."""
    _replay_only(world, app, "replay with the embedder down")
    world["env"].hosts["same"].mode = "down"
    report = _tick(app, world)
    assert report.replayed == 0 and report.stopped == "provider_unavailable"
    assert report.attempts, "a replay-only outage carries what each provider did, as the main walk does"
    world["env"].hosts["same"].mode = "same"                 # control: back up, the replay completes
    assert _tick(app, world).replayed == 1


def test_a_replay_that_cannot_fit_the_tick_fails_loudly_after_the_stuck_limit(app, world, monkeypatch):
    """pxx 52bfc9 / 52be95: a replay-only stall on the deadline feeds DEADLINE_STUCK_TICKS like the main walk."""
    _replay_only(world, app, "replay too slow to embed")
    real = ctxjob.providers.embed_in_space

    def slow(*a, **kw):
        if a and a[1]:                                    # the content call: the deadline passes first
            raise ctxjob._Deadline({})
        return real(*a, **kw)

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", slow)
    for _ in range(ctxjob.DEADLINE_STUCK_TICKS - 1):
        assert _tick(app, world).stopped == "deadline"
    with pytest.raises(ctxjob.CtxJobFailed):
        _tick(app, world)


def test_the_provider_failure_line_names_each_provider_and_its_reason():
    """The job's last_error must say WHY (id, verdict, reason), as embedjob and graphwalk do; not only that no provider
    was admitted. No database."""
    refusal = {"id": "embed-hqb-5090", "verdict": "not_admitted",
               "reason": "a canary is at cosine 0.998000 to the reference, below 0.999: a DIFFERENT space",
               "min_cosine": 0.998}
    report = ctxjob.Report("space-x", True, True, 3, 1, 0, 0, 0, 0, 0, 0, "provider_unavailable", True,
                           (refusal, refusal))
    line = ctxjob.provider_failure_message(report)
    assert line.startswith("space-x: 1 manifest(s) indexed, then no admitted embed provider. ")
    assert "embed-hqb-5090: not_admitted (a canary is at cosine 0.998000" in line
    assert line.count("embed-hqb-5090") == 1, "the same attempt is not repeated"
    empty = ctxjob.provider_failure_message(ctxjob.Report("space-x", True, True, 0, 0, 0, 0, 0, 0, 0, 0,
                                                          "provider_unavailable", True))
    assert "no attempt was recorded" in empty
    long_one = {"id": "p", "verdict": "failed", "reason": "x" * 900}
    long_reason = ctxjob.provider_failure_message(ctxjob.Report(
        "s", True, True, 0, 0, 0, 0, 0, 0, 0, 0, "provider_unavailable", True, (long_one,)))
    assert len(long_reason) < 400, "a long provider reason is cut"


def _outage(n, *, reason="r" * 200, stopped="provider_unavailable", name="p"):
    attempts = tuple({"id": f"{name}{i:03d}", "verdict": "failed", "reason": f"{i:03d}" + reason} for i in range(n))
    return ctxjob.Report("space-x", True, True, 3, 1, 0, 0, 0, 0, 0, 0, stopped, True, attempts)


def test_the_stored_failure_line_never_loses_a_provider_silently():
    """Codex on #673: the runner cuts the WHOLE error, so a line of long reasons lost its last providers. This builds the
    text the runner stores and checks nothing is cut. No database."""
    from apps.jobs import runner

    def stored(message):
        full = f"CtxJobFailed: {message}"
        assert full == full[:runner.LAST_ERROR_MAX], (len(full), "the runner would cut it")
        return full

    for build in (ctxjob.provider_failure_message, ctxjob.overdue_failure_message):
        for n in (1, 2, 7, 8, 9, 10, 11, 20, 40, 60):
            line = stored(build(_outage(n)))
            assert all(f"p{i:03d}: failed" in line for i in range(n)), (build.__name__, n, line)
            assert "more not shown" not in line
        # Too many for even the ids: the line says exactly how many it left out, and the two numbers add up.
        for n in (200, 1000):
            line = stored(build(_outage(n)))
            shown = sum(f"p{i:03d}: failed" in line for i in range(n))
            assert 0 < shown < n and f"and {n - shown} more not shown" in line, (build.__name__, n, shown, line)
    # Short reasons are shown whole, with no note about cutting.
    short = ctxjob.provider_failure_message(_outage(10, reason="x"))
    assert "p009: failed (009x)" in short and "reasons" not in short
    # The overdue line adds nothing about providers when the tick didn't stop for one.
    assert "provider" not in ctxjob.overdue_failure_message(_outage(0, stopped=None))


def _named(ids, *, reason="HTTP 503", space="space-x"):
    attempts = tuple({"id": i, "verdict": "failed", "reason": reason} for i in ids)
    return ctxjob.Report(space, True, True, 0, 0, 0, 0, 0, 0, 0, 0, "provider_unavailable", True, attempts)


_BOTH = (ctxjob.provider_failure_message, ctxjob.overdue_failure_message)


def test_providers_whose_long_ids_share_a_beginning_stay_separate():
    """Codex on 7fad444b: ids were cut at 80 characters BEFORE duplicates were removed, so two providers became one."""
    for build in _BOTH:
        a, b = "x" * 80 + "A", "x" * 80 + "B"
        line = build(_named([a, b, a]))
        assert line.count(f"{a}: failed") == 1 and line.count(f"{b}: failed") == 1, "full ids are shown when they fit"
        # Too long to show in full: shorter labels, still one for each provider and all different.
        line = build(_named(["q" * 5000 + str(i) for i in range(5)]))
        labels = re.findall(r"q{60}\{#[0-9a-f]{8}\}: failed", line)
        assert len(labels) == len(set(labels)) == 5 and "not shown" not in line, line
        # Too many even for short labels: shown and not shown add up to the real number of providers.
        for n in (50, 400):
            line = build(_named(["q" * 5000 + str(i) for i in range(n)]))
            shown = set(re.findall(r"q{60}\{#[0-9a-f]{8}\}: failed", line))
            assert 0 < len(shown) < n and line.endswith(f"and {n - len(shown)} more not shown"), (n, line)
            assert len(line) <= ctxjob.FAILURE_LINE_MAX
        # One provider with two different verdicts keeps both of them, whatever the reasons.
        two = _named(["p"])
        two = dataclasses.replace(two, attempts=two.attempts + ({"id": "p", "verdict": "not_admitted", "reason": "r"},))
        assert "p: failed" in build(two) and "p: not_admitted" in build(two)


def test_no_provider_is_left_out_while_all_of_them_fit():
    """Codex on 7fad444b: at 129 providers, the optional note about reasons pushed out ids that fit without it. This works
    out the limit separately, for every count on both sides of it."""
    crossed = set()
    for space in ("space-x", "s" * 40, "s" * 80, "s" * 500):
        head = f"{space[:80]}: 0 manifest(s) indexed, then no admitted embed provider. "
        for n in range(90, 180):
            ids = [f"p{i:03d}" for i in range(n)]
            whole = head + "; ".join(f"{i}: failed" for i in ids)
            line = ctxjob.provider_failure_message(_named(ids, reason="r" * 200, space=space))
            shown = sum(f"{i}: failed" in line for i in ids)
            fits = len(whole) <= ctxjob.FAILURE_LINE_MAX
            crossed.add(fits)
            assert len(line) <= ctxjob.FAILURE_LINE_MAX
            if fits:
                assert shown == n and "more not shown" not in line, (space[:5], n, len(whole), line[-60:])
            else:
                assert line.endswith(f"and {n - shown} more not shown"), (n, line[-60:])
                # and it shows as many as it can: one more label, with the count after it, would not fit
                one_more = head + "; ".join(f"{i}: failed" for i in ids[:shown + 1])
                rest = n - shown - 1
                assert len(one_more) + (len(f"; and {rest} more not shown") if rest else 0) > ctxjob.FAILURE_LINE_MAX
    assert crossed == {True, False}, "CONTROL: both sides of the limit were tested"
    # A very long space name can't push the line past the limit either.
    for build in _BOTH:
        assert len(build(_named(["p"], space="s" * 9000))) <= ctxjob.FAILURE_LINE_MAX


def test_shortening_never_makes_an_id_longer_or_leaves_out_one_that_fits():
    """Codex on b77891db: every id over 60 characters became longer than 60, so slightly longer ids got no shorter, and
    two providers were left out although all 24 fitted. A short label is now at most 60 + 3 + 8 = 71 characters."""
    for size in range(1, 140):
        full = "m" * size
        label = ctxjob._short_ids([full])[full]
        assert len(label) == min(size, 71) and (label == full) == (size <= 71), (size, label)
    mixed = ["L" * 2500] + [f"{i:02d}" + "m" * 59 for i in range(23)]          # one long id, and 23 of 61 characters
    for build in _BOTH:
        for count in range(2, len(mixed) + 1):
            line = build(_named(mixed[:count], reason="r" * 200))
            shown = line.count(": failed")
            assert len(line) <= ctxjob.FAILURE_LINE_MAX
            assert shown == count or line.endswith(f"and {count - shown} more not shown"), (build.__name__, count, line[-60:])
    whole = ctxjob.provider_failure_message(_named(mixed, reason="r" * 200))
    assert whole.count(": failed") == 24 and "not shown" not in whole, "Codex's example: all 24 fit, so all 24 are shown"
    assert all(i in whole for i in mixed[1:]), "the 61-character ids are shown in full"


@pytest.mark.parametrize("bad", ["\x00", "\n", "\r", "\x1b", chr(0xD800), chr(0xDFFF), chr(0x2028), chr(0x7F)])
def test_an_unusual_character_in_an_id_can_never_replace_the_failure_line(bad):
    """Codex on b77891db: a lone surrogate made the hash raise, and a NUL can't be stored in PostgreSQL text. In a short id,
    in a long id that must be shortened, at any position, and in the verdict and the reason."""
    from apps.jobs import runner

    mark = f"{{u+{ord(bad):x}}}"
    for build in _BOTH:
        for provider in ("p" + bad, "q" * 70 + bad + "z", "q" * 5000 + bad, bad + "q" * 5000, "q" * 40 + bad + "q" * 5000):
            report = _named([provider, provider + "other"], reason="why " + bad)
            report = dataclasses.replace(report, attempts=report.attempts + ({"id": "v", "verdict": "no" + bad, "reason": ""},))
            stored = f"CtxJobFailed: {build(report)}"
            stored.encode("utf-8")                                    # what PostgreSQL is sent: no lone surrogate
            assert "\x00" not in stored and stored.isprintable() and len(stored) <= runner.LAST_ERROR_MAX
            assert "no admitted embed provider" in stored, "the real failure is still what it says"
            assert f"v: no{mark}" in stored and stored.count(": failed") == 2, stored
    # What is shown can't be confused with a real id that spells the same thing.
    line = ctxjob.provider_failure_message(_named(["a" + bad, "a" + mark]))
    assert f"a{mark}: failed" in line and "a{" + mark + ": failed" in line, line


def test_two_short_labels_are_never_the_same(monkeypatch):
    """Two long ids can share their first 60 characters AND the first 8 hex digits of their hash. Then every hash in the
    line gets longer. A real pair is too rare to find, so the hash is replaced with one whose first 8 digits never differ."""
    class _Hash:
        def __init__(self, data):
            self.data = data

        def hexdigest(self):
            return "0" * 8 + hashlib.sha256(self.data).hexdigest()[8:]

    class _Hashlib:
        sha256 = _Hash

    ids = ["q" * 3000 + str(i) for i in range(3)]
    plain = ctxjob._short_ids(ids)
    assert all(len(label) == 71 for label in plain.values()), "CONTROL: the 8-digit labels are normally enough"
    monkeypatch.setattr(ctxjob, "hashlib", _Hashlib)
    labels = ctxjob._short_ids(ids)
    assert len(set(labels.values())) == 3 and all(len(label) == 60 + 3 + 16 for label in labels.values()), labels
    line = ctxjob.provider_failure_message(_named(ids))
    assert line.count(": failed") == 3 and all(label in line for label in labels.values())


#: Everything _shown can write, and everything a short label can be. No text matches both.
_WHOLE = re.compile(r"(?:[^{]|\{\{|\{u\+[0-9a-f]+\})*", re.S)
_SHORT = re.compile(r"(?:[^{]|\{\{|\{u\+[0-9a-f]+\})*\{#(?:[0-9a-f]{8}|[0-9a-f]{16}|[0-9a-f]{64})\}", re.S)


def test_no_real_id_can_look_like_another_ids_short_label():
    """Codex on 1df44cd1: a real id could spell out another id's label at every hash length, so the last step still left two
    the same. Here real ids spell out every label of a long id, as it was written before and as it is written now."""
    long_id = "q" * 3000
    digest = hashlib.sha256(long_id.encode()).hexdigest()
    spelled = [start + form.format(digest[:n]) for start in ("q" * 60, "q" * 59, "")
               for n in ctxjob._HASH_LENGTHS for form in ("~{}", "{{#{}}}", "{{{{#{}}}")]
    for ids in ([long_id, *spelled], [*spelled, long_id]):                     # whichever comes first
        labels = ctxjob._short_ids(ids)
        assert len(set(labels.values())) == len(ids)
        assert labels[long_id] == "q" * 60 + "{#" + digest[:8] + "}", "no real id made the hash longer"
        for full, label in labels.items():
            assert bool(_SHORT.fullmatch(label)) != bool(_WHOLE.fullmatch(label)), label
            assert _WHOLE.fullmatch(ctxjob._shown(full)) and not _SHORT.fullmatch(ctxjob._shown(full))
    for build in _BOTH:                                                        # and in both failure lines
        for real in spelled:
            line = build(_named([long_id, real]))
            labels = ctxjob._short_ids([long_id, real])                        # a long real id is shortened too
            assert labels[long_id] != labels[real] and line.count(": failed") == 2, line
            assert all(line.count(f"{label}: failed") == 1 for label in labels.values()), (labels, line)


def test_a_short_label_is_never_cut_inside_a_doubled_brace_or_a_code_point():
    """A cut there would leave half of it at the end. With the marker after it, a left-over "{" would look like a real one."""
    for size in range(40, 62):
        for special in ("{", chr(0), chr(0xD800), chr(0x10FFFF), "{" * 5):
            full = "q" * size + special + "z" * 3000
            label = ctxjob._short_ids([full])[full]
            start = label[:label.rindex("{#")]
            assert _SHORT.fullmatch(label) and not _WHOLE.fullmatch(label) and len(start) <= ctxjob._SHORT_ID, label
            # the start is whole pieces from the front of the full text: the longest run of them that fits
            pieces = ctxjob._pieces(full)
            kept = next(n for n in range(ctxjob._SHORT_ID + 1, -1, -1) if len("".join(pieces[:n])) <= ctxjob._SHORT_ID)
            assert start == "".join(pieces[:kept])
            # CONTROL: the real id this label would be mistaken for has another label
            twin = start.replace("{{", "{") + label[len(start):]
            both = ctxjob._short_ids([full, twin])
            assert both[full] == label and both[twin] != label


def test_even_two_equal_full_hashes_get_different_labels(monkeypatch):
    """The last step. A real SHA-256 collision can't be made, so the hash is replaced with one that is always the same."""
    class _Hash:
        def __init__(self, _data):
            pass

        def hexdigest(self):
            return "a" * 64

    class _Hashlib:
        sha256 = _Hash

    monkeypatch.setattr(ctxjob, "hashlib", _Hashlib)
    ids = ["q" * 300 + str(i) for i in range(3)]
    labels = ctxjob._short_ids(ids)
    assert len(set(labels.values())) == 3
    assert labels[ids[0]] == "q" * 60 + "{#" + "a" * 64 + "}" and [labels[i] for i in ids[1:]] == ids[1:], "the first is short, the rest whole"
    assert ctxjob._short_ids(ids) == labels, "the same ids always get the same labels"
    many = ["q" * 3000 + str(i) for i in range(5)]
    for build in _BOTH:                                                        # whole ids that don't fit are still counted
        line = build(_named(many))
        shown = line.count(": failed")
        assert len(line) <= ctxjob.FAILURE_LINE_MAX and line.endswith(f"and {len(many) - shown} more not shown") and shown == 1
