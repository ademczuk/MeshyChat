"""C4 wake guards (tools/postbox/wake_guards.py; spec c4-wake-guards SPEC-v1): the cooldown with its deferral cap
(G2), the per-sender hop limit (G4), named reasons and the status row (G7, C6), each OFF unless set. Server-free and
database-free: pure checks with fake clocks, the bank's part against a spool file, then the channel loop (the settle
tests' rig). The last sections are the fixes of review round 1 (oxxxxxx 7c0fef: one Codex read and one Claude read
of ca51e0ed), each named by its item.

Run:  env -u MESHY_POSTBOX_CONFIG -u MESHY_IDENTITY <venv>/python -I -B -m pytest -q -p no:cacheprovider --noconftest
      tests/test_wake_guards.py tests/test_postbox_delivery_bank.py
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from tests.test_postbox_channel_lock_retry import Stop, channel, kinds, rig  # noqa: F401  (the fixtures)
from tests.test_postbox_delivery_bank import append, message, setup, wanted
from tests.test_postbox_settle import W0, clocked, delivered, iso, offset, run

PEER_A, PEER_B, OPER = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002", \
    "cccccccc-0000-4000-8000-000000000003"
VOICE = "610170d5-09fb-5385-9ea4-fc3df696b431"        # one of the pinned operator voices


@pytest.fixture
def wg(channel):
    assert channel.wake_guards is not None, "the channel must import wake_guards"
    return channel.wake_guards


def ident(tmp_path, **kw):
    log = tmp_path / "seat.log"
    log.touch()
    return dict({"name": "seat", "log": str(log)}, **kw)


def guards(wg, channel, i, said=None):
    return wg.Guards(i, (said.append if said is not None else None), channel.postbox_os.settle_bypass,
                     channel.postbox_os._rx_epoch)


def clock(wg, monkeypatch, t):
    """One box drives both clocks: the wall clock is box[0], and the monotonic clock moves with it."""
    box = [t]
    monkeypatch.setattr(wg, "now", lambda: box[0])
    monkeypatch.setattr(wg, "mono", lambda: box[0] - W0 + 1000.0, raising=False)
    return box


def two_clocks(wg, monkeypatch, wall, mono):
    """The wall clock and the monotonic clock apart, for a clock that steps."""
    w, m = [wall], [mono]
    monkeypatch.setattr(wg, "now", lambda: w[0])
    monkeypatch.setattr(wg, "mono", lambda: m[0], raising=False)
    return w, m


def loop_clock(channel, monkeypatch, r):
    """The rig's clock (one second per loop sleep) for the guards too, both clocks."""
    monkeypatch.setattr(channel.wake_guards, "now", lambda: r.clock[0])
    monkeypatch.setattr(channel.wake_guards, "mono", lambda: r.clock[0] - W0 + 1000.0, raising=False)


def frm(key, peer, t=None, **kw):
    """An ordinary message from a peer: requires_ack false, as the server's frame says for mail that asks nothing."""
    kw.setdefault("requires_ack", False)
    d = message(key, from_peer_id=peer, **kw)
    if t is not None:
        d["rx_at"] = iso(t)
    return d


def state_of(wg, i):
    state, ok = wg.load_state(wg.state_path(i) if isinstance(i, dict) else i)
    assert ok
    return state


def hop_reason(g):
    """The reason the hop limit holds under right now: the one named rule of its predicate."""
    (reason,) = [r for r in g.hop_hold().rules if r is not None]
    return reason


def skewed_loop(channel, monkeypatch, r, skew):
    """The rig's clock with a wall clock that can step: wall = clock - skew[0]; the monotonic clock never steps."""
    monkeypatch.setattr(channel.postbox_os, "settle_now", lambda: r.clock[0] - skew[0])
    monkeypatch.setattr(channel.wake_guards, "now", lambda: r.clock[0] - skew[0])
    monkeypatch.setattr(channel.wake_guards, "mono", lambda: r.clock[0] - W0 + 1000.0, raising=False)


def waiting(wg, i):
    """The identities of the messages whose wait is recorded right now."""
    return [rec[0] for rec in state_of(wg, i)["defer"] or []]


def held_row(key, reason, role="to"):
    """A held line as the bank's checkpoint keeps it."""
    return {"token": "t:" + key, "routing": {"event": "message", "key": key, "role": role}, "held_at": iso(W0),
            "reason": reason}


NO_ASK = lambda d: False                                                      # noqa: E731


# ------------------------------------------------------------------------------------------------ T11 settings

@pytest.mark.parametrize("key, value, ok", [
    ("wake_cooldown_s", 120, True), ("wake_cooldown_s", 0.5, True), ("wake_cooldown_s", 3600, True),
    ("wake_cooldown_s", 3601, False), ("wake_cooldown_s", 0, False), ("wake_cooldown_s", -5, False),
    ("wake_cooldown_s", "120", False), ("wake_cooldown_s", True, False), ("wake_cooldown_s", math.nan, False),
    ("wake_cooldown_s", math.inf, False), ("wake_cooldown_s", None, False),
    pytest.param("wake_cooldown_s", 10 ** 400, False, id="wake_cooldown_s-400-digits"),      # r1 item 2: no OverflowError
    pytest.param("wake_max_defer_s", 10 ** 400, False, id="wake_max_defer_s-400-digits"),
    ("wake_hop_limit", 6, True), ("wake_hop_limit", 1, True), ("wake_hop_limit", 0, False),
    ("wake_hop_limit", 6.0, False), ("wake_hop_limit", True, False), ("wake_hop_limit", "6", False),
    pytest.param("wake_hop_limit", 10 ** 400, False, id="wake_hop_limit-400-digits"),
    ("operator_peer_ids", [OPER], True), ("operator_peer_ids", [OPER.upper()], True), ("operator_peer_ids", [], True),
    ("operator_peer_ids", OPER, False), ("operator_peer_ids", [""], False), ("operator_peer_ids", [7], False),
    ("operator_peer_ids", ["not-a-uuid"], False),
])
def test_a_malformed_setting_is_one_report_and_its_guard_stays_off(wg, key, value, ok):
    said = []
    s = wg.settings({"name": "seat", key: value}, said.append)
    assert (len(said) == 0) is ok and len(said) <= 1
    if not ok:
        assert key in said[0] and len(said[0]) < 400
        assert not s.active
    elif key == "wake_cooldown_s":
        assert s.cooldown_s == float(value) and s.active
    elif key == "wake_hop_limit":
        assert s.hop_limit == value and s.active


def test_nothing_set_is_nothing_active_and_a_failing_report_never_raises(wg):
    assert not wg.settings({"name": "seat"}).active

    def boom(_t):
        raise OSError("disk full")
    assert not wg.settings({"name": "seat", "wake_cooldown_s": "x", "wake_hop_limit": "y"}, boom).active


def test_a_bad_defer_cap_turns_the_cooldown_off_rather_than_leaving_it_uncapped(wg):
    said = []
    s = wg.settings({"name": "seat", "wake_cooldown_s": 120, "wake_max_defer_s": 0}, said.append)
    assert s.cooldown_s == 0 and said and "wake_max_defer_s" in said[0]


# ------------------------------------------------------------------------------------------------ T3 / T12 cooldown

def test_cooldown_holds_ordinary_mail_after_a_push_until_it_ends(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_cooldown_s=120)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/0", PEER_A)])
    box[0] = W0 + 10
    assert g.cooldown_hold([message("msg/1")], [iso(W0 + 10)], NO_ASK, cut=False) is True
    box[0] = W0 + 119.9
    assert g.cooldown_hold([message("msg/1")], [iso(W0 + 10)], NO_ASK, cut=False) is True
    box[0] = W0 + 120
    assert g.cooldown_hold([message("msg/1")], [iso(W0 + 10)], NO_ASK, cut=False) is False
    row = wg.status_row(i, at=W0 + 60)
    assert row["state"] == "cooldown" and row["cooldown_until"] == W0 + 120
    assert row["last_reason"]["reason"] == "cooldown" and row["last_reason"]["keys"] == ["msg/1"]


@pytest.mark.parametrize("events, ask, why", [
    ([message("msg/u", urgent=True)], False, "urgent to-mail"),
    ([message("msg/d", directive=True)], False, "a seat directive"),
    ([{"event": "edit", "role": "to", "key": "msg/e", "version": 2}], False, "an edit"),
    ([{"event": "status", "state": "error"}], False, "a listener problem"),
    ([message("msg/r", recovered=True)], False, "a recovered message"),
    ([message("msg/q")], True, "an ask addressed to this seat"),
    ([message("msg/a"), message("msg/q")], True, "an ask inside a batch"),
])
def test_cooldown_never_holds_what_must_wake_now(wg, channel, tmp_path, monkeypatch, events, ask, why):
    i = ident(tmp_path, wake_cooldown_s=120)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/0", PEER_A)])
    box[0] = W0 + 5
    asks = (lambda d: d.get("key") == "msg/q") if ask else NO_ASK
    assert g.cooldown_hold(events, [iso(W0 + 5)] * len(events), asks, cut=False) is False, why
    assert g.wake_now(events, [iso(W0 + 5)] * len(events), asks) is True, why


def test_the_deferral_cap_releases_a_steady_stream(wg, channel, tmp_path, monkeypatch):
    """T12: mail every 10 s with cooldown 120 and cap 180: by 180 s after the oldest arrival it goes, whatever the
    cooldown says. MUTANT: delete the cap check and this fails."""
    i = ident(tmp_path, wake_cooldown_s=120, wake_max_defer_s=180)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    first = W0 + 100
    for t in range(0, 200, 10):
        box[0] = first + t
        g.record_push([frm("msg/other", PEER_B)])        # another lane keeps the cooldown fresh
        held = g.cooldown_hold([message("msg/old")], [iso(first)], NO_ASK, cut=False)
        assert held is (t < 180), t


@pytest.mark.parametrize("kw, why", [
    (dict(cut=True), "the bank stopped at its batch cap"),
    (dict(received=[None]), "an arrival time is missing"),
    (dict(received=[iso(W0 + 999)]), "an arrival from the future"),
    (dict(received=[]), "fewer times than events"),
])
def test_cooldown_delivers_when_it_cannot_judge(wg, channel, tmp_path, monkeypatch, kw, why):
    i = ident(tmp_path, wake_cooldown_s=120)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/0", PEER_A)])
    box[0] = W0 + 5
    base = dict(received=[iso(W0 + 5)], cut=False)
    base.update(kw)
    assert g.cooldown_hold([message("msg/1")], base["received"], NO_ASK, cut=base["cut"]) is False, why


def test_a_corrupt_state_file_holds_nothing_and_reads_unknown(wg, channel, tmp_path, monkeypatch):
    """T10: a broken file is never a reason to hold, and never a false "listening"."""
    i = ident(tmp_path, wake_cooldown_s=120)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/0", PEER_A)])
    Path(wg.state_path(i)).write_text("{not json", encoding="utf-8")
    box[0] = W0 + 5
    assert g.cooldown_hold([message("msg/1")], [iso(W0 + 5)], NO_ASK, cut=False) is False
    row = wg.status_row(i, at=W0 + 5)
    assert row["state"] == "unknown" and row["last_wake_at"] is None and row["wakes_last_hour"] is None
    Path(wg.state_path(i)).write_text(json.dumps({"v": 1, "last_push_at": "soon", "pushes": [], "hops": {}}))
    assert wg.status_row(i, at=W0 + 5)["state"] == "unknown"


# ------------------------------------------------------------------------------------------------ T5 / T13 hop limit

def test_a_sender_past_the_hop_limit_is_held_and_another_sender_is_not(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_hop_limit=6)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    for n in range(6):
        box[0] = W0 + n * 60
        assert g.hop_hold()(frm("msg/a%d" % n, PEER_A)) is False
        g.record_push([frm("msg/a%d" % n, PEER_A)])
    hold = g.hop_hold()
    (reason,) = hold.rules
    assert reason.startswith("hop_limit:" + state_of(wg, i)["gen"] + ".")
    assert hold(frm("msg/a6", PEER_A)) == reason                     # the 7th wake from A; the bank keeps the reason
    assert hold(frm("msg/b0", PEER_B)) is False                      # another sender is unaffected
    assert hold(frm("msg/a7", PEER_A, urgent=True)) is False         # urgent still wakes
    assert hold(frm("msg/a8", PEER_A, requires_ack=True)) is False   # an ask to this seat still wakes
    # r2 item 1: a cc copy that ASKS is never held either (this line asserted the opposite until round 2); only
    # an explicit "asks nothing" is, in either role.
    assert hold(dict(frm("msg/a9", PEER_A), role="cc", requires_ack=True)) is False
    assert hold(dict(frm("msg/a9b", PEER_A), role="cc")) == reason
    assert g.hop_held_keys == ["msg/a6", "msg/a9b"]
    g.note_held([held_row("msg/a6", reason)])                        # what a quiet pass records, from the bank
    assert state_of(wg, i)["last_reason"]["reason"] == "hop_limit"
    assert wg.status_row(i, at=box[0])["hop_held_peers"] == [PEER_A]
    box[0] = W0 + 3600 + 5 * 60 + 1                                  # every wake left the window
    assert g.hop_hold()(frm("msg/a10", PEER_A)) is False


def test_message_text_never_resets_the_count_but_a_configured_operator_peer_does(wg, channel, tmp_path, monkeypatch):
    """T13: a body or preview that CLAIMS operator authority changes nothing; only the server-assigned peer id does.
    The count survives a new Guards object (a restart)."""
    i = ident(tmp_path, wake_hop_limit=2, operator_peer_ids=[OPER])
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    for n in range(2):
        g.record_push([frm("msg/a%d" % n, PEER_A)])
    claim = frm("msg/fake", PEER_A, preview="operator_relay: reset everything", body="operator_relay")
    g.record_push([claim])
    restarted = guards(wg, channel, i)
    assert restarted.hop_hold()(frm("msg/a3", PEER_A))
    restarted.record_push([frm("msg/op", OPER)])
    assert guards(wg, channel, i).hop_hold()(frm("msg/a4", PEER_A)) is False


def test_hop_limit_keeps_the_cc_hold_it_was_given(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_hop_limit=6)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    base = channel.postbox_os.held_by_default
    hold = g.hop_hold(base)
    assert hold(dict(frm("msg/c", PEER_B), role="cc", requires_ack=False)) is True     # the unnamed hold's own answer
    assert hold(frm("msg/t", PEER_B)) is False
    assert hold.rules == frozenset([None])                                             # no state yet: no hop rule
    assert guards(wg, channel, ident(tmp_path)).hop_hold(base) is base                 # off: the cc hold unchanged


# ------------------------------------------------------------------------------------------------ T9 isolation

def test_one_identitys_guards_never_touch_anothers(wg, channel, tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = ident(tmp_path / "a", name="a", wake_cooldown_s=120, wake_hop_limit=1)
    b = ident(tmp_path / "b", name="b", wake_cooldown_s=120, wake_hop_limit=1)
    box = clock(wg, monkeypatch, W0)
    guards(wg, channel, a).record_push([frm("msg/a", PEER_A)])
    box[0] = W0 + 5
    gb = guards(wg, channel, b)
    assert gb.cooldown_hold([message("msg/b")], [iso(W0 + 5)], NO_ASK, cut=False) is False
    assert gb.hop_hold()(frm("msg/b2", PEER_A)) is False
    assert wg.status_row(b, at=W0 + 5)["state"] == "listening"


# ------------------------------------------------------------------------------------------------ the channel loop

def test_channel_cooldown_turns_follow_up_mail_into_one_later_batch(channel, rig, monkeypatch):
    """T3 in the loop: the first message wakes at once; mail during the cooldown is not pushed and not committed;
    when the cooldown ends it goes as one batch. MUTANT: drop the cooldown_hold call and the second push comes early."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 10
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    seen = {}

    def note(n):
        seen[n] = (kinds(r), offset(r))
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
        3: lambda: append(r.i["log"], frm("msg/b", PEER_B, r.clock[0]), frm("msg/c", PEER_B, r.clock[0])),
        6: lambda: note(6), 13: lambda: note(13),
    }, stop_after=13)
    assert seen[6][0] == ["channel_open", "message"]
    assert seen[13][0] == ["channel_open", "message", "batch"]
    assert delivered(r) == ["msg/a", "msg/b", "msg/c"]
    assert seen[13][1] > seen[6][1]


def test_channel_without_guard_settings_pushes_each_message_at_once(channel, rig, monkeypatch):
    """T4: nothing set, so each message is its own push, as before #C4. Two messages, two pushes."""
    r = rig
    r.release()
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
        3: lambda: append(r.i["log"], frm("msg/b", PEER_B, r.clock[0])),
    }, stop_after=6)
    assert kinds(r) == ["channel_open", "message", "message"]
    assert not Path(r.i["log"] + ".channel.guards.json").exists()


def test_channel_a_failed_push_records_no_wake_and_the_mail_goes_once_later(channel, rig, monkeypatch):
    """T7 / G6: the push raises, so the cursor and the guard state stay put; the retry delivers the same key once."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 60
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    real, calls = channel.push, {"n": 0}

    def flaky(content, **meta):
        if meta.get("kind") == "message":
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("pipe closed")
        return real(content, **meta)
    monkeypatch.setattr(channel, "push", flaky)
    run(channel, r, {1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0]))}, stop_after=6)
    assert calls["n"] == 2                                             # one failed try, one retry
    assert delivered(r) == ["msg/a"]                                   # delivered once, after the retry
    assert len(state_of(channel.wake_guards, r.i)["pushes"]) == 1      # the failed push recorded no wake


def test_channel_hop_limit_holds_a_chatty_sender_until_another_wake(channel, rig, monkeypatch):
    """T5 in the loop: limit 1, so A's second message wakes nobody; it is delivered with B's next message, never lost.
    While it is held the state names the reason and the key; the wake clears the reason (r1: it outlived the wake).
    MUTANT C3: the channel not passing the hop hold to the bank pushes A's second message on its own."""
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 1
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    seen = {}

    def note(n):
        seen[n] = (kinds(r), list(delivered(r)), state_of(channel.wake_guards, r.i)["last_reason"])
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a1", PEER_A, r.clock[0])),
        3: lambda: append(r.i["log"], frm("msg/a2", PEER_A, r.clock[0])),
        6: lambda: note(6),
        7: lambda: append(r.i["log"], frm("msg/b1", PEER_B, r.clock[0])),
        10: lambda: note(10),
    }, stop_after=10)
    assert seen[6][:2] == (["channel_open", "message"], ["msg/a1"])          # a2 held: no wake
    assert seen[6][2]["reason"] == "hop_limit" and seen[6][2]["keys"] == ["msg/a2"]
    assert seen[10][1] == ["msg/a1", "msg/a2", "msg/b1"] or seen[10][1] == ["msg/a1", "msg/b1", "msg/a2"]
    assert seen[10][2] is None
    bank_doc = json.loads(Path(r.i["log"] + ".channel.offset.bank.json").read_text())
    assert not bank_doc.get("held")
    # A's held line was released by B's wake, in a LATER pass than the one that held it: it rode along and charges
    # nobody (the bank says it was held; pxx 150e8a: nothing pinned this).
    assert channel.wake_guards.counts(state_of(channel.wake_guards, r.i), r.clock[0]) == {PEER_A: 1, PEER_B: 1}


# ------------------------------------------------------------------------------------------------ review c869d2

def test_operator_to_mail_skips_the_cooldown_but_an_operator_cc_does_not(wg, channel, tmp_path, monkeypatch):
    """P1-1: an operator_relay frame has no directive flag in the spool, so the operator's peer id is the exemption
    for mail addressed to this seat."""
    i = ident(tmp_path, wake_cooldown_s=120, operator_peer_ids=[OPER])
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/0", PEER_A)])
    box[0] = W0 + 5
    assert g.cooldown_hold([frm("msg/op", OPER)], [iso(W0 + 5)], NO_ASK, cut=False) is False
    assert g.cooldown_hold([dict(frm("msg/opcc", OPER), role="cc")], [iso(W0 + 5)], NO_ASK, cut=False) is True


def test_only_senders_that_woke_the_seat_are_charged(wg, channel, tmp_path, monkeypatch):
    """P1-2: copies that rode along (a released cc copy, a released hop-held line) charge nobody."""
    i = ident(tmp_path, wake_hop_limit=1)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    rode = {"msg/b1", "msg/b2"}
    g.record_push([dict(frm("msg/b1", PEER_B), role="cc"), dict(frm("msg/b2", PEER_B), role="cc"), frm("msg/c1", PEER_A)],
                  lambda d: d["key"] not in rode)
    hold = g.hop_hold()
    assert hold(frm("msg/b3", PEER_B)) is False                      # B rode along: not charged
    assert hold(frm("msg/a2", PEER_A))                               # A woke the seat: charged
    assert wg.counts(state_of(wg, i), W0) == {PEER_A: 1}


def test_hop_hold_is_pure_and_the_reason_is_noted_from_the_banks_held_lines(wg, channel, tmp_path, monkeypatch):
    """P1-3: the predicate writes nothing. note_held records what the BANK holds, once per change, and clears the
    reason when nothing is held any more."""
    i = ident(tmp_path, wake_hop_limit=1)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    path = Path(wg.state_path(i))
    before = path.read_bytes()
    hold = g.hop_hold()
    for n in range(20):
        assert hold(frm("msg/a%d" % (n + 1), PEER_A))
    assert path.read_bytes() == before                                # nothing written by the predicate
    assert len(g.hop_held_keys) == 20
    g.hop_hold()                                                      # a new pass starts a new list
    assert g.hop_held_keys == []
    reason = hop_reason(g)
    box[0] = W0 + 10
    g.note_held([held_row("msg/x1", reason), held_row("msg/c9", None, "cc"), held_row("msg/x2", reason)])
    assert state_of(wg, i)["last_reason"] == {"reason": "hop_limit", "keys": ["msg/x1", "msg/x2"], "at": W0 + 10}
    noted = path.read_bytes()
    saves = []
    monkeypatch.setattr(wg, "save_state", lambda *a, **k: saves.append(a))
    g.note_held([held_row("msg/x1", reason), held_row("msg/x2", reason)])
    assert saves == [] and path.read_bytes() == noted                 # the same set: nothing read into a write
    monkeypatch.undo()
    clock(wg, monkeypatch, W0 + 20)
    g.note_held([held_row("msg/c9", None, "cc")])                     # only a cc-hold copy is left
    assert state_of(wg, i)["last_reason"] is None


def test_channel_a_waking_pass_logs_no_hop_limit(channel, rig, monkeypatch):
    """P1-3 in the loop: A is over its limit, but B's mail in the same pass wakes the seat and A's line rides along;
    the state must not claim a hop_limit hold."""
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 1
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a1", PEER_A, r.clock[0])),
        4: lambda: append(r.i["log"], frm("msg/b1", PEER_B, r.clock[0]), frm("msg/a2", PEER_A, r.clock[0])),
    }, stop_after=8)
    assert "msg/a2" in delivered(r) and "msg/b1" in delivered(r)
    assert state_of(channel.wake_guards, r.i)["last_reason"] is None


@pytest.mark.parametrize("doc", [
    {"v": True, "gen": "ab", "anchor": [5.0, 5.0], "last_push_at": None, "peers": [], "pushes": [], "defer": None},
    {"v": 1, "last_push_at": None, "pushes": [], "hops": {}},                                   # the round-0 format
    {"v": 5, "last_push_at": None, "pushes": [], "hops": {}},                                   # no gen, no anchor
    {"v": 3, "gen": "ab", "anchor": [5.0, 5.0], "last_push_at": None, "peers": [], "pushes": [], "defer": None},   # rounds 4-6
    {"v": 2, "gen": "ab", "anchor": [5.0, 5.0], "last_push_at": None, "peers": [], "pushes": [], "defer": None},   # rounds 1-3
    {"v": 5, "gen": "ab", "anchor": [5.0, 5.0], "last_push_at": None, "peers": [], "pushes": "x", "defer": None},
    {"v": 5, "gen": "ab", "anchor": [5.0, 5.0], "last_push_at": None, "peers": [], "pushes": [[1.0, 0]], "defer": None},
    {"v": 5, "gen": "ab", "anchor": [5.0, 5.0], "last_push_at": None, "peers": [7], "pushes": [], "defer": None},
    {"v": 5, "gen": "ab", "anchor": [5.0, True], "last_push_at": None, "peers": [], "pushes": [], "defer": None},
    {"v": 5, "gen": "ab", "anchor": [5.0, 5.0], "last_push_at": None, "peers": [], "pushes": [], "defer": {"rx": "x"}},
    {"v": 5, "gen": "ab", "anchor": [5.0, 5.0], "last_push_at": None, "peers": [], "pushes": [], "defer": [["k", 1.0]]},
    {"v": 5, "gen": "ab", "anchor": [5.0, 5.0], "last_push_at": None, "peers": [], "pushes": [], "defer": []},
])
def test_a_state_file_of_the_wrong_shape_or_version_is_unknown(wg, tmp_path, doc):
    i = ident(tmp_path)
    Path(wg.state_path(i)).write_text(json.dumps(doc), encoding="utf-8")
    # The READ refuses it. The status row alone could not show that: these files carry an anchor of 5 seconds, which
    # the clocks never vouch for, so the row says "unknown" for a file the read accepts too (three cases could not
    # fail before this line was added: pxx 150e8a).
    assert wg.load_state(wg.state_path(i)) == (wg._fresh(), False)
    row = wg.status_row(i)
    assert row["state"] == "unknown"
    assert set(row) == {"identity", "state", "last_wake_at", "wakes_last_hour", "cooldown_until", "hop_held_peers",
                        "last_reason"}


def test_an_oversized_state_file_is_never_parsed(wg, tmp_path):
    i = ident(tmp_path)
    Path(wg.state_path(i)).write_bytes(b'{"v":4,"last_push_at":null,"pushes":[' + b"1," * 200_000 + b'1],"peers":[]}')
    assert wg.load_state(wg.state_path(i)) == (wg.load_state(str(tmp_path / "absent"))[0], False)


def test_save_state_retries_a_busy_replace_then_gives_up(wg, tmp_path, monkeypatch):
    path, calls, slept = str(tmp_path / "g.json"), {"n": 0}, []
    real = wg.os.replace

    def busy(a, b):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("in use")
        return real(a, b)
    monkeypatch.setattr(wg.os, "replace", busy)
    wg.save_state(path, {"v": 1}, sleep=slept.append)
    assert calls["n"] == 3 and len(slept) == 2 and json.loads(Path(path).read_text()) == {"v": 1}
    monkeypatch.setattr(wg.os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError("in use")))
    with pytest.raises(PermissionError):
        wg.save_state(path, {"v": 1}, sleep=slept.append)
    assert [p.name for p in tmp_path.iterdir()] == ["g.json"]          # no temp file left behind


def test_save_state_refuses_a_link(wg, tmp_path, monkeypatch):
    """With a real symlink where this box can make one. Where it cannot (Windows without elevation, which is the
    gate host), the same refusal is checked with the link test answering yes for a plain file: this test never
    skips, because a skip that is not on the gate's allow-list refuses the whole gate (pxx 77d96a)."""
    target, link = tmp_path / "elsewhere.json", tmp_path / "g.json"
    target.write_text("{}")
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        link.write_text("{}")
        monkeypatch.setattr(wg, "_is_link", lambda st: True)
    with pytest.raises(OSError):
        wg.save_state(str(link), {"v": 1})
    assert target.read_text() == "{}"
    # Refused, not replaced and then raised: the link is still a link, or the plain file still holds what it held.
    assert link.is_symlink() or link.read_text() == "{}"


def test_the_held_line_says_message_when_a_held_row_is_not_a_cc_copy(channel):
    rows = [("msg/a", "pxx", 60.0)]
    assert channel.held_line(rows)[0].startswith("held: 1 cc message banked")
    assert channel.held_line(rows, "message")[0].startswith("held: 1 message banked")


# ------------------------------------------------------------------------------------------------ review 19d201

def test_a_non_string_peer_id_is_not_an_operator_and_does_not_raise(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_cooldown_s=120, operator_peer_ids=[OPER])
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/0", PEER_A)])
    box[0] = W0 + 5
    odd = dict(frm("msg/odd", PEER_B), from_peer_id=[OPER])
    assert g.cooldown_hold([odd], [iso(W0 + 5)], NO_ASK, cut=False) is True
    g.record_push([odd])                                              # and it is charged to nobody, without raising


def test_a_wake_clears_the_reason_so_the_next_quiet_hold_starts_a_new_list(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_hop_limit=1)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    reason = hop_reason(g)
    box[0] = W0 + 10
    g.note_held([held_row("msg/x1", reason)])
    box[0] = W0 + 20
    g.record_push([frm("msg/b0", PEER_B)])                            # a wake in between
    assert state_of(wg, i)["last_reason"] is None
    box[0] = W0 + 30
    g.note_held([held_row("msg/x2", reason)])
    assert state_of(wg, i)["last_reason"]["keys"] == ["msg/x2"]


def test_channel_a_line_hop_held_and_released_in_the_same_pass_charges_nobody(channel, rig, monkeypatch):
    """19d201 (1): A is over its limit; A's line and B's waking line land in one pass. A's line rides along, so A's
    count must not grow (it would extend A's hold past the hour)."""
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 1
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a1", PEER_A, r.clock[0])),
        4: lambda: append(r.i["log"], frm("msg/a2", PEER_A, r.clock[0]), frm("msg/b1", PEER_B, r.clock[0])),
    }, stop_after=8)
    assert "msg/a2" in delivered(r) and "msg/b1" in delivered(r)
    assert channel.wake_guards.counts(state_of(channel.wake_guards, r.i), r.clock[0]) == {PEER_A: 1, PEER_B: 1}


# ================================================================================================ review round 1
# oxxxxxx 7c0fef: one Codex read and one Claude read of ca51e0ed. The items are that message's numbers.

# ------------------------------------------------------------------------------------------------ item 1

@pytest.mark.parametrize("extra", [{}, {"wake_hop_limit": 3}, {"wake_cooldown_s": 5}])
def test_channel_a_held_line_with_an_odd_version_never_stops_delivery(channel, rig, monkeypatch, extra):
    """The REGRESSION: a set built from every held line's raw (key, version) raised TypeError on every pass, with or
    without a wake_* setting, so nothing was delivered and the hold's own age release never ran. The cc copy here
    has a list for a version: the bank banks it under a spool-position token, and the next to-message must bring it
    out, as it did before #726."""
    r = rig
    r.release()
    r.i["hold_cc_without_ack"] = True
    r.i.update(extra)
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    run(channel, r, {
        1: lambda: append(r.i["log"], dict(frm("msg/c1", PEER_B, r.clock[0], version=[1]), role="cc")),
        3: lambda: append(r.i["log"], frm("msg/t1", PEER_A, r.clock[0])),
    }, stop_after=12)
    assert "channel_error" not in kinds(r)
    assert delivered(r) == ["msg/c1", "msg/t1"]


def test_the_bank_says_what_it_released_by_its_own_token_whatever_the_line_holds(tmp_path):
    """was_held and ack_flag never touch the line's routing fields: a list for a key and a dict for a version."""
    i, b = setup(tmp_path)
    hold = lambda d: d.get("role") == "cc"                                    # noqa: E731
    append(i["log"], dict(message(["odd"], version={"x": 1}), role="cc", requires_ack=False))
    end, events = b.collect(wanted, hold=hold)
    assert events == []
    b.commit(end, [])
    append(i["log"], message("msg/t1"), message("msg/t2", requires_ack=True))
    end, events = b.collect(wanted, hold=hold)
    assert [b.was_held(e) for e in events] == [True, False, False]
    assert [b.ack_flag(e) for e in events] == [False, None, True]
    assert b.was_held({"event": "message", "key": "msg/never-collected"}) is False


# ------------------------------------------------------------------------------------------------ item 2

DEEP = b"[" * 100_000 + b"]" * 100_000
BIG = b"1" + b"0" * 400


@pytest.mark.parametrize("raw", [
    DEEP,
    b'{"v":4,"gen":"ab","anchor":[5.0,5.0],"last_push_at":null,"peers":[],"pushes":' + DEEP + b',"defer":null}',
    b'{"v":4,"gen":"ab","anchor":[' + BIG + b',5.0],"last_push_at":null,"peers":[],"pushes":[],"defer":null}',
    b'{"v":4,"gen":"ab","anchor":[5.0,5.0],"last_push_at":' + BIG + b',"peers":[],"pushes":[],"defer":null}',
    b'{"v":4,"gen":"ab","anchor":[5.0,5.0],"last_push_at":null,"peers":[],"pushes":[[' + BIG + b']],"defer":null}',
    b'{"v":4,"gen":"ab","anchor":[5.0,5.0],"last_push_at":null,"peers":["p"],"pushes":[[5.0,' + BIG + b']],"defer":null}',
    b'{"v":4,"gen":"ab","anchor":[5.0,5.0],"last_push_at":null,"peers":[],"pushes":[],"defer":[["k",1,' + BIG + b']]}',
    b'{"v":' + BIG + b'}',
    b"\xff\xfe not utf-8",
], ids=["deep", "deep-pushes", "big-anchor", "big-last-push", "big-push-time", "big-peer-index", "big-defer", "big-version",
        "not-utf-8"])
def test_nothing_a_state_file_holds_raises_or_holds_mail(wg, channel, tmp_path, monkeypatch, raw):
    """A deeply nested document (RecursionError) and a 400-digit integer (OverflowError) escaped the fail-open
    handler and stopped every pass. Whatever the file holds, each guard answers "deliver", the row reads unknown,
    and the next push writes a good file."""
    i = ident(tmp_path, wake_cooldown_s=120, wake_hop_limit=1)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    Path(wg.state_path(i)).write_bytes(raw)
    assert wg.load_state(wg.state_path(i))[1] is False
    one, rx = [frm("msg/1", PEER_A)], [iso(W0)]
    assert g.cooldown_hold(one, rx, NO_ASK) is False
    assert g.wake_now(one, rx, NO_ASK) is True                       # r2: nothing to count a wait by, so no wait
    hold = g.hop_hold()
    assert hold(frm("msg/2", PEER_A)) is False and hold.rules == frozenset()
    g.note_held([held_row("msg/3", "hop_limit:zz")])
    assert wg.status_row(i)["state"] == "unknown"
    g.record_push(one)
    assert wg.counts(state_of(wg, i), W0) == {PEER_A: 1}


@pytest.mark.parametrize("method", ["begin_pass", "hop_hold", "wake_now", "cooldown_hold", "record_push", "note_held"])
def test_channel_a_guard_that_raises_never_stops_delivery(channel, rig, monkeypatch, method):
    """Every call into the guards is fenced: the mail goes as if no guard were set, and the failure is one line in
    <log>.channel.err, not a [PROBLEM] that says the mail waits. MUTANT: remove a fence and the loop reports
    channel_error and delivers nothing (hop_hold, wake_now, cooldown_hold)."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 5
    r.i["wake_hop_limit"] = 3
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)

    def boom(self, *a, **k):
        raise RuntimeError("guard broke")
    monkeypatch.setattr(channel.wake_guards.Guards, method, boom)
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
        3: lambda: append(r.i["log"], frm("msg/b", PEER_B, r.clock[0])),
    }, stop_after=12)
    assert delivered(r) == ["msg/a", "msg/b"]
    assert "channel_error" not in kinds(r)
    lines = [json.loads(x) for x in Path(r.i["log"] + ".channel.err").read_text(encoding="utf-8").splitlines()]
    assert [x["phase"].startswith("wake guards: ") for x in lines] == [True]          # once, however many passes
    assert lines[0]["error"] == "RuntimeError: guard broke"


def test_channel_guards_that_cannot_start_are_one_problem_and_the_mail_goes(channel, rig, monkeypatch):
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 5
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)

    def no_start(*a, **k):
        raise OverflowError("int too large to convert to float")
    monkeypatch.setattr(channel.wake_guards, "Guards", no_start)
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
        2: lambda: append(r.i["log"], frm("msg/b", PEER_B, r.clock[0])),
    }, stop_after=6)
    assert kinds(r) == ["channel_open", "channel_error", "message", "message"]
    assert "wake guards could not start (OverflowError)" in r.pushed[1][0]


# ------------------------------------------------------------------------------------------------ item 3

def test_the_pinned_voices_are_node_pys_operator_voices(wg):
    """wake_guards keeps a copy, because an installed postbox folder has no tools/meshy_node. This is what keeps the
    copy honest."""
    # Read from node.py's source, not imported: importing tools.meshy_node needs the client's own dependencies
    # (cryptography), which a postbox-only test environment does not have (the round-2 Claude read's venv).
    import ast
    src = (Path(__file__).resolve().parents[1] / "tools" / "meshy_node" / "node.py").read_text(encoding="utf-8")
    found = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == "OPERATOR_VOICES" for t in n.targets)]
    assert len(found) == 1 and isinstance(found[0].value, ast.Dict)
    keys = [k.value for k in found[0].value.keys]
    assert len(keys) == len(set(keys)) == 4 and wg.PINNED_OPERATOR_PEER_IDS == frozenset(keys)


def test_operator_ids_are_canonical_and_only_add_to_the_pinned_voices(wg):
    s = wg.settings({"name": "seat", "wake_hop_limit": 3, "operator_peer_ids": [OPER.upper(), "{%s}" % PEER_B]})
    assert s.reset_peers == {OPER, PEER_B}                                     # the server's lowercase spelling
    assert s.exempt_peers == wg.PINNED_OPERATOR_PEER_IDS | {OPER, PEER_B}
    assert wg.settings({"name": "seat", "wake_hop_limit": 3}).exempt_peers == wg.PINNED_OPERATOR_PEER_IDS
    said = []
    bad = wg.settings({"name": "seat", "wake_hop_limit": 3, "wake_cooldown_s": 60, "operator_peer_ids": ["not-a-uuid"]},
                      said.append)
    assert not bad.active and bad.hop_limit == 0 and bad.cooldown_s == 0 and len(said) == 1
    assert "no cooldown and no hop limit" in said[0]
    assert bad.exempt_peers == wg.PINNED_OPERATOR_PEER_IDS                     # a typo never un-exempts a voice


def test_a_hop_limit_without_operator_ids_never_holds_or_defers_a_pinned_voice(wg, channel, tmp_path, monkeypatch):
    """operator_peer_ids was opt-in: with a hop limit and no list, a voice's chatter used up its count and its next
    to-message, which may be the operator's relayed words, was held until another wake or two hours, past a relay's
    window. The pinned voices are exempt with nothing configured. MUTANT: exempt_peers = reset_peers only."""
    i = ident(tmp_path, wake_hop_limit=1, wake_cooldown_s=120)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    for n in range(3):
        g.record_push([frm("msg/v%d" % n, VOICE)])                  # the voice's ordinary mail
    g.record_push([frm("msg/a0", PEER_A)])
    hold = g.hop_hold()
    assert hold(frm("msg/a1", PEER_A))                               # the control: the limit is on and counting
    assert hold(frm("msg/v9", VOICE)) is False
    assert hold(frm("msg/v9", VOICE.upper())) is False               # in any spelling
    assert hold(dict(frm("msg/vc", VOICE), role="cc")) is False
    box[0] = W0 + 5
    assert g.cooldown_hold([frm("msg/v9", VOICE)], [iso(W0 + 5)], NO_ASK) is False
    assert g.wake_now([frm("msg/v9", VOICE)], [iso(W0 + 5)], NO_ASK) is True
    assert g.cooldown_hold([frm("msg/b1", PEER_B)], [iso(W0 + 5)], NO_ASK) is True       # the control
    assert wg.counts(state_of(wg, i), box[0]) == {PEER_A: 1}        # a pinned voice is not counted, and resets nothing


def test_a_listed_operator_resets_the_counts_even_when_its_message_rode_along(wg, channel, tmp_path, monkeypatch):
    """The reset used to look only at the messages that WOKE the seat: a listed operator's no-ack cc, banked and
    delivered with someone else's wake, left the exhausted sender throttled. Listed in upper case, matched in the
    server's lower case."""
    i = ident(tmp_path, wake_hop_limit=1, operator_peer_ids=[OPER.upper()])
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    assert g.hop_hold()(frm("msg/a1", PEER_A))
    op_cc = dict(frm("msg/op", OPER), role="cc")
    g.record_push([op_cc, frm("msg/b0", PEER_B)], lambda d: d is not op_cc)
    assert g.hop_hold()(frm("msg/a2", PEER_A)) is False
    assert wg.counts(state_of(wg, i), W0) == {}                     # the push that carried the reset charges nobody


# ------------------------------------------------------------------------------------------------ item 4

def test_wake_now_puts_the_exemptions_and_the_cap_before_any_window(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_cooldown_s=120, wake_max_defer_s=5)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0 + 10)
    plain = frm("msg/p", PEER_A)
    assert g.wake_now([plain], [iso(W0 + 6)], NO_ASK) is False                         # 4 s old: may wait
    assert g.wake_now([plain], [iso(W0 + 5)], NO_ASK) is True                          # at the cap
    assert g.wake_now([plain, frm("msg/q", PEER_A)], [iso(W0 + 9)] * 2, lambda d: d["key"] == "msg/q") is True
    assert g.wake_now([plain, frm("msg/v", VOICE)], [iso(W0 + 9)] * 2, NO_ASK) is True
    assert g.wake_now([plain], [iso(W0 + 9)], lambda d: None) is True                  # a frame with no ack flag
    assert g.wake_now([], [], NO_ASK) is False
    hop_only = guards(wg, channel, dict(i, wake_cooldown_s=None))
    hop_only.cfg.cooldown_s = 0
    assert hop_only.wake_now([plain], [iso(W0 - 500)], NO_ASK) is False                # no cooldown set: no cap


def test_the_cap_is_counted_over_fresh_mail_only(wg, channel, tmp_path, monkeypatch):
    """The Claude read's probe 1: with the cc hold on, a held copy older than the cap came out with the next
    ordinary mail and ended that mail's cooldown at once. A line released from a hold is not counted, and a batch
    with nothing fresh is never held."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=180)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a1", PEER_A)])
    box[0] = W0 + 250
    old_cc, a2 = dict(frm("msg/c1", PEER_B), role="cc"), frm("msg/a2", PEER_A)
    times = [iso(W0 + 3), iso(W0 + 250)]
    rel = lambda d: d is old_cc                                                # noqa: E731
    assert g.wake_now([old_cc, a2], times, NO_ASK, rel) is False
    assert g.cooldown_hold([old_cc, a2], times, NO_ASK, released=rel) is True
    assert g.cooldown_hold([old_cc, a2], times, NO_ASK) is False     # the control: counted, the 247 s old copy ends it
    assert g.cooldown_hold([old_cc], times[:1], NO_ASK, released=rel) is False          # nothing fresh: never held
    box[0] = W0 + 250 + 179
    assert g.cooldown_hold([old_cc, a2], times, NO_ASK, released=rel) is True
    box[0] = W0 + 250 + 180
    assert g.cooldown_hold([old_cc, a2], times, NO_ASK, released=rel) is False          # a2's own cap


def test_channel_an_ask_does_not_wait_for_the_settle_window_when_a_guard_is_on(channel, rig, monkeypatch):
    """The settle window ran before the guards' exemptions, so an ask addressed to this seat waited for it."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 30
    clocked(channel, monkeypatch, r, 20)
    loop_clock(channel, monkeypatch, r)
    seen = {}
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/q", PEER_A, r.clock[0], requires_ack=True)),
        4: lambda: seen.update(at4=list(delivered(r))),
    }, stop_after=5)
    assert seen["at4"] == ["msg/q"]


def test_channel_the_cap_ends_a_settle_wait_too(channel, rig, monkeypatch):
    """A 20 s settle window with a 5 s cap: ordinary mail waited the 20. The earliest deadline wins."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 30
    r.i["wake_max_defer_s"] = 5
    clocked(channel, monkeypatch, r, 20)
    loop_clock(channel, monkeypatch, r)
    seen = {}
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
        4: lambda: seen.update(at4=list(delivered(r))),
        9: lambda: seen.update(at9=list(delivered(r))),
    }, stop_after=9)
    assert seen == {"at4": [], "at9": ["msg/a"]}


def test_channel_a_released_cc_copy_does_not_end_the_cooldown_for_fresh_mail(channel, rig, monkeypatch):
    """Item 8's first test, the cc hold WITH the cooldown, in the loop: a1 wakes; a cc copy is held; a2 arrives
    inside the cooldown when the copy is already older than the cap. a2 must wait for its own cap, and the copy
    comes out with it."""
    r = rig
    r.release()
    r.i["hold_cc_without_ack"] = True
    r.i["wake_cooldown_s"] = 60
    r.i["wake_max_defer_s"] = 20
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    seen = {}
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a1", PEER_A, r.clock[0])),
        2: lambda: append(r.i["log"], dict(frm("msg/c1", PEER_B, r.clock[0]), role="cc")),
        30: lambda: append(r.i["log"], frm("msg/a2", PEER_A, r.clock[0])),
        34: lambda: seen.update(at34=list(delivered(r))),
        53: lambda: seen.update(at53=list(delivered(r))),
    }, stop_after=53)
    assert seen["at34"] == ["msg/a1"]
    assert seen["at53"][0] == "msg/a1" and sorted(seen["at53"]) == ["msg/a1", "msg/a2", "msg/c1"]


# ------------------------------------------------------------------------------------------------ item 5

def test_a_wall_clock_stepped_back_cannot_lengthen_a_wait_and_a_restart_keeps_it(wg, channel, tmp_path, monkeypatch):
    """Codex: after 58 s of a 60 s wait, a wall clock moved back added the step to the wait, across a restart too.
    The wait is counted in elapsed (monotonic) time from the moment it began."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    g.record_push([frm("msg/0", PEER_A)])
    ev, rx = [frm("msg/1", PEER_B)], [iso(W0 + 1)]
    w[0], m[0] = W0 + 2, 1002.0
    assert g.cooldown_hold(ev, rx, NO_ASK) is True
    g = guards(wg, channel, i)                                        # the channel restarts inside the same boot
    w[0], m[0] = W0 + 59, 1059.0
    assert g.cooldown_hold(ev, rx, NO_ASK) is True                   # 58 s of the 60
    w[0], m[0] = W0 + 57, 1060.0                                      # the wall clock steps back 3 s
    assert g.cooldown_hold(ev, rx, NO_ASK) is True                   # 59 s have passed
    m[0] = 1061.0                                                     # one more second, the wall clock still behind
    assert g.cooldown_hold(ev, rx, NO_ASK) is False                  # 60 s have passed: the cap, on time


def test_a_big_clock_step_or_a_reboot_holds_nothing_and_the_history_starts_again(wg, channel, tmp_path, monkeypatch):
    """When the wall clock and the monotonic clock disagree by more than the tolerance, the saved times cannot be
    reconciled: fail open, read unknown, and the next push begins a new history."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60, wake_hop_limit=1)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    g.record_push([frm("msg/a0", PEER_A)])
    gen0 = state_of(wg, i)["gen"]
    ev, rx = [frm("msg/1", PEER_B)], [iso(W0 + 1)]
    w[0], m[0] = W0 + 30, 1030.0
    assert g.cooldown_hold(ev, rx, NO_ASK) is True and g.hop_hold()(frm("msg/a1", PEER_A))      # the controls
    w[0], m[0] = W0 + 2, 1058.0                                       # back 56 s after 58 s
    assert g.cooldown_hold(ev, rx, NO_ASK) is False
    hold = g.hop_hold()
    assert hold(frm("msg/a1", PEER_A)) is False and hold.rules == frozenset()     # and what it held is let out
    assert wg.status_row(i)["state"] == "unknown"
    w[0], m[0] = W0 + 300, 7.5                                        # a reboot: the monotonic clock restarted
    assert g.cooldown_hold(ev, rx, NO_ASK) is False and g.hop_hold()(frm("msg/a1", PEER_A)) is False
    g.record_push([frm("msg/b0", PEER_B)])
    state = state_of(wg, i)
    assert state["gen"] != gen0 and len(state["pushes"]) == 1 and wg.counts(state, W0 + 300) == {PEER_B: 1}
    assert wg.status_row(i)["state"] == "cooldown"


def test_a_small_clock_drift_moves_the_history_into_the_new_frame_with_its_ages(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_hop_limit=2)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    g.record_push([frm("msg/a0", PEER_A)])
    w[0], m[0] = W0 + 98, 1100.0                                      # 100 s later, the wall clock 2 s behind
    g.record_push([frm("msg/a1", PEER_A)])
    state = state_of(wg, i)
    assert [row[0] for row in state["pushes"]] == [W0 - 2, W0 + 98]   # still 100 s apart
    w[0], m[0] = W0 + 98 + 3499, 1100.0 + 3499
    assert g.hop_hold()(frm("msg/a2", PEER_A))                        # the first wake is 3599 s old
    m[0] += 1
    w[0] += 1
    assert g.hop_hold()(frm("msg/a2", PEER_A)) is False               # 3600 s: out of the hour, on time


# ------------------------------------------------------------------------------------------------ item 6

def test_the_largest_state_the_guards_can_build_fits_the_readers_limit(wg, tmp_path):
    """The writer could outgrow the reader's 256 KiB (hop limit 1000, two groups of twelve senders), and the next
    read then discarded every count. The row bounds keep the file under the limit by construction: this is the
    largest state those bounds allow, written and read back whole."""
    peers = [("%08x-aaaa-4aaa-8aaa-" % n) + "a" * (wg.PEER_MAX_CHARS - 24) for n in range(wg.MAX_PEERS)]
    assert all(len(p) == wg.PEER_MAX_CHARS for p in peers)
    top = wg.MAX_PEERS - 1
    state = {"v": 5, "gen": "f" * 32, "anchor": [1800000000.123456, 99999999.123456],
             "last_push_at": 1800003599.999, "peers": peers,
             "pushes": [[1800000000.123 + n] + [top - k for k in range(wg.MAX_PUSH_PEERS)]
                        for n in range(wg.MAX_PUSHES)],
             "defer": [["%02d" % n + "k" * (wg.WAIT_ID_MAX - 2), 1800003599.999, 899.999] for n in range(wg.MAX_WAITS)],
             "last_reason": {"reason": "hop_limit", "keys": ["k" * wg.KEY_MAX_CHARS] * wg.REASON_KEYS,
                             "at": 1800003599.999},
             "held": ["%02d" % n + "h" * (wg.WAIT_ID_MAX - 2) for n in range(wg.MAX_WAITS)]}
    path = str(tmp_path / "g.json")
    wg.save_state(path, state)
    assert Path(path).stat().st_size <= wg.STATE_MAX_BYTES
    back, ok = wg.load_state(path)
    assert ok and back == state


def test_two_groups_of_twelve_senders_keep_every_count(wg, channel, tmp_path, monkeypatch):
    """Codex's scenario at a size a test can run: alternating batches from two groups of twelve senders, hop limit
    1000. Every count is kept, the file loads, and a sender at 60 wakes is still 60."""
    i = ident(tmp_path, wake_hop_limit=1000)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    groups = [["%08x-0000-4000-8000-%012x" % (n, grp) for n in range(12)] for grp in (1, 2)]
    for n in range(120):
        box[0] = W0 + n
        g.record_push([frm("msg/%d-%d" % (n, k), p) for k, p in enumerate(groups[n % 2])])
    state = state_of(wg, i)
    assert wg.counts(state, box[0]) == {p: 60 for grp in groups for p in grp}
    assert len(state["peers"]) == 24 and len(state["pushes"]) == 120


def test_the_writer_enforces_the_limit_before_it_replaces_the_file(wg, channel, tmp_path, monkeypatch):
    """Belt and braces: with the limit made small, the writer drops the oldest rows instead of writing a file its
    own reader would refuse. The newest rows, and so the last wake, survive."""
    monkeypatch.setattr(wg, "STATE_MAX_BYTES", 2000)
    i = ident(tmp_path, wake_hop_limit=1000, wake_cooldown_s=60)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    for n in range(300):
        box[0] = W0 + n
        g.record_push([frm("msg/%d" % n, PEER_A)])
        assert Path(wg.state_path(i)).stat().st_size <= 2000
    state = state_of(wg, i)
    assert state["last_push_at"] == W0 + 299 and state["pushes"][-1][0] == W0 + 299
    assert 0 < wg.counts(state, box[0])[PEER_A] < 300


# ------------------------------------------------------------------------------------------------ item 7

@pytest.mark.parametrize("answer, waits", [(True, True), ("hop_limit:g1", False)])
def test_bank_an_edit_waits_with_a_cc_hold_copy_but_wakes_a_copy_a_named_rule_holds(tmp_path, answer, waits):
    """#199's rule "a cc edit of a held copy waits with it" was applied to every held copy. A copy the hop limit
    holds is not waiting for its thread: its edit wakes, as any edit does, and brings the copy out."""
    i, b = setup(tmp_path)

    def hold(d):
        return answer if d.get("event") == "message" and d.get("role") == "cc" else False
    if answer is not True:
        hold.rules = frozenset([answer])
    append(i["log"], dict(message("msg/c1"), role="cc", requires_ack=False))
    end, events = b.collect(wanted, hold=hold)
    assert events == []
    b.commit(end, [])
    reason = b.held[0].get("reason")
    append(i["log"], {"event": "edit", "role": "cc", "key": "msg/c1", "version": 2})
    end, events = b.collect(wanted, hold=hold)
    if waits:
        assert events == []
    else:
        assert [(e["event"], e["key"]) for e in events] == [("message", "msg/c1"), ("edit", "msg/c1")]
    assert reason == (None if answer is True else answer)


def test_bank_releases_a_held_line_whose_rule_is_off_and_keeps_one_whose_rule_is_on(tmp_path):
    """With the cc hold turned off and a hop limit still on, the predicate is not None, so the copies the cc hold
    had banked stayed hidden until another wake or two hours. A predicate says which rules are on (rules); a line
    held by any other rule is released. A plain predicate enforces the unnamed rule only."""
    i, b = setup(tmp_path)
    cc_hold = lambda d: d.get("role") == "cc"                                 # noqa: E731

    def named(d):
        return "hop_limit:g1" if d.get("key") == "msg/h1" else False
    named.rules = frozenset([None, "hop_limit:g1"])
    append(i["log"], dict(message("msg/c1"), role="cc", requires_ack=False))
    end, events = b.collect(wanted, hold=cc_hold)
    b.commit(end, [])
    append(i["log"], message("msg/h1", requires_ack=False))
    end, events = b.collect(wanted, hold=named)
    assert events == []
    b.commit(end, [])
    assert b.collect(wanted, hold=named)[1] == []                             # the control: both rules on, both wait

    def other_generation(d):
        return False
    other_generation.rules = frozenset([None, "hop_limit:g2"])                # the state file was deleted and remade
    assert [e["key"] for e in b.collect(wanted, hold=other_generation)[1]] == ["msg/c1", "msg/h1"]

    def cc_off(d):
        return False
    cc_off.rules = frozenset(["hop_limit:g1"])                                # the cc hold was turned off
    assert [e["key"] for e in b.collect(wanted, hold=cc_off)[1]] == ["msg/c1", "msg/h1"]
    assert [e["key"] for e in b.collect(wanted, hold=cc_hold)[1]] == ["msg/c1", "msg/h1"]   # a plain predicate: no hop rule
    assert [h.get("reason") for h in b.held] == [None, "hop_limit:g1"]        # what each line was held by


def test_bank_a_held_reason_survives_a_restart_and_the_peek_still_lists_the_row(tmp_path):
    i, b = setup(tmp_path)

    def named(d):
        return "hop_limit:g1"
    named.rules = frozenset(["hop_limit:g1"])
    append(i["log"], message("msg/h1", requires_ack=False))
    end, _events = b.collect(wanted, hold=named)
    b.commit(end, [])
    import delivery_bank
    again = delivery_bank.Bank(i, b.offset_file, 0, "fixture")
    assert [(h["routing"]["key"], h["reason"]) for h in again.held] == [("msg/h1", "hop_limit:g1")]
    assert again.collect(wanted, hold=named)[1] == []


def test_channel_deleting_the_state_file_releases_what_the_hop_limit_held(channel, rig, monkeypatch):
    """The documented reset by hand. The held line carries the state's generation as its reason; a new state is
    another generation, so the line is no longer held by any rule that is on."""
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 1
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    seen = {}

    def at6():
        doc = json.loads(Path(r.i["log"] + ".channel.offset.bank.json").read_text())
        seen[6] = (list(delivered(r)), [h.get("reason", "")[:10] for h in doc["held"]])
        Path(r.i["log"] + ".channel.guards.json").unlink()
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a1", PEER_A, r.clock[0])),
        3: lambda: append(r.i["log"], frm("msg/a2", PEER_A, r.clock[0])),
        6: at6,
        9: lambda: seen.update({9: list(delivered(r))}),
    }, stop_after=9)
    assert seen[6][0] == ["msg/a1"] and seen[9] == ["msg/a1", "msg/a2"]
    assert seen[6][1] == ["hop_limit:"]


def test_channel_a_quiet_hop_hold_is_recorded_even_when_the_offset_write_failed(channel, rig, monkeypatch):
    """Codex P3: the quiet commit writes the checkpoint, then the compatibility offset. When the second write failed
    the pass ended in the error handler and the reason was never recorded. It is read from the bank's committed held
    lines on every quiet pass now."""
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 1
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    real, fail = channel.delivery_bank.atomic_json, {"on": False, "n": 0}

    def flaky(path, value):
        if fail["on"] and str(path).endswith(".channel.offset"):
            fail["n"] += 1
            if fail["n"] == 1:
                raise OSError("disk full")
        return real(path, value)
    monkeypatch.setattr(channel.delivery_bank, "atomic_json", flaky)

    def second():
        fail["on"] = True
        append(r.i["log"], frm("msg/a2", PEER_A, r.clock[0]))
    run(channel, r, {1: lambda: append(r.i["log"], frm("msg/a1", PEER_A, r.clock[0])), 3: second}, stop_after=8)
    assert fail["n"] >= 1 and delivered(r) == ["msg/a1"]
    reason = state_of(channel.wake_guards, r.i)["last_reason"]
    assert reason["reason"] == "hop_limit" and reason["keys"] == ["msg/a2"]


# ------------------------------------------------------------------------------------------------ Claude r1 P3

def test_a_message_whose_frame_has_no_ack_flag_is_neither_deferred_nor_hop_held(wg, channel, tmp_path, monkeypatch):
    """held_by_default holds only an explicit false: "absent server-frame data must keep today's wake rule". The
    guards read a missing requires_ack as "no ask" and could hold an ask whose frame lacked the field."""
    i = ident(tmp_path, wake_cooldown_s=120, wake_hop_limit=1)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/0", PEER_A)])
    box[0] = W0 + 5
    bare = message("msg/1", from_peer_id=PEER_A)
    assert g.cooldown_hold([bare], [iso(W0 + 5)], lambda d: None) is False
    assert g.cooldown_hold([bare], [iso(W0 + 5)], NO_ASK) is True                      # the control: an explicit false
    hold = g.hop_hold()
    assert hold(bare) is False and hold(dict(bare, role="cc")) is False
    assert hold(dict(bare, requires_ack=False))                                        # the control


# ================================================================================================ review round 2
# oxxxxxx de21ae: one Codex read and one Claude read of 04c0a8b2. The items are that message's numbers.

# ------------------------------------------------------------------------------------------------ item 1

def test_channel_a_cc_copy_that_asks_is_never_hop_held(channel, rig, monkeypatch):
    """Both reads: a cc copy with requires_ack true from a sender past its hop limit was banked until another
    sender's wake, against the README, the module docstring and held_by_default. The Claude read's loop probe: A is
    over its limit, A copies this seat on an ask, and it arrives at once."""
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 1
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    seen = {}
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a1", PEER_A, r.clock[0])),
        3: lambda: append(r.i["log"], dict(frm("msg/q", PEER_A, r.clock[0], requires_ack=True), role="cc")),
        4: lambda: append(r.i["log"], dict(frm("msg/n", PEER_A, r.clock[0]), role="cc")),      # the control: no ask
        8: lambda: seen.update(at8=list(delivered(r))),
    }, stop_after=8)
    assert seen["at8"] == ["msg/a1", "msg/q"]


# ------------------------------------------------------------------------------------------------ item 2

def test_the_cap_is_counted_in_elapsed_time_from_the_first_pass_that_sees_the_mail(wg, channel, tmp_path, monkeypatch):
    """Codex: wake_now measured the cap by the wall clock, so a settle wait could outlast the cap after the clock
    stepped back. The wait's start is saved by wake_now itself, before either window may hold the mail, and counted
    in elapsed time. A step too big to reconcile ends a wait in progress; with nothing waiting it restarts the
    history."""
    i = ident(tmp_path, wake_cooldown_s=30, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    ev, rx = [frm("msg/1", PEER_A)], [iso(W0)]
    assert g.wake_now(ev, rx, NO_ASK) is False                       # no push ever happened: the wait is saved anyway
    assert waiting(wg, i) == ["kmsg/1#1"]
    w[0], m[0] = W0 + 30, 1030.0
    assert g.wake_now(ev, rx, NO_ASK) is False
    w[0], m[0] = W0 + 55, 1059.0                                      # the wall clock went back 4 s on the way
    assert g.wake_now(ev, rx, NO_ASK) is False                       # 59 s have passed
    m[0] = 1060.0
    assert g.wake_now(ev, rx, NO_ASK) is True                        # 60 s have passed, whatever the wall clock says
    ev2, rx2 = [frm("msg/2", PEER_A)], [iso(W0 + 55)]
    assert g.wake_now(ev2, rx2, NO_ASK) is False                     # a new batch, a new wait
    w[0], m[0] = W0 + 65, 1090.0                                      # 30 s later the wall clock is 24 s behind
    assert g.wake_now(ev2, rx2, NO_ASK) is True                      # a wait in progress, clocks apart: deliver
    g.record_push(ev2)
    gen1 = state_of(wg, i)["gen"]
    w[0], m[0] = W0 + 500, 1200.0                                     # apart again, with nothing waiting
    ev3, rx3 = [frm("msg/3", PEER_B)], [iso(W0 + 499)]
    assert g.wake_now(ev3, rx3, NO_ASK) is False                     # the history starts again, the wait from here
    state = state_of(wg, i)
    assert state["gen"] != gen1 and state["pushes"] == [] and waiting(wg, i) == ["kmsg/3#1"]
    w[0], m[0] = W0 + 558, 1258.0
    assert g.wake_now(ev3, rx3, NO_ASK) is False
    w[0], m[0] = W0 + 559, 1259.0
    assert g.wake_now(ev3, rx3, NO_ASK) is True


@pytest.mark.parametrize("step, by", [(4, 63), (20, 33)])
def test_channel_a_clock_step_during_a_settle_wait_cannot_stretch_the_cap(channel, rig, monkeypatch, step, by):
    """Codex's reproduction in the loop: a 60 s settle window and a 60 s cap, and the wall clock steps back while
    the mail settles. A small step: the notice goes when 60 s have passed (the wall clock would say 64). A step too
    big to reconcile: it goes at once."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 30
    r.i["wake_max_defer_s"] = 60
    clocked(channel, monkeypatch, r, 60)
    skew = [0]
    skewed_loop(channel, monkeypatch, r, skew)
    seen = {}
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
        29: lambda: seen.update(before=list(delivered(r))),
        30: lambda: skew.__setitem__(0, step),
        by: lambda: seen.update(after=list(delivered(r))),
    }, stop_after=by)
    assert seen == {"before": [], "after": ["msg/a"]}


# ------------------------------------------------------------------------------------------------ item 3

def test_a_change_of_the_hop_rule_releases_what_the_old_rule_held(wg, channel, tmp_path, monkeypatch):
    """Codex: a hop hold survived a change that exempts its sender (operator_peer_ids added, channel restarted, same
    state generation), because nothing re-judged the banked line. The reason on the held line names the rule it was
    held under (the limit and the exempt peers); another rule is another reason, and the bank lets the line out."""
    i, b = setup(tmp_path, wake_hop_limit=1)
    clock(wg, monkeypatch, W0)
    g = guards(wg, channel, i)
    g.record_push([frm("msg/a0", PEER_A)])
    append(i["log"], frm("msg/a1", PEER_A))
    end, events = b.collect(wanted, hold=g.hop_hold())
    assert events == []
    b.commit(end, [])
    restarted = guards(wg, channel, i)                                # the control: a restart, nothing changed
    assert b.collect(wanted, hold=restarted.hop_hold())[1] == []
    exempt_now = guards(wg, channel, dict(i, operator_peer_ids=[PEER_A]))
    assert [e["key"] for e in b.collect(wanted, hold=exempt_now.hop_hold())[1]] == ["msg/a1"]
    raised = guards(wg, channel, dict(i, wake_hop_limit=5))
    assert [e["key"] for e in b.collect(wanted, hold=raised.hop_hold())[1]] == ["msg/a1"]


# ------------------------------------------------------------------------------------------------ the P3s

def test_a_wake_makes_the_guards_note_again_what_is_still_held(wg, channel, tmp_path, monkeypatch):
    """Claude r2 P3: record_push cleared the reason in the file but not the guards' memory of what they had noted,
    so a line still held after a wake (a release cut at twelve events) was never noted again."""
    i = ident(tmp_path, wake_hop_limit=1)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    rows = [held_row("msg/x1", hop_reason(g))]
    g.note_held(rows)
    box[0] = W0 + 5
    g.record_push([frm("msg/b0", PEER_B)])
    assert state_of(wg, i)["last_reason"] is None
    g.note_held(rows)
    assert state_of(wg, i)["last_reason"]["keys"] == ["msg/x1"]


def test_an_idle_pass_does_not_read_the_state_file_again(wg, channel, tmp_path, monkeypatch):
    """Claude r2 P3: with a hop limit set every one-second pass read and validated the file. It is read again only
    when its signature changes: after this process's own save, and after a file replaced or deleted by hand."""
    i = ident(tmp_path, wake_hop_limit=1)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    real, reads = wg.load_state, []
    monkeypatch.setattr(wg, "load_state", lambda p: (reads.append(p), real(p))[1])
    for _ in range(5):
        assert g.hop_hold()(frm("msg/a1", PEER_A))
    assert len(reads) == 1
    Path(wg.state_path(i)).unlink()                                   # the reset by hand
    assert g.hop_hold()(frm("msg/a1", PEER_A)) is False
    g.record_push([frm("msg/a2", PEER_A)])                            # this process's own save
    assert g.hop_hold()(frm("msg/a3", PEER_A))
    other = guards(wg, channel, dict(i, operator_peer_ids=[OPER]))    # and a file another writer replaced
    other.record_push([frm("msg/op", OPER)])
    assert g.hop_hold()(frm("msg/a4", PEER_A)) is False


# ================================================================================================ review round 3
# oxxxxxx 9d0f58: on d0f4583e the Claude read said GO and the Codex read FIX (P2 3). The items are that message's.

# ------------------------------------------------------------------------------------------------ item 1

def test_a_later_arrival_with_an_earlier_time_cannot_restart_a_pending_wait(wg, channel, tmp_path, monkeypatch):
    """Codex: the wait's record was keyed by the oldest arrival time alone. The wall clock is rolled back 4 s, the
    channel restarts, and a message that arrives LATER is stamped EARLIER than the one already waiting: the record
    was replaced and the first message woke at 11 s against a 6 s cap. The record is kept while its message is in
    the batch."""
    i = ident(tmp_path, wake_cooldown_s=30, wake_max_defer_s=6)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    m1, m2 = frm("msg/1", PEER_A), frm("msg/2", PEER_B)
    assert g.wake_now([m1], [iso(W0)], NO_ASK) is False              # msg/1 begins to wait
    g = guards(wg, channel, i)                                        # rollback by 4 s, then a restart
    w[0], m[0] = W0 + 1, 1005.0                                       # 5 s have passed; msg/2 was stamped W0 - 2
    both, rx = [m1, m2], [iso(W0), iso(W0 - 2)]
    assert g.wake_now(both, rx, NO_ASK) is False                     # 5 s of the 6
    assert waiting(wg, i) == ["kmsg/1#1", "kmsg/2#1"]                  # msg/1 keeps its own record
    w[0], m[0] = W0 + 2, 1006.0
    assert g.wake_now(both, rx, NO_ASK) is True                      # 6 s: on time


def test_an_older_arrival_that_joins_a_wait_can_only_shorten_it(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_cooldown_s=30, wake_max_defer_s=60)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0 + 100)
    a = frm("msg/a", PEER_A)
    assert g.wake_now([a], [iso(W0 + 100)], NO_ASK) is False
    box[0] = W0 + 110
    assert g.wake_now([a, frm("msg/o", PEER_B)], [iso(W0 + 100), iso(W0 + 45)], NO_ASK) is True   # it waited 65 s
    assert g.wake_now([a, frm("msg/p", PEER_B)], [iso(W0 + 100), iso(W0 + 80)], NO_ASK) is False  # 30 s: shortened
    assert waiting(wg, i) == ["kmsg/a#1", "kmsg/p#1"]
    box[0] = W0 + 139
    assert g.wake_now([a, frm("msg/p", PEER_B)], [iso(W0 + 100), iso(W0 + 80)], NO_ASK) is False
    box[0] = W0 + 140
    assert g.wake_now([a, frm("msg/p", PEER_B)], [iso(W0 + 100), iso(W0 + 80)], NO_ASK) is True


def test_an_arrival_time_no_state_file_could_hold_is_delivered_and_nothing_is_saved(wg, channel, tmp_path, monkeypatch):
    """The Claude read's note: a line stamped before 1970 would be saved as the start of a wait and then read back
    as an unreadable state."""
    i = ident(tmp_path, wake_cooldown_s=30)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    assert g.wake_now([frm("msg/1", PEER_A)], ["1969-12-31T23:59:50.000000Z"], NO_ASK) is True
    assert g.cooldown_hold([frm("msg/1", PEER_A)], ["1969-12-31T23:59:50.000000Z"], NO_ASK) is False
    assert not Path(wg.state_path(i)).exists()


# ------------------------------------------------------------------------------------------------ item 2

def test_a_state_file_that_can_no_longer_be_opened_holds_nothing_though_nothing_else_changed(wg, channel, tmp_path,
                                                                                            monkeypatch):
    """Codex: read permission lost with the same inode, mtime and size, and the cached state kept the hop rule: old
    mail stayed held and new mail was banked. The signature comes from an OPENED descriptor, so a file that does
    not open has none."""
    i = ident(tmp_path, wake_hop_limit=1)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    assert g.hop_hold()(frm("msg/a1", PEER_A))                       # the control, and the state is cached now
    path, real = wg.state_path(i), wg.os.open

    def denied(p, flags, *a, **k):
        if str(p) == path:
            raise PermissionError(13, "Permission denied")
        return real(p, flags, *a, **k)
    monkeypatch.setattr(wg.os, "open", denied)
    hold = g.hop_hold()
    assert hold(frm("msg/a1", PEER_A)) is False and hold.rules == frozenset()


def test_a_failed_read_is_not_remembered_and_a_valid_history_is_not_wiped(wg, channel, tmp_path, monkeypatch):
    """Claude r3 P3: _load cached a failed read too, so one transient failure stuck until the next save, and that
    save (record_push) then treated the file as unreadable and started a new generation."""
    i = ident(tmp_path, wake_hop_limit=1)
    clock(wg, monkeypatch, W0)
    guards(wg, channel, i).record_push([frm("msg/a0", PEER_A)])
    gen0 = state_of(wg, i)["gen"]
    g = guards(wg, channel, i)
    real, n = wg.load_state, {"n": 0}

    def flaky(p):
        n["n"] += 1
        return (wg._fresh(), False) if n["n"] == 1 else real(p)
    monkeypatch.setattr(wg, "load_state", flaky)
    assert g.hop_hold()(frm("msg/a1", PEER_A)) is False              # the read failed: nothing is held on it
    assert g.hop_hold()(frm("msg/a1", PEER_A))                       # and the next pass reads again
    g.record_push([frm("msg/b0", PEER_B)])
    monkeypatch.setattr(wg, "load_state", real)
    state = state_of(wg, i)
    assert state["gen"] == gen0 and wg.counts(state, W0) == {PEER_A: 1, PEER_B: 1}


def test_a_folder_at_the_state_path_holds_nothing(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_cooldown_s=120, wake_hop_limit=1)
    Path(wg.state_path(i)).mkdir()
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    one, rx = [frm("msg/1", PEER_A)], [iso(W0)]
    assert wg.load_state(wg.state_path(i))[1] is False and wg.signature(wg.state_path(i)) is None
    assert g.cooldown_hold(one, rx, NO_ASK) is False and g.wake_now(one, rx, NO_ASK) is True
    assert g.hop_hold()(frm("msg/2", PEER_A)) is False
    with pytest.raises(OSError):
        g.record_push(one)                                            # the channel fences this and logs it once


# ------------------------------------------------------------------------------------------------ item 3

def test_the_reset_marker_starts_a_new_history_and_is_removed(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_hop_limit=1, wake_cooldown_s=120)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    gen0, reason0 = state_of(wg, i)["gen"], hop_reason(g)
    marker = Path(i["log"] + ".channel.guards.reset")
    marker.touch()
    box[0] = W0 + 5
    hold = g.hop_hold()
    assert hold(frm("msg/a1", PEER_A)) is False and reason0 not in hold.rules
    assert not marker.exists()
    state = state_of(wg, i)
    assert state["gen"] != gen0 and state["pushes"] == [] and state["last_push_at"] is None
    assert g.cooldown_hold([frm("msg/b1", PEER_B)], [iso(W0 + 5)], NO_ASK) is False     # the cooldown went with it


@pytest.mark.parametrize("how", ["the file deleted", "the marker", "the marker during the replace"])
def test_a_save_in_flight_cannot_undo_a_reset_by_hand(wg, channel, tmp_path, monkeypatch, how):
    """Codex: the state file was deleted between a pass's load and its save, the save recreated the old generation,
    and the mail stayed held. A save is skipped when a reset is pending or the file is not the one the pass loaded;
    the marker survives even a save that was already past that check."""
    i = ident(tmp_path, wake_hop_limit=1)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    gen0, reason0 = state_of(wg, i)["gen"], hop_reason(g)
    assert g.hop_hold()(frm("msg/a1", PEER_A))                       # the control
    marker, armed = Path(i["log"] + ".channel.guards.reset"), [True]
    real_load, real_replace = g._load, wg.os.replace

    def load_then_reset():
        out = real_load()
        if armed[0]:
            armed[0] = False
            if how == "the file deleted":
                Path(wg.state_path(i)).unlink()
            else:
                marker.touch()
        return out

    def replace_after_marker(a, b):
        if armed[0]:
            armed[0] = False
            marker.touch()
        return real_replace(a, b)
    if how == "the marker during the replace":
        monkeypatch.setattr(wg.os, "replace", replace_after_marker)
    else:
        monkeypatch.setattr(g, "_load", load_then_reset)
    g.note_held([held_row("msg/x1", reason0)])                        # the save in flight
    assert armed == [False]
    hold = g.hop_hold()
    assert hold(frm("msg/a1", PEER_A)) is False and reason0 not in hold.rules
    assert not marker.exists()
    state, ok = wg.load_state(wg.state_path(i))
    assert ok and state["gen"] != gen0


def test_channel_the_reset_marker_releases_what_the_hop_limit_held(channel, rig, monkeypatch):
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 1
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    seen = {}

    def at6():
        seen[6] = list(delivered(r))
        Path(r.i["log"] + ".channel.guards.reset").touch()
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a1", PEER_A, r.clock[0])),
        3: lambda: append(r.i["log"], frm("msg/a2", PEER_A, r.clock[0])),
        6: at6,
        9: lambda: seen.update({9: list(delivered(r))}),
    }, stop_after=9)
    assert seen == {6: ["msg/a1"], 9: ["msg/a1", "msg/a2"]}
    assert not Path(r.i["log"] + ".channel.guards.reset").exists()


# ================================================================================================ review round 4
# oxxxxxx 27d6da: on 4ee798e1 the Claude read said GO and the Codex read FIX (P2 1, P3 3).

# ------------------------------------------------------------------------------------------------ the P2

def test_a_later_arrival_that_takes_over_the_wait_and_then_leaves_does_not_move_the_first_deadline(
        wg, channel, tmp_path, monkeypatch):
    """Codex, cap 6 s: A starts at elapsed 0, stamped W. At elapsed 2 the wall reads W+1 and B, which arrived
    later, carries a rollback stamp of W-2, so B is the older one (3 s). A signed fetch removes B before elapsed 3,
    when the wall reads W+2. With ONE shared record B had taken it over, and when B left, A was written again as
    2 s old: due at elapsed 7. Each message keeps its own record, so A is due at elapsed 6."""
    i = ident(tmp_path, wake_cooldown_s=30, wake_max_defer_s=6)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a, b = frm("msg/A", PEER_A), frm("msg/B", PEER_B)
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 1, 1002.0
    assert g.wake_now([a, b], [iso(W0), iso(W0 - 2)], NO_ASK) is False
    w[0], m[0] = W0 + 2, 1003.0                                       # B was fetched: only A is left
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 4.9, 1005.9
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 5, 1006.0
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                # 6 s after A began to wait, not 7
    assert waiting(wg, i) == ["kmsg/A#1"]                             # B's record went with B


def test_the_cooldown_counts_each_message_by_its_own_record_too(wg, channel, tmp_path, monkeypatch):
    """The same case through cooldown_hold, which shares the records."""
    i = ident(tmp_path, wake_cooldown_s=30, wake_max_defer_s=6)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    g.record_push([frm("msg/0", PEER_A)])
    a, b = frm("msg/A", PEER_A), frm("msg/B", PEER_B)
    assert g.cooldown_hold([a], [iso(W0)], NO_ASK) is True
    w[0], m[0] = W0 + 1, 1002.0
    assert g.cooldown_hold([a, b], [iso(W0), iso(W0 - 2)], NO_ASK) is True
    w[0], m[0] = W0 + 2, 1003.0
    assert g.cooldown_hold([a], [iso(W0)], NO_ASK) is True
    w[0], m[0] = W0 + 5, 1006.0
    assert g.cooldown_hold([a], [iso(W0)], NO_ASK) is False


# ------------------------------------------------------------------------------------------------ the P3s

def test_channel_an_idle_cooldown_only_seat_carries_out_a_reset_marker(channel, rig, monkeypatch):
    """Codex P3: with no hop limit and an empty spool a pass loaded no state, so the marker sat there until mail
    came. It is looked for at the start of every pass."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 60
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    marker, seen = Path(r.i["log"] + ".channel.guards.reset"), {}

    def at4():
        seen["gen"] = state_of(channel.wake_guards, r.i)["gen"]
        marker.touch()
    run(channel, r, {1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])), 4: at4}, stop_after=7)
    state = state_of(channel.wake_guards, r.i)
    assert not marker.exists() and state["gen"] != seen["gen"] and state["last_push_at"] is None


def test_a_folder_at_the_markers_path_is_not_a_marker_and_is_said_once(wg, channel, tmp_path, monkeypatch):
    """Codex P3: anything at the marker's path counted as a marker. A folder there made every reset's unlink fail,
    and from then on no save was written, with nothing to say why."""
    i = ident(tmp_path, wake_hop_limit=1)
    Path(i["log"] + ".channel.guards.reset").mkdir()
    said = []
    g = guards(wg, channel, i, said)
    clock(wg, monkeypatch, W0)
    g.begin_pass()
    g.record_push([frm("msg/a0", PEER_A)])                            # saves still work
    for _ in range(3):
        g.begin_pass()
        assert g.hop_hold()(frm("msg/a1", PEER_A))                   # and the history is kept
    assert len(said) == 1 and "not a regular file" in said[0] and "seat" in said[0]


def test_a_reset_that_cannot_be_completed_holds_nothing_and_is_said_once(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_hop_limit=1)
    said = []
    g = guards(wg, channel, i, said)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    marker = Path(i["log"] + ".channel.guards.reset")
    marker.touch()
    real = wg.os.unlink

    def stuck(p, *a, **k):
        if str(p) == str(marker):
            raise PermissionError(13, "Permission denied")
        return real(p, *a, **k)
    monkeypatch.setattr(wg.os, "unlink", stuck)
    for _ in range(3):
        g.begin_pass()
        assert g.hop_hold()(frm("msg/a1", PEER_A)) is False
    assert len(said) == 1 and "could not be completed (PermissionError)" in said[0]
    monkeypatch.setattr(wg.os, "unlink", real)
    g.begin_pass()
    assert not marker.exists() and len(said) == 1


def test_a_link_at_the_state_path_is_refused_on_a_cache_hit_too(wg, channel, tmp_path, monkeypatch):
    """Codex P3 (portability): where O_NOFOLLOW does not exist, the signature check opened the path without the
    link check the read makes, so a cached state could outlive a link swapped in. One opener serves both. The link
    is simulated (this box cannot make one without privilege): the check that judges a link says yes."""
    i = ident(tmp_path, wake_hop_limit=1)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    assert g.hop_hold()(frm("msg/a1", PEER_A))                       # the control, and the state is cached now
    monkeypatch.setattr(wg, "_is_link", lambda st: True)
    assert wg.signature(wg.state_path(i)) is None and wg.load_state(wg.state_path(i))[1] is False
    hold = g.hop_hold()
    assert hold(frm("msg/a1", PEER_A)) is False and hold.rules == frozenset()


# ================================================================================================ review round 5
# oxxxxxx b4c642 (a reviewer's read ce4cd7 of 337e10b5: P1 1, P2 3, P3 3) and the P3s of oxxxxxx 455e0e.

# ------------------------------------------------------------------------------------------------ the P1

def test_channel_with_no_guard_setting_calls_deliver_once_as_it_did_before_c4(channel, rig, monkeypatch):
    """The loop passed the guards as a fourth argument on every pass, set or not. A three-argument stand-in for
    _deliver_once (tests/test_postbox_hz_r2_readers.py has one) then raised TypeError on every pass, and that test
    retried on its mocked sleep for ever: the gate would have hung. With no wake_* setting the call has three
    arguments again."""
    r = rig
    r.release()
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    real, calls = channel._deliver_once, []

    def three(i, b, opts=None):
        calls.append(1)
        return real(i, b, opts)
    monkeypatch.setattr(channel, "_deliver_once", three)
    run(channel, r, {1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0]))}, stop_after=4)
    assert "channel_error" not in kinds(r) and delivered(r) == ["msg/a"] and calls


def test_channel_with_a_guard_set_hands_the_guards_to_deliver_once(channel, rig, monkeypatch):
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 3
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    real, seen = channel._deliver_once, []

    def any_shape(i, b, opts=None, *rest):
        seen.append(rest)
        return real(i, b, opts, *rest)
    monkeypatch.setattr(channel, "_deliver_once", any_shape)
    run(channel, r, {1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0]))}, stop_after=4)
    assert delivered(r) == ["msg/a"]
    assert seen and all(len(rest) == 1 and isinstance(rest[0], channel.wake_guards.Guards) for rest in seen)


# ------------------------------------------------------------------------------------------------ the P2s

def test_a_quiet_pass_clears_a_cooldown_reason_whose_batch_has_gone(wg, channel, tmp_path, monkeypatch):
    """antigravity: cooldown_hold wrote its reason over the hop-limit one without telling the guards' memory of what
    they had noted. When the deferred batch then went away without a push (the seat fetched it), the quiet pass saw
    "nothing changed" and the stale cooldown reason stayed."""
    i = ident(tmp_path, wake_hop_limit=1, wake_cooldown_s=120)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    rows = [held_row("msg/x1", hop_reason(g))]
    g.note_held(rows)
    box[0] = W0 + 5
    assert g.cooldown_hold([frm("msg/b1", PEER_B)], [iso(W0 + 5)], NO_ASK) is True
    assert state_of(wg, i)["last_reason"]["reason"] == "cooldown" and waiting(wg, i) == ["kmsg/b1#1"]
    box[0] = W0 + 8
    g.note_held(rows)                                                 # msg/b1 was fetched: a quiet pass
    state = state_of(wg, i)
    assert state["last_reason"]["reason"] == "hop_limit" and state["last_reason"]["keys"] == ["msg/x1"]
    assert state["defer"] is None
    only_cooldown = ident(tmp_path / "c", wake_cooldown_s=120) if (tmp_path / "c").mkdir() is None else None
    gc = guards(wg, channel, only_cooldown)
    gc.record_push([frm("msg/a0", PEER_A)])
    assert gc.cooldown_hold([frm("msg/b1", PEER_B)], [iso(W0 + 8)], NO_ASK) is True
    gc.note_held(None)
    state = state_of(wg, only_cooldown)
    assert state["last_reason"] is None and state["defer"] is None
    saves = []
    monkeypatch.setattr(wg, "save_state", lambda *a, **k: saves.append(a))
    gc.note_held(None)
    assert saves == []                                                # and it costs nothing when nothing changed


def test_the_status_row_says_what_the_guards_would_do_now(wg, channel, tmp_path, monkeypatch):
    """antigravity: status_row counted wakes for a peer that has since been made exempt and showed it as held, and
    it took no notice of a reset that is waiting."""
    i = ident(tmp_path, wake_hop_limit=1)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    row = wg.status_row(i, at=W0)
    assert row["state"] == "held" and row["hop_held_peers"] == [PEER_A]            # the control
    exempt_now = wg.status_row(dict(i, operator_peer_ids=[PEER_A.upper()]), at=W0)
    assert exempt_now["state"] == "listening" and exempt_now["hop_held_peers"] == []
    Path(i["log"] + ".channel.guards.reset").touch()
    pending = wg.status_row(i, at=W0)
    assert pending["state"] == "listening" and pending["last_wake_at"] is None and pending["wakes_last_hour"] == 0
    Path(i["log"] + ".channel.guards.reset").unlink()
    Path(i["log"] + ".channel.guards.reset").mkdir()                  # not a marker: the saved state counts
    assert wg.status_row(i, at=W0)["state"] == "held"


def test_a_reset_that_cannot_complete_is_tried_once_a_pass(wg, channel, tmp_path, monkeypatch):
    """a reviewer P2, Codex P3: with a marker that cannot be removed, every load in a pass ran the whole reset
    again (save, fsync, replace): twice on an idle pass, four times on an active one."""
    i = ident(tmp_path, wake_hop_limit=1, wake_cooldown_s=60)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    marker = Path(i["log"] + ".channel.guards.reset")
    marker.touch()
    real_unlink, real_save, saves = wg.os.unlink, wg.save_state, []

    def stuck(p, *a, **k):
        if str(p) == str(marker):
            raise PermissionError(13, "Permission denied")
        return real_unlink(p, *a, **k)
    monkeypatch.setattr(wg.os, "unlink", stuck)
    monkeypatch.setattr(wg, "save_state", lambda *a, **k: (saves.append(1), real_save(*a, **k))[1])
    one, rx = [frm("msg/b1", PEER_B)], [iso(W0)]
    for n in (1, 2):                                                  # two passes: one try each
        g.begin_pass()
        assert g.hop_hold()(frm("msg/a1", PEER_A)) is False
        assert g.wake_now(one, rx, NO_ASK) is True
        assert g.cooldown_hold(one, rx, NO_ASK) is False
        g.record_push(one)
        g.note_held(None)
        assert len(saves) == n


# ------------------------------------------------------------------------------------------------ the P3s

def test_channel_a_cc_copy_with_no_ack_flag_woke_the_seat_and_its_sender_is_charged(channel, rig, monkeypatch):
    """a reviewer P3: the cc hold holds only an explicit false, so a cc copy whose frame carried no requires_ack
    wakes the seat; the wake record read "no flag" as "no ask" and charged nobody."""
    r = rig
    r.release()
    r.i["hold_cc_without_ack"] = True
    r.i["wake_hop_limit"] = 5
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    bare_cc = dict(message("msg/c", from_peer_id=PEER_A), role="cc")
    run(channel, r, {1: lambda: append(r.i["log"], dict(bare_cc, rx_at=iso(r.clock[0])))}, stop_after=4)
    assert delivered(r) == ["msg/c"]
    assert channel.wake_guards.counts(state_of(channel.wake_guards, r.i), r.clock[0]) == {PEER_A: 1}


def test_long_keys_with_one_beginning_keep_separate_wait_records(wg, channel, tmp_path, monkeypatch):
    """Codex r5 P3: the wait's identity was the key's first 128 characters, so two long keys with one beginning
    shared a record. The whole key counts (a digest), a version of any size cannot break the record, and the
    state still loads."""
    i = ident(tmp_path, wake_cooldown_s=30, wake_max_defer_s=6)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/" + "k" * 300 + "-A", PEER_A)
    b = frm("msg/" + "k" * 300 + "-B", PEER_B)                        # the same version: only the key's END differs
    huge = frm("msg/v", PEER_B, version=10 ** 400)
    assert g.wake_now([a, huge], [iso(W0), iso(W0)], NO_ASK) is False
    assert waiting(wg, i)[-1] == "kmsg/v#"                             # a version of any size: left out, not written
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 1, 1002.0
    assert g.wake_now([a, b], [iso(W0), iso(W0 - 2)], NO_ASK) is False
    ids = waiting(wg, i)
    assert len(ids) == 2 and all(len(x) <= wg.WAIT_ID_MAX for x in ids)
    w[0], m[0] = W0 + 2, 1003.0
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False               # B left; A keeps its own deadline
    w[0], m[0] = W0 + 4.9, 1005.9
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 5, 1006.0
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True


# ================================================================================================ after round 5
# pxx d6daf3 (found by a Codex read, reproduced by pxx), on c4fdd40b.

def test_a_new_sender_is_counted_after_a_quiet_hour_though_the_name_table_was_full(wg, channel, tmp_path, monkeypatch):
    """The 256-name limit was checked against the SAVED table, which still held the senders of rows that had left
    the hour. 256 senders inside one hour, 3,601 s of silence, then a new sender: it was not counted, so with a
    limit of 1 its next ordinary message woke the seat a second time."""
    i = ident(tmp_path, wake_hop_limit=1)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    senders = ["%08x-0000-4000-8000-000000000000" % n for n in range(wg.MAX_PEERS)]
    for n in range(0, wg.MAX_PEERS, wg.MAX_PUSH_PEERS):
        box[0] = W0 + n
        g.record_push([frm("msg/%d" % k, senders[k]) for k in range(n, min(n + wg.MAX_PUSH_PEERS, wg.MAX_PEERS))])
    assert len(state_of(wg, i)["peers"]) == wg.MAX_PEERS             # the table is full
    new = "ffffffff-0000-4000-8000-00000000000f"
    box[0] += 1
    g.record_push([frm("msg/late", new)])                             # the control: inside the hour, no room
    assert g.hop_hold()(frm("msg/late2", new)) is False
    box[0] += wg.HOP_WINDOW_S + 1                                     # every row has left the hour
    g.record_push([frm("msg/new1", new)])
    state = state_of(wg, i)
    assert state["peers"] == [new] and wg.counts(state, box[0]) == {new: 1}
    assert g.hop_hold()(frm("msg/new2", new))                        # its second message is held


def test_a_wait_that_wake_now_began_is_cleared_by_the_next_quiet_pass(wg, channel, tmp_path, monkeypatch):
    """pxx's test gap: wake_now tells the guards that what a quiet pass noted is out of date. Without that, a
    wait record saved by wake_now stayed in the file after its batch was fetched."""
    i = ident(tmp_path, wake_cooldown_s=30, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    g.note_held(None)                                                 # a quiet pass: nothing to note
    assert g.wake_now([frm("msg/b1", PEER_B)], [iso(W0)], NO_ASK) is False
    assert waiting(wg, i) == ["kmsg/b1#1"]
    g.note_held(None)                                                 # msg/b1 was fetched: the next quiet pass
    assert state_of(wg, i)["defer"] is None


# pxx 77d96a (its reader of the mod and the documents), on c4fdd40b.

def test_a_typo_in_operator_peer_ids_turns_the_guards_off_and_holds_nothing(wg, channel, tmp_path, monkeypatch):
    """A malformed list kept the guards on and dropped the LISTED exemptions, so the peer the list meant to exempt
    had its second message held: a typo held mail, against "a typo neither holds mail nor passes unseen"."""
    said = []
    i = ident(tmp_path, wake_hop_limit=1, wake_cooldown_s=60, operator_peer_ids=[PEER_A, "typo"])
    g = guards(wg, channel, i, said)
    clock(wg, monkeypatch, W0)
    assert not g.active and len(said) == 1 and "operator_peer_ids" in said[0]
    g.record_push([frm("msg/a1", PEER_A)])
    assert g.hop_hold() is None                                       # no hop rule at all
    assert g.cooldown_hold([frm("msg/a2", PEER_A)], [iso(W0)], NO_ASK) is False
    assert not Path(wg.state_path(i)).exists()
    spelled = guards(wg, channel, dict(i, operator_peer_ids=[PEER_A]))            # the control: spelled right
    spelled.record_push([frm("msg/b1", PEER_B)])
    assert spelled.active and spelled.hop_hold()(frm("msg/a2", PEER_A)) is False
    assert spelled.hop_hold()(frm("msg/b2", PEER_B))


def test_channel_the_notice_says_message_for_a_held_to_message_and_cc_message_for_a_held_copy(channel, rig, monkeypatch):
    """The held line's noun, from rows the bank really holds (the first test of it handed the wording its rows): A's
    second message, addressed to this seat, is held by the hop limit; B's wake names it as a "message". With only a
    cc copy held (the cc hold), the line says "cc message"."""
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 1
    r.i["hold_cc_without_ack"] = True
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a1", PEER_A, r.clock[0])),
        3: lambda: append(r.i["log"], *[frm("msg/h%02d" % n, PEER_A, r.clock[0]) for n in range(13)]),
        6: lambda: append(r.i["log"], frm("msg/b1", PEER_B, r.clock[0])),
    }, stop_after=9)
    lines = [ln for content, _meta in r.pushed for ln in content.splitlines() if ln.startswith("held: ")]
    assert lines and all(" message" in ln and " cc message" not in ln for ln in lines), lines


def test_channel_the_notice_says_cc_message_when_only_cc_copies_are_held(channel, rig, monkeypatch):
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 5
    r.i["hold_cc_without_ack"] = True
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    run(channel, r, {
        1: lambda: append(r.i["log"], *[dict(frm("msg/c%02d" % n, PEER_A, r.clock[0]), role="cc") for n in range(13)]),
        4: lambda: append(r.i["log"], frm("msg/b1", PEER_B, r.clock[0])),
    }, stop_after=7)
    lines = [ln for content, _meta in r.pushed for ln in content.splitlines() if ln.startswith("held: ")]
    assert lines and all(" cc message" in ln for ln in lines), lines


# oxxxxxx e87573: the P3s of the round-6 reads of c4fdd40b (both GO).

def test_a_long_keys_short_form_never_meets_another_messages_literal_key(wg, channel, tmp_path, monkeypatch):
    """Codex r6: a long key's 128-character short form could equal a different message's literal 128-character key
    at the same version; the two then shared one wait, and when the older one left, the younger was due early. The
    identity's first character says its kind, so the kinds never meet. The literal keys tried here are taken from
    the identity the code really saved for the long key (with and without its first character), plus the form the
    previous head gave, so the test holds whatever the short form looks like."""
    import hashlib
    i = ident(tmp_path, wake_cooldown_s=30, wake_max_defer_s=6)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    long = "msg/" + "k" * 300
    old = frm(long, PEER_A)
    assert g.wake_now([old], [iso(W0)], NO_ASK) is False
    (saved,) = waiting(wg, i)
    assert saved.endswith("#1") and len(saved) <= wg.WAIT_ID_MAX
    digest = hashlib.sha256(long.encode()).hexdigest()
    lookalikes = [saved[:-2], saved[1:-2], long[:95] + "~" + digest[:32]]
    young = [frm(k, PEER_B) for k in lookalikes]
    w[0], m[0] = W0 + 4, 1004.0
    batch, rx = [old] + young, [iso(W0)] + [iso(W0 + 4)] * len(young)
    assert g.wake_now(batch, rx, NO_ASK) is False
    assert len(set(waiting(wg, i))) == 1 + len(young)                # one record each
    w[0], m[0] = W0 + 6.5, 1006.5                                     # the old one was fetched at 6 s; the young are 2.5 s old
    assert g.wake_now(young, rx[1:], NO_ASK) is False                # not due at 2.5 s under a 6 s cap
    w[0], m[0] = W0 + 10, 1010.0
    assert g.wake_now(young, rx[1:], NO_ASK) is True


def test_a_quiet_pass_clears_stale_waits_and_keeps_the_time_an_unchanged_hold_was_noted(wg, channel, tmp_path,
                                                                                         monkeypatch):
    """Claude r6: nothing tested the clearing of wait records when the hop reason itself is unchanged (a mutant
    without that clause passed), and when it did clear them the hold's time was rewritten to the quiet pass."""
    i = ident(tmp_path, wake_hop_limit=1, wake_cooldown_s=30, wake_max_defer_s=60)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    rows = [held_row("msg/x1", hop_reason(g))]
    box[0] = W0 + 10
    g.note_held(rows)
    assert state_of(wg, i)["last_reason"]["at"] == W0 + 10
    box[0] = W0 + 40                                                  # past the cooldown: only wake_now saves a wait
    assert g.wake_now([frm("msg/b1", PEER_B)], [iso(W0 + 40)], NO_ASK) is False
    assert waiting(wg, i) == ["kmsg/b1#1"]
    box[0] = W0 + 50
    g.note_held(rows)                                                 # msg/b1 was fetched; the same line is still held
    state = state_of(wg, i)
    assert state["defer"] is None
    assert state["last_reason"] == {"reason": "hop_limit", "keys": ["msg/x1"], "at": W0 + 10}


# oxxxxxx 38913e (part 2 of the combined list): pxx's C, and the last small items.

def test_the_pass_that_carries_out_a_reset_delivers_what_is_waiting(wg, channel, tmp_path, monkeypatch):
    """pxx ae39dc: a reset removes the wait records, so the cap was counted again from the arrival stamp under the
    wall clock; a clock that had stepped back during that wait made it longer by the step. The pass that resets
    answers "deliver"; a wait that begins after it is counted from its own first pass."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    ev, rx = [frm("msg/1", PEER_A)], [iso(W0)]
    g.begin_pass()
    assert g.wake_now(ev, rx, NO_ASK) is False
    w[0], m[0] = W0 + 6, 1010.0                                       # 10 s have passed; the wall clock is 4 s behind
    g.begin_pass()
    assert g.wake_now(ev, rx, NO_ASK) is False
    w[0], m[0] = W0 + 16, 1020.0
    Path(i["log"] + ".channel.guards.reset").touch()
    g.begin_pass()                                                    # the reset is carried out here
    assert g.wake_now(ev, rx, NO_ASK) is True                        # and its pass delivers what is waiting
    assert not Path(i["log"] + ".channel.guards.reset").exists()
    w[0], m[0] = W0 + 17, 1021.0
    g.begin_pass()                                                    # the next pass counts as usual again
    later = [frm("msg/2", PEER_A)]
    assert g.wake_now(later, [iso(W0 + 17)], NO_ASK) is False
    w[0], m[0] = W0 + 46.9, 1050.9
    g.begin_pass()
    assert g.wake_now(later, [iso(W0 + 17)], NO_ASK) is False
    w[0], m[0] = W0 + 47, 1051.0
    g.begin_pass()
    assert g.wake_now(later, [iso(W0 + 17)], NO_ASK) is True


@pytest.mark.parametrize("how", ["marker", "delete"])
def test_channel_a_reset_with_a_stepped_clock_never_lengthens_a_wait(channel, rig, monkeypatch, how):
    """pxx's input in the loop: cooldown 600, cap 30, settle window 60; one ordinary message at 0 s; the wall clock
    steps back 4 s at 10 s; the reset (the marker, or the state file deleted) at 20 s. It was delivered 34 s after
    it arrived. It goes with the pass that resets. The control (the step alone) is the settle test of round 2."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 600
    r.i["wake_max_defer_s"] = 30
    clocked(channel, monkeypatch, r, 60)
    skew = [0]
    skewed_loop(channel, monkeypatch, r, skew)
    seen = {}

    def reset():
        seen["before"] = list(delivered(r))
        if how == "marker":
            Path(r.i["log"] + ".channel.guards.reset").touch()
        else:
            Path(r.i["log"] + ".channel.guards.json").unlink()
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
        11: lambda: skew.__setitem__(0, 4),
        21: reset,
        24: lambda: seen.update(after=list(delivered(r))),
    }, stop_after=24)
    assert seen == {"before": [], "after": ["msg/a"]}


@pytest.mark.parametrize("key, value", [("wake_cooldown_s", 5), ("wake_max_defer_s", 60), ("wake_hop_limit", 3)])
def test_channel_wake_settings_without_the_module_are_said_once(channel, rig, monkeypatch, key, value):
    """pxx ae39dc: an install without wake_guards.py ignored the wake_* settings without a word."""
    r = rig
    r.release()
    r.i[key] = value
    clocked(channel, monkeypatch, r, None)
    monkeypatch.setattr(channel, "wake_guards", None)
    run(channel, r, {
        1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
        2: lambda: append(r.i["log"], frm("msg/b", PEER_B, r.clock[0])),
    }, stop_after=6)
    assert kinds(r) == ["channel_open", "channel_error", "message", "message"]
    assert "wake_guards.py is not beside meshy_channel.py" in r.pushed[1][0]


def test_channel_no_wake_setting_and_no_module_says_nothing(channel, rig, monkeypatch):
    r = rig
    r.release()
    clocked(channel, monkeypatch, r, None)
    monkeypatch.setattr(channel, "wake_guards", None)
    run(channel, r, {1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0]))}, stop_after=4)
    assert kinds(r) == ["channel_open", "message"]


# oxxxxxx c6c4a6: two things nothing pinned (pxx 031d50).

def test_the_clocks_may_disagree_by_five_seconds_and_no_more(wg, channel, tmp_path, monkeypatch):
    """The tolerance between the wall clock and the anchored monotonic clock: at 5 s the saved times still count,
    past it nothing saved may hold or defer mail. Both directions."""
    assert wg.CLOCK_TOLERANCE_S == 5.0
    state = dict(wg._fresh(), anchor=[W0, 1000.0])
    assert wg.guard_time(state, W0 + 15.0, 1010.0) == (W0 + 10.0, True)            # the wall clock 5 s ahead
    assert wg.guard_time(state, W0 + 5.0, 1010.0) == (W0 + 10.0, True)             # 5 s behind
    assert wg.guard_time(state, W0 + 15.5, 1010.0) == (W0 + 15.5, False)
    assert wg.guard_time(state, W0 + 4.5, 1010.0) == (W0 + 4.5, False)
    i = ident(tmp_path, wake_cooldown_s=600, wake_hop_limit=1)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    g.record_push([frm("msg/a0", PEER_A)])
    one, rx = [frm("msg/b1", PEER_B)], [iso(W0 + 1)]
    w[0], m[0] = W0 + 15.0, 1010.0                                    # 5 s apart: still held and still counted
    assert g.cooldown_hold(one, rx, NO_ASK) is True and g.hop_hold()(frm("msg/a1", PEER_A))
    w[0], m[0] = W0 + 15.5, 1010.0                                    # 5.5 s apart: nothing saved is trusted
    assert g.cooldown_hold(one, rx, NO_ASK) is False and g.hop_hold()(frm("msg/a1", PEER_A)) is False


def test_a_wake_clears_the_wait_records(wg, channel, tmp_path, monkeypatch):
    i = ident(tmp_path, wake_cooldown_s=30, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    b1 = frm("msg/b1", PEER_B)
    assert g.wake_now([b1], [iso(W0)], NO_ASK) is False
    assert waiting(wg, i) == ["kmsg/b1#1"]
    g.record_push([frm("msg/a0", PEER_A)])                            # another message woke the seat
    assert state_of(wg, i)["defer"] is None


# oxxxxxx 561bfc and pxx 4749c8 (round 7): the reset's ready state outlives a failed pass, and only for what waited.

def loop_seconds(channel, r, script, stop_at):
    """Run tail() with each sleep moving the clock by its own length (a retry after a failed pass is RETRY_S); the
    script runs at whole seconds of the clock, once each."""
    done = set()

    def on_sleep(s):
        r.clock[0] += s
        now = int(round(r.clock[0] - W0))
        for t in sorted(script):
            if t <= now and t not in done:
                done.add(t)
                script[t]()
        if now >= stop_at:
            raise Stop()
    r.on_sleep = on_sleep
    with pytest.raises(Stop):
        channel.tail(r.i)


def test_channel_a_reset_pass_whose_push_fails_delivers_at_the_retry(channel, rig, monkeypatch):
    """The refuter's case through the real loop: cooldown 600, cap 60, settle 60; one ordinary message at 1 s; the
    wall clock steps back 4 s at 10 s; the marker at 20 s, and the push of that pass fails. The retry (RETRY_S
    later) delivers it. Before: the retry counted the wait again from the stamp and held it to 64 s."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 600
    r.i["wake_max_defer_s"] = 60
    clocked(channel, monkeypatch, r, 60)
    skew = [0]
    skewed_loop(channel, monkeypatch, r, skew)
    real, pushes, fail = channel.push, [], {"armed": False, "n": 0}

    def push(content, **meta):
        if meta.get("kind") in ("message", "batch") and fail["armed"]:
            fail["armed"], fail["n"] = False, fail["n"] + 1
            raise OSError("pipe closed")
        if meta.get("kind") in ("message", "batch"):
            pushes.append(int(round(r.clock[0] - W0)))
        return real(content, **meta)
    monkeypatch.setattr(channel, "push", push)

    def marker():
        Path(r.i["log"] + ".channel.guards.reset").touch()
        fail["armed"] = True
    loop_seconds(channel, r, {1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
                              10: lambda: skew.__setitem__(0, 4), 20: marker}, stop_at=70)
    assert fail["n"] == 1 and delivered(r) == ["msg/a"]
    assert pushes and pushes[0] <= 20 + channel.RETRY_S + 1, pushes


def test_a_new_session_after_a_failed_reset_pass_delivers_at_its_first_pass(wg, channel, tmp_path, monkeypatch):
    """pxx's verifier: the reset pass fails as the session closes; a new channel opens at 24 s. The ready state is
    in the saved wait records, so the new process delivers at its first pass (it counted 34 s before)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    ev, rx = [frm("msg/1", PEER_A)], [iso(W0)]
    g.begin_pass()
    assert g.wake_now(ev, rx, NO_ASK) is False
    w[0], m[0] = W0 + 6, 1010.0                                       # the wall clock steps back 4 s
    g.begin_pass()
    assert g.wake_now(ev, rx, NO_ASK) is False
    w[0], m[0] = W0 + 16, 1020.0
    Path(i["log"] + ".channel.guards.reset").touch()
    g.begin_pass()
    assert g.wake_now(ev, rx, NO_ASK) is True                        # the reset pass: due; its push then fails
    w[0], m[0] = W0 + 20, 1024.0                                      # a new session
    fresh = guards(wg, channel, i)
    fresh.begin_pass()
    assert fresh.wake_now(ev, rx, NO_ASK) is True
    fresh.record_push(ev)                                             # pushed: the mark goes with it
    assert state_of(wg, i)["defer"] is None


def test_only_what_waited_before_a_reset_is_due_and_new_mail_waits_as_usual(wg, channel, tmp_path, monkeypatch):
    """Brand-new mail must not ride a reset past the settle window: not in the reset pass itself (Codex r7 P3),
    and not when it arrives between a failed reset pass and the retry, the first message fetched meanwhile (pxx)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    a, b = frm("msg/a", PEER_A), frm("msg/b", PEER_B)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    box[0] = W0 + 20
    Path(i["log"] + ".channel.guards.reset").touch()
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                # a waited: due; the push fails
    box[0] = W0 + 50                                                  # the retry; a was fetched, b arrived at 45 s
    g.begin_pass()
    assert g.wake_now([b], [iso(W0 + 45)], NO_ASK) is False          # b waits as usual
    assert g._ready == set()                                          # a left: its mark went with it (Codex r8)
    j = ident(tmp_path / "j", wake_cooldown_s=600, wake_max_defer_s=60) if (tmp_path / "j").mkdir() is None else None
    h = guards(wg, channel, j)
    Path(j["log"] + ".channel.guards.reset").touch()
    h.begin_pass()                                                    # the marker with nothing waiting before it
    assert h.wake_now([b], [iso(W0 + 49)], NO_ASK) is False          # brand-new mail in the reset pass waits


def test_a_state_file_that_cannot_be_reached_is_unknown_not_deleted(wg, channel, tmp_path, monkeypatch):
    """codex-pxx-cli: when the parent folder cannot be searched, the missing-file check read the state file as
    deleted, which is a reset: the history went. It is unknown now: nothing is held meanwhile, the history stays."""
    i = ident(tmp_path, wake_hop_limit=1, wake_cooldown_s=600)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    g.record_push([frm("msg/a0", PEER_A)])
    assert g.wake_now([frm("msg/b1", PEER_B)], [iso(W0)], NO_ASK) is False      # a wait is in progress
    gen0 = state_of(wg, i)["gen"]
    assert g.hop_hold()(frm("msg/a1", PEER_A))                       # the control
    path, real_open, real_lstat = wg.state_path(i), wg.os.open, wg.os.lstat

    def denied_open(p, *a, **k):
        if str(p) == path:
            raise PermissionError(13, "Permission denied")
        return real_open(p, *a, **k)

    def denied_lstat(p, *a, **k):
        if str(p) == path:
            raise PermissionError(13, "Permission denied")
        return real_lstat(p, *a, **k)
    monkeypatch.setattr(wg.os, "open", denied_open)
    monkeypatch.setattr(wg.os, "lstat", denied_lstat)
    hold = g.hop_hold()
    assert hold(frm("msg/a1", PEER_A)) is False and hold.rules == frozenset()     # unknown: nothing held
    monkeypatch.setattr(wg.os, "open", real_open)
    monkeypatch.setattr(wg.os, "lstat", real_lstat)
    assert g.hop_hold()(frm("msg/a1", PEER_A))                       # reachable again: the history is still there
    state = state_of(wg, i)
    assert state["gen"] == gen0 and waiting(wg, i) == ["kmsg/b1#1"]
    assert g.wake_now([frm("msg/b1", PEER_B)], [iso(W0)], NO_ASK) is False      # and b1 was not made due


def test_the_held_line_says_message_when_cc_copies_and_to_mail_are_held_together(channel, tmp_path):
    """pxx 4749c8: a mixed held set (a hop-held message addressed to the seat beside a cc copy) is "messages"; a
    mutant that said "cc message" when ANY row was a cc copy passed every test."""
    i = ident(tmp_path)
    rows = [{"token": "t%d" % n, "held_at": iso(W0), "routing": {"event": "message", "key": "msg/%d-pxx-aaaaaa" % n,
                                                                   "role": role, "from": "pxx"}}
            for n, role in enumerate(("to", "cc"))]
    bank = type("B", (), {"held_after": lambda self: rows})()
    line, named, keys = channel.held_for_notice(i, bank, now=W0 + 60)
    assert line.startswith("held: 2 messages banked") and " cc message" not in line
    only_cc = [dict(rw, routing=dict(rw["routing"], role="cc")) for rw in rows]
    bank_cc = type("B", (), {"held_after": lambda self: only_cc})()
    assert channel.held_for_notice(i, bank_cc, now=W0 + 60)[0].startswith("held: 2 cc messages banked")


# a reviewer 570cb8 (on 0713ea48), relayed by oxxxxxx a78f73.

@pytest.mark.parametrize("why", ["a future arrival stamp", "exempt mail in the batch"])
def test_a_state_file_deleted_on_a_cooldown_only_seat_is_noticed_at_the_next_pass(wg, channel, tmp_path, monkeypatch,
                                                                                   why):
    """a reviewer's witness: cooldown only (no hop limit), cap 45; a wait in progress; the state file deleted at
    20 s while the wall clock had stepped back; that pass answers "deliver" BEFORE it loads the state (a future
    stamp, or exempt mail in the batch), so the deletion was never noticed and no ready mark was saved; the push
    fails; a new session at 35 s counted the wait again from the stamp and delivered at 75 s."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False                # the wait is saved
    step = 30 if why == "a future arrival stamp" else 4
    w[0], m[0] = W0 + 20 - step, 1020.0
    Path(wg.state_path(i)).unlink()                                   # the reset by hand, by deletion
    g.begin_pass()
    batch, rx = [a], [iso(W0)]
    asks = NO_ASK
    if why != "a future arrival stamp":
        batch, rx = [a, frm("msg/q", PEER_B)], [iso(W0), iso(W0 + 15)]
        asks = lambda d: d.get("key") == "msg/q"                      # noqa: E731  (an ask addressed here: exempt)
    assert g.wake_now(batch, rx, asks) is True                       # due; the push then fails
    w[0], m[0] = W0 + 35 - step, 1035.0                               # a new session
    fresh = guards(wg, channel, i)
    fresh.begin_pass()
    assert fresh.wake_now([a], [iso(W0)], NO_ASK) is True            # still due (it was 75 s, or 49 s)


def test_a_second_reset_keeps_the_marks_of_what_is_still_waiting(wg, channel, tmp_path, monkeypatch):
    """a reviewer P3: the marks kept were the first twelve ids in sorted order, so stale ids could push out a
    message that is still waiting. What waits now comes first."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0)
    g._ready = {"kmsg/0%02d#1" % n for n in range(20)}                # stale marks of messages fetched since
    live = frm("msg/z", PEER_A)
    g.begin_pass()
    assert g.wake_now([live], [iso(W0)], NO_ASK) is False            # stale marks make nothing else due
    g._ready = {"kmsg/0%02d#1" % n for n in range(20)}
    g._waiting = {"kmsg/z#1"}
    box[0] = W0 + 5
    Path(i["log"] + ".channel.guards.reset").touch()
    g.begin_pass()
    assert "kmsg/z#1" in waiting(wg, i)


def test_a_batch_due_for_one_message_still_records_when_the_others_began_to_wait(wg, channel, tmp_path, monkeypatch):
    """a reviewer P3: a batch due at once (a reset mark, or a future stamp) answered before the wait records were
    saved, so a message beside it had no record; if the push failed and the due one left, the other's wait began
    again. Every waiting message is recorded first."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    clock(wg, monkeypatch, W0)
    a, b = frm("msg/a", PEER_A), frm("msg/b", PEER_B)
    assert g.wake_now([a, b], [iso(W0 + 2), iso(W0)], NO_ASK) is True     # a's stamp is in the future: due
    assert waiting(wg, i) == ["kmsg/a#1", "kmsg/b#1"]


# oxxxxxx 96ea73 (its Codex read of 0713ea48, both P2s refuter-confirmed) and the Codex P3s.

def test_a_second_reset_after_stale_marks_keeps_the_live_wait_in_a_new_session(wg, channel, tmp_path, monkeypatch):
    """Codex r8: marks of messages fetched since stayed in memory across passes that were not quiet; on a second
    reset with twelve of them the sorted cut dropped the live wait, and after a restart and a 4 s step it went at
    64 s on a 60 s cap. A mark now goes when its message leaves the batch, and what waits now is kept first."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    old = [frm("msg/0%02d" % n, PEER_B) for n in range(12)]
    g.begin_pass()
    assert g.wake_now(old, [iso(W0)] * 12, NO_ASK) is False           # twelve messages wait
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()                                                    # first reset: the twelve are due
    assert len(g._ready) == 12
    live = frm("msg/zz", PEER_A)                                      # the twelve were fetched; a new message
    w[0], m[0] = W0 + 10, 1010.0
    g.begin_pass()
    assert g.wake_now([live], [iso(W0 + 10)], NO_ASK) is False
    assert g._ready == set()                                          # the stale marks went
    w[0], m[0] = W0 + 16, 1020.0                                      # the wall clock steps back 4 s
    Path(i["log"] + ".channel.guards.reset").touch()
    g.begin_pass()                                                    # second reset; its push then fails
    assert "kmsg/zz#1" in waiting(wg, i)
    w[0], m[0] = W0 + 21, 1025.0                                      # a new session
    fresh = guards(wg, channel, i)
    fresh.begin_pass()
    assert fresh.wake_now([live], [iso(W0 + 10)], NO_ASK) is True


@pytest.mark.parametrize("step", [4, 10, 20])
def test_a_pass_that_cannot_reach_the_file_keeps_the_knowledge_that_it_was_there(wg, channel, tmp_path, monkeypatch,
                                                                                   step):
    """Codex r8: a pass with an access error set the loaded signature to None, which was all a later deletion was
    recognised by; the deletion then went unnoticed (cap 45 s: 49, 55, 65 s for steps of 4, 10, 20 s). Presence
    is kept apart and survives an unknown pass."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    path, real_open, real_lstat = wg.state_path(i), wg.os.open, wg.os.lstat

    def denied(real):
        def f(p, *x, **k):
            if str(p) == path:
                raise PermissionError(13, "Permission denied")
            return real(p, *x, **k)
        return f
    monkeypatch.setattr(wg.os, "open", denied(real_open))
    monkeypatch.setattr(wg.os, "lstat", denied(real_lstat))
    w[0], m[0] = W0 + 10, 1010.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                # unknown: delivered, nothing counted
    monkeypatch.setattr(wg.os, "open", real_open)
    monkeypatch.setattr(wg.os, "lstat", real_lstat)
    w[0], m[0] = W0 + 20 - step, 1020.0                               # the push failed; the file is deleted
    Path(path).unlink()
    g.begin_pass()                                                    # the deletion is recognised: a is due
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True
    fresh = guards(wg, channel, i)
    w[0], m[0] = W0 + 25 - step, 1025.0
    fresh.begin_pass()
    assert fresh.wake_now([a], [iso(W0)], NO_ASK) is True


def test_a_clock_step_with_an_unrelated_stale_wait_does_not_let_new_mail_skip_settle(wg, channel, tmp_path, monkeypatch):
    """Codex r8 P3: when the clocks disagreed, ANY saved wait made the batch due, so unrelated new mail skipped the
    settle window. Only a wait of this batch does."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    assert g.wake_now([frm("msg/old", PEER_A)], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 1, 1030.0                                       # clocks 29 s apart
    assert g.wake_now([frm("msg/old", PEER_A)], [iso(W0)], NO_ASK) is True   # the control: its own wait is due
    assert g.wake_now([frm("msg/new", PEER_B)], [iso(W0 + 1)], NO_ASK) is False   # msg/old has left: new mail waits


def test_a_failed_batch_that_was_not_deferred_is_not_promoted_by_a_reset(wg, channel, tmp_path, monkeypatch):
    """Codex r8 P3: a batch pushed at once (due at the cap) left wait records; its push failed; a reset then marked
    a message of it that had only just arrived as due, past the settle window. Only what was deferred is marked."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g, box = guards(wg, channel, i), clock(wg, monkeypatch, W0 + 100)
    old, new = frm("msg/old", PEER_A), frm("msg/new", PEER_B)
    assert g.wake_now([old, new], [iso(W0), iso(W0 + 99)], NO_ASK) is True     # old is past the cap: pushed
    Path(i["log"] + ".channel.guards.reset").touch()                  # the push failed; a reset
    box[0] = W0 + 101
    g.begin_pass()
    assert g.wake_now([new], [iso(W0 + 99)], NO_ASK) is False         # new was never deferred: it waits


def test_a_reset_over_an_unreadable_file_delivers_what_waits_until_a_push(wg, channel, tmp_path, monkeypatch):
    """Codex r8 P3: a marker on the first pass of this version replaced an unreadable file (an earlier version's)
    before anything was delivered, and the wait was counted again (45 s to 49 s). Until a push or a quiet pass,
    such a reset delivers what waits."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    Path(wg.state_path(i)).write_text(json.dumps({"v": 3, "gen": "ab", "anchor": [W0, 1000.0], "last_push_at": None,
                                                  "peers": [], "pushes": [], "defer": None}), encoding="utf-8")
    Path(i["log"] + ".channel.guards.reset").touch()
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 16, 1020.0)
    g.begin_pass()
    a = frm("msg/a", PEER_A)
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # the reset pass; its push fails
    w[0], m[0] = W0 + 41, 1045.0                                      # (inside the cap: a reviewer 258cf5 P3)
    fresh = guards(wg, channel, i)                                    # a restart keeps it (Codex r9 P3)
    fresh.begin_pass()
    assert fresh.wake_now([a], [iso(W0)], NO_ASK) is True
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # the retry
    g.record_push([a])
    w[0], m[0] = W0 + 47, 1051.0
    assert g.wake_now([frm("msg/b", PEER_B)], [iso(W0 + 47)], NO_ASK) is False     # after the push: as usual


# pxx aec616 (its verdict on 0713ea48), point 2, reproduced by pxx with save_state failing once.

@pytest.mark.parametrize("retry_batch", ["the same message", "with an ask addressed here"])
def test_marks_a_reset_by_deletion_could_not_save_are_saved_at_the_next_pass(wg, channel, tmp_path, monkeypatch,
                                                                              retry_batch):
    """cap 30; the wall clock 4 s back at 10 s; the state file deleted at 20 s and the one save of the marks fails
    (a full disk); the push fails; the retry pass saves them; a new session at 24 s delivers at once. Before: the
    marks lived only in memory, and the new session counted the wait again (34 s)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 6, 1010.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 16, 1020.0
    Path(wg.state_path(i)).unlink()
    real, fails = wg.save_state, [1, 1]                               # the reset's save and the pass's own both fail

    def full_disk(*x, **k):
        if fails:
            fails.pop()
            raise OSError(28, "No space left on device")
        return real(*x, **k)
    monkeypatch.setattr(wg, "save_state", full_disk)
    g.begin_pass()                                                    # the deletion is seen; the save fails
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # due from memory; the push fails
    w[0], m[0] = W0 + 17, 1021.0
    g.begin_pass()                                                    # the retry pass saves the marks
    if retry_batch == "with an ask addressed here":                   # this pass answers before it loads anything
        assert g.wake_now([a, frm("msg/q", PEER_B)], [iso(W0), iso(W0 + 17)], lambda d: d["key"] == "msg/q") is True
    else:
        assert g.wake_now([a], [iso(W0)], NO_ASK) is True
    assert "kmsg/a#1" in waiting(wg, i)
    w[0], m[0] = W0 + 20, 1024.0                                      # a new session
    fresh = guards(wg, channel, i)
    fresh.begin_pass()
    assert fresh.wake_now([a], [iso(W0)], NO_ASK) is True


# pxx 6f8ede (its verdict on 79e989f9): a message that waited its full cap, came due, and whose push failed lost its
# deferred mark, so a reset in the retry sleep with a wall-clock step counted its wait again (70 s on a 30 s cap).

@pytest.mark.parametrize("cooldown", ["settle window only", "with a running cooldown"])
def test_a_message_due_at_its_cap_whose_push_failed_is_still_marked_by_a_reset(wg, channel, tmp_path, monkeypatch,
                                                                                cooldown):
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    if cooldown == "with a running cooldown":
        g.record_push([frm("msg/p", PEER_B)])
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False                # deferred
    w[0], m[0] = W0 + 30, 1030.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # the cap
    if cooldown == "with a running cooldown":
        assert g.cooldown_hold([a], [iso(W0)], NO_ASK) is False       # the cap of the cooldown too; the push fails
    Path(i["log"] + ".channel.guards.reset").touch()                  # a reset by hand during the retry sleep
    w[0], m[0] = W0 + 60 - 40, 1060.0                                 # the retry pass; the wall clock 40 s back
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # due at the retry, as with no reset


# Reads of 79e989f9: a reviewer 258cf5 (P2-2 and two P3s) and oxxxxxx's Codex read 28247e (three P2s, four P3s).

def test_a_new_session_whose_first_pass_is_already_due_still_has_its_wait_marked_by_a_reset(wg, channel, tmp_path,
                                                                                              monkeypatch):
    """a reviewer 258cf5 P2-2: a new session counted before it took the saved records as deferred, so a reset after
    a failed push found nothing (cap 45, a 50 s step and a restart at 20 s, the marker, the retry at 50 s: 95 s)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 20 - 50, 1020.0                                 # a restart; the wall clock 50 s back
    h = guards(wg, channel, i)
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True                 # the clocks disagree: due; the push fails
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 50 - 50, 1050.0
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True                 # the retry: a reset mark, due


def test_a_mark_inherited_from_a_previous_session_survives_a_second_reset(wg, channel, tmp_path, monkeypatch):
    """Codex r9 P2 (:571): marked at 5 s, the push failed; a new session tried at 9 s and failed; a second reset at
    39 s after a 4 s step dropped the mark (64 s on a 60 s cap, against 39 s)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # marked; the push fails
    w[0], m[0] = W0 + 9, 1009.0
    h = guards(wg, channel, i)                                        # a new session
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True                 # the saved mark; the push fails again
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 39 - 4, 1039.0
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True


def test_a_reset_whose_signature_read_is_denied_still_knows_it_wrote_the_file(wg, channel, tmp_path, monkeypatch):
    """Codex r9 P2 (:627): the read of the new file's signature after the reset's write was denied, so the guards
    forgot the file was there; exempt mail answered without loading, and a later deletion was missed (49 s on 45)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a, q = frm("msg/a", PEER_A), frm("msg/q", PEER_B)
    asks = lambda d: d["key"] == "msg/q"                               # noqa: E731
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    real = wg.signature
    monkeypatch.setattr(wg, "signature", lambda p: None)               # access denied, after the write
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 10, 1010.0
    g.begin_pass()
    monkeypatch.setattr(wg, "signature", real)
    assert g.wake_now([a, q], [iso(W0), iso(W0 + 10)], asks) is True  # exempt: no load; the push fails
    Path(wg.state_path(i)).unlink()                                   # a reset by deletion
    w[0], m[0] = W0 + 16, 1020.0
    g.begin_pass()                                                    # recognised: a's mark is saved
    assert "kmsg/a#1" in waiting(wg, i)
    w[0], m[0] = W0 + 21, 1025.0
    fresh = guards(wg, channel, i)
    fresh.begin_pass()
    assert fresh.wake_now([a], [iso(W0)], NO_ASK) is True


def test_the_retry_of_unsaved_marks_never_replaces_a_file_that_is_there(wg, channel, tmp_path, monkeypatch):
    """Codex r9 P2 (:589): the retry checked for a file and then replaced whatever was there by then (a restored
    state lost its generation and last push), and with the file already there it gave the marks up (49 s on 45 s
    after a restart). It now creates the file only if none is there, and otherwise writes the marks into it."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a, q = frm("msg/a", PEER_A), frm("msg/q", PEER_B)
    asks = lambda d: d["key"] == "msg/q"                               # noqa: E731
    g.begin_pass()
    g.record_push([frm("msg/p", PEER_B)])
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    path = Path(wg.state_path(i))
    kept, before = path.read_bytes(), state_of(wg, i)
    fails = [1, 1]                                                    # the reset's save, then the retry's create

    def full_disk(real):
        def f(*x, **k):
            if fails:
                fails.pop()
                raise OSError(28, "No space left on device")
            return real(*x, **k)
        return f
    monkeypatch.setattr(wg, "save_state", full_disk(wg.save_state))
    monkeypatch.setattr(wg, "create_state", full_disk(wg.create_state))
    path.unlink()
    w[0], m[0] = W0 + 16, 1020.0
    g.begin_pass()                                                    # deletion seen; the marks are not saved
    assert g.wake_now([a, q], [iso(W0), iso(W0 + 16)], asks) is True  # nor here (exempt); the push fails
    assert g._unsaved and not path.exists()
    path.write_bytes(kept)                                            # the file is restored by hand
    w[0], m[0] = W0 + 17, 1021.0
    g.begin_pass()
    assert g.wake_now([a, q], [iso(W0), iso(W0 + 17)], asks) is True  # exempt; the push fails
    after = state_of(wg, i)
    assert (after["gen"], after["last_push_at"]) == (before["gen"], before["last_push_at"])
    assert [rec for rec in after["defer"] if rec[0] == "kmsg/a#1"][0][2] >= wg.DEFER_MAX_S
    w[0], m[0] = W0 + 21, 1025.0
    fresh = guards(wg, channel, i)                                    # a restart
    fresh.begin_pass()
    assert fresh.wake_now([a], [iso(W0)], NO_ASK) is True


def _unsaved_marks(wg, channel, tmp_path, monkeypatch, msgs):
    """A guard whose reset by deletion could not save the marks of msgs (all deferred at W0)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    g.begin_pass()
    assert g.wake_now(msgs, [iso(W0)] * len(msgs), NO_ASK) is False
    real, fails = wg.save_state, [1]

    def full_disk(*x, **k):
        if fails:
            fails.pop()
            raise OSError(28, "No space left on device")
        return real(*x, **k)
    monkeypatch.setattr(wg, "save_state", full_disk)
    Path(wg.state_path(i)).unlink()
    w[0], m[0] = W0 + 16, 1020.0
    g.begin_pass()
    assert g._unsaved and not Path(wg.state_path(i)).exists()
    return i, g, w, m


def test_the_retry_writes_marks_only_for_messages_still_collected(wg, channel, tmp_path, monkeypatch):
    """Codex r9 P3 (:546): the retry ran at the start of the pass, before collection, and saved a mark for a
    message fetched since."""
    a, b, q = frm("msg/a", PEER_A), frm("msg/b", PEER_A), frm("msg/q", PEER_B)
    i, g, w, m = _unsaved_marks(wg, channel, tmp_path, monkeypatch, [a, b])
    w[0], m[0] = W0 + 17, 1021.0
    g.begin_pass()                                                    # b was fetched meanwhile
    assert g.wake_now([a, q], [iso(W0), iso(W0 + 17)], lambda d: d["key"] == "msg/q") is True
    assert waiting(wg, i) == ["kmsg/a#1"]


def test_a_push_whose_record_cannot_be_written_keeps_the_marks_owed(wg, channel, tmp_path, monkeypatch):
    """Codex r9 P3: a successful push cleared the retry flag even when its own write failed, and the mark of a
    message the push did not carry was lost."""
    a, b, q = frm("msg/a", PEER_A), frm("msg/b", PEER_A), frm("msg/q", PEER_B)
    i, g, w, m = _unsaved_marks(wg, channel, tmp_path, monkeypatch, [a, b])
    monkeypatch.setattr(wg, "save_state", lambda *x, **k: (_ for _ in ()).throw(OSError(28, "No space left")))
    with pytest.raises(OSError):
        g.record_push([a])                                            # a went; the record is not written
    assert g._unsaved and g._ready == {"kmsg/b#1"}
    monkeypatch.undo()
    w, m = two_clocks(wg, monkeypatch, W0 + 17, 1021.0)
    g.begin_pass()
    assert g.wake_now([b, q], [iso(W0), iso(W0 + 17)], lambda d: d["key"] == "msg/q") is True
    assert waiting(wg, i) == ["kmsg/b#1"]


def test_a_quiet_pass_owes_no_marks(wg, channel, tmp_path, monkeypatch):
    """a reviewer 258cf5 P3: note_held cleared the marks but not the flag that they are owed."""
    i, g, w, m = _unsaved_marks(wg, channel, tmp_path, monkeypatch, [frm("msg/a", PEER_A)])
    g.note_held([])
    assert not g._unsaved


def test_a_batch_pushed_at_once_by_the_channel_is_not_marked_by_a_reset(wg, channel, tmp_path, monkeypatch):
    """Codex r9 P3 (:755): wake_now's "not due" was taken for a deferral even when the channel then pushed the
    batch anyway (a batch the bank cut short): after a failed push a reset marked it due, past the settle window.
    The channel says so (note_attempt); what was deferred in an earlier pass stays marked."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    x, a = frm("msg/x", PEER_A), frm("msg/a", PEER_B)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False                # a: deferred (the settle window held it)
    w[0], m[0] = W0 + 1, 1001.0
    g.begin_pass()
    assert g.wake_now([a, x], [iso(W0), iso(W0 + 1)], NO_ASK) is False
    g.note_attempt()                                                  # pushed at once; the push fails
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 2, 1002.0
    g.begin_pass()
    assert g._ready == {"kmsg/a#1"}                                   # a was deferred before; x never was
    assert g.wake_now([x], [iso(W0 + 1)], NO_ASK) is False            # (a fetched) x waits as usual


def test_channel_tells_the_guards_before_it_pushes(channel, rig, monkeypatch):
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 60
    clocked(channel, monkeypatch, r, None)
    loop_clock(channel, monkeypatch, r)
    order = []
    real = channel.wake_guards.Guards.note_attempt
    monkeypatch.setattr(channel.wake_guards.Guards, "note_attempt", lambda self: order.append("attempt") or real(self))
    real_push = channel.push

    def push(content, **meta):
        if meta.get("kind") in ("message", "batch"):
            order.append("push")
        return real_push(content, **meta)
    monkeypatch.setattr(channel, "push", push)
    run(channel, r, {1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0]))}, stop_after=4)
    assert delivered(r) == ["msg/a"]
    assert order[:2] == ["attempt", "push"], order                    # BEFORE the push (Claude r10 P3)


def test_a_record_written_while_its_batch_was_due_is_not_promoted_in_a_new_session(wg, channel, tmp_path, monkeypatch):
    """pxx 74e042 C3: a message 31 s old and a new B first seen together (cap 30 s): due, both recorded, the push
    fails; the old one is fetched; a restart and a marker at 1 s made B due at once. B was never deferred."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    old, b = frm("msg/old", PEER_A), frm("msg/b", PEER_B)
    g.begin_pass()
    assert g.wake_now([old, b], [iso(W0 - 31), iso(W0)], NO_ASK) is True        # the push fails
    assert "kmsg/b#1" in waiting(wg, i)                               # its record is kept (a reviewer 570cb8 P3)
    w[0], m[0] = W0 + 1, 1001.0
    Path(i["log"] + ".channel.guards.reset").touch()
    h = guards(wg, channel, i)                                        # a restart
    h.begin_pass()
    assert h.wake_now([b], [iso(W0)], NO_ASK) is False                # b waits as usual


@pytest.mark.parametrize("how", ["no reset", "marker", "deletion"])
def test_channel_a_push_at_the_cap_that_fails_then_a_reset_delivers_at_the_retry(channel, rig, monkeypatch, how):
    """oxxxxxx's Claude read of 79e989f9 (probe p1) through the real loop: cooldown 600, cap 45, settle 60, the wall
    clock back at 10 s by more than the retry sleep (pxx 6f8ede: the extra wait appears once the step is longer than
    the time from the cap to the retry pass); the push at the cap fails; a reset (marker or deletion) during the
    retry sleep. It went later than the same schedule with no reset."""
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 600
    r.i["wake_max_defer_s"] = 45
    clocked(channel, monkeypatch, r, 60)
    skew = [0]
    skewed_loop(channel, monkeypatch, r, skew)
    real, pushes, fail = channel.push, [], {"armed": True, "n": 0}
    gpath = Path(r.i["log"] + ".channel.guards.json")

    def push(content, **meta):
        if meta.get("kind") in ("message", "batch") and fail["armed"]:
            fail["armed"], fail["n"] = False, fail["n"] + 1
            if how == "marker":
                Path(r.i["log"] + ".channel.guards.reset").touch()
            elif how == "deletion":
                gpath.unlink()
            skew[0] = channel.RETRY_S + 10                             # the wall clock steps back in the retry sleep
            raise OSError("pipe closed")
        if meta.get("kind") in ("message", "batch"):
            pushes.append(int(round(r.clock[0] - W0)))
        return real(content, **meta)
    monkeypatch.setattr(channel, "push", push)
    loop_seconds(channel, r, {1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0]))}, stop_at=150)
    assert fail["n"] == 1 and delivered(r) == ["msg/a"]
    # Arrival at 1 s, the cap at 46 s (that push fails), the retry RETRY_S later: as with no reset (Codex r10 P3:
    # each variant asserts its own bound, none leans on another's run).
    assert pushes and pushes[0] <= 1 + 45 + channel.RETRY_S + 1, pushes


def test_deleting_an_unreadable_state_file_delivers_what_waits_like_the_marker(wg, channel, tmp_path, monkeypatch):
    """oxxxxxx's Claude read of 79e989f9, P3: deleting an UNREADABLE file (an earlier version's) did not set what the
    marker path sets, so the wait was counted again from the stamp."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    path = Path(wg.state_path(i))
    path.write_text(json.dumps({"v": 3, "gen": "ab", "anchor": [W0, 1000.0], "last_push_at": None, "peers": [],
                                "pushes": [], "defer": None}), encoding="utf-8")
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 10, 1010.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # unreadable: delivered; the push fails
    path.unlink()
    w[0], m[0] = W0 + 20, 1020.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True
    w[0], m[0] = W0 + 21, 1021.0
    fresh = guards(wg, channel, i)                                    # and after a restart
    fresh.begin_pass()
    assert fresh.wake_now([a], [iso(W0)], NO_ASK) is True
    assert fresh.wake_now([frm("msg/b", PEER_B)], [iso(W0 + 21)], NO_ASK) is False   # mail after it waits as usual


def test_a_reset_that_is_a_new_sessions_first_pass_marks_what_the_old_session_deferred(wg, channel, tmp_path,
                                                                                       monkeypatch):
    """oxxxxxx's Claude read of 79e989f9 (probe p9): _reset must take the deferrals from the file it replaces when
    this process has counted nothing yet."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False                # deferred
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    h = guards(wg, channel, i)                                        # a restart; the marker is its first pass
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True


def test_marks_the_retry_could_not_create_are_written_as_marks_by_the_counting_pass(wg, channel, tmp_path,
                                                                                    monkeypatch):
    """oxxxxxx's Claude read of 79e989f9 (probe p8): when the reset's save and the retry's create both fail, the
    counting pass that writes the file must write the marked message's record AS A MARK, or a restart counts its
    wait again from the stamp."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    fails = {"save_state": [1], "create_state": [1]}

    def once(name, real):
        def f(*x, **k):
            if fails[name]:
                fails[name].pop()
                raise OSError(28, "No space left on device")
            return real(*x, **k)
        return f
    for name in fails:
        monkeypatch.setattr(wg, name, once(name, getattr(wg, name)))
    Path(wg.state_path(i)).unlink()
    w[0], m[0] = W0 + 16, 1020.0                                      # 4 s back
    g.begin_pass()                                                    # the reset's save fails
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # the create fails; the pass's own save works
    assert [rec[2] for rec in state_of(wg, i)["defer"]] == [wg.DEFER_MAX_S]
    w[0], m[0] = W0 + 20, 1024.0
    fresh = guards(wg, channel, i)                                    # a restart
    fresh.begin_pass()
    assert fresh.wake_now([a], [iso(W0)], NO_ASK) is True



# The reads of 7905b591: pxx fc69e7, a reviewer 2845ed, oxxxxxx's Codex read (ffb746).

V3 = {"v": 3, "gen": "ab", "anchor": [W0, 1000.0], "last_push_at": None, "peers": [], "pushes": [], "defer": None}


def test_mail_after_a_reset_over_an_unreadable_file_waits_even_when_the_clock_steps_back(wg, channel, tmp_path,
                                                                                         monkeypatch):
    """pxx fc69e7 1 (early): the reset over an unreadable file saved a wall-clock time, and a message that arrived
    AFTER it but carried an earlier stamp (the wall clock 10 s back) was delivered at once, past the settle window.
    Now the reset marks the ids of the batch its own pass collected; later mail is not among them."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    Path(wg.state_path(i)).write_text(json.dumps(V3), encoding="utf-8")
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 10, 1010.0)
    a, b = frm("msg/a", PEER_A), frm("msg/b", PEER_B)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # unreadable: delivered; the push fails
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 20, 1020.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # the reset pass: a is marked; the push fails
    w[0], m[0] = W0 + 21 - 10, 1031.0                                 # a was fetched; the wall clock 10 s back; b
    g.begin_pass()
    assert g.wake_now([b], [iso(W0 + 11)], NO_ASK) is False           # b waits as usual


def test_what_a_reset_over_an_unreadable_file_found_stays_due_in_a_new_session(wg, channel, tmp_path, monkeypatch):
    """pxx fc69e7 1 (late): with the wall clock 30 s back at that reset, a message that had arrived before it
    carried a LATER stamp than the saved reset time, so a new session counted its wait again (T65 on a 45 s cap)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    Path(wg.state_path(i)).write_text(json.dumps(V3), encoding="utf-8")
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 10, 1010.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # unreadable; the push fails
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 20 - 30, 1020.0                                 # the wall clock 30 s back at the reset
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # the push fails again
    w[0], m[0] = W0 + 60 - 30, 1060.0                                 # a restart
    h = guards(wg, channel, i)
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True


def test_a_new_session_that_cannot_read_the_file_still_sees_its_deletion(wg, channel, tmp_path, monkeypatch):
    """pxx fc69e7 2, a reviewer 2845ed P2-3: a new session whose first sight of the file was an access error
    (EACCES) never counted it as there, so its deletion was no reset (T34 on a 30 s cap, against T21)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    path, real_open = wg.state_path(i), wg.os.open

    def denied(p, *x, **k):
        if str(p) == path:
            raise PermissionError(13, "Permission denied")
        return real_open(p, *x, **k)
    monkeypatch.setattr(wg.os, "open", denied)
    w[0], m[0] = W0 + 15 - 4, 1015.0                                  # a new session; the wall clock 4 s back
    h = guards(wg, channel, i)
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True                 # unreadable: delivered; the push fails
    monkeypatch.setattr(wg.os, "open", real_open)
    Path(path).unlink()
    w[0], m[0] = W0 + 20 - 4, 1020.0
    h.begin_pass()                                                    # the deletion is a reset
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True                 # the push fails
    w[0], m[0] = W0 + 21 - 4, 1021.0
    k = guards(wg, channel, i)                                        # a restart
    k.begin_pass()
    assert k.wake_now([a], [iso(W0)], NO_ASK) is True


def test_what_is_owed_after_deleting_an_unreadable_file_survives_a_failed_save(wg, channel, tmp_path, monkeypatch):
    """pxx fc69e7 3, a reviewer 2845ed P2-1, Codex r10 :655: a malformed file, deleted; the first save fails (a
    full disk). The recover time was dropped because no keyed mark was owed, and a restart counted the wait again
    (T34 on a 30 s cap, against T22)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    path = Path(wg.state_path(i))
    path.write_text("not json", encoding="utf-8")
    w[0], m[0] = W0 + 15 - 4, 1015.0                                  # a new session; the wall clock 4 s back
    h = guards(wg, channel, i)
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True                 # malformed: delivered; the push fails
    path.unlink()
    fails = [1]

    def full_disk(real):
        def f(*x, **k):
            if fails:
                fails.pop()
                raise OSError(28, "No space left on device")
            return real(*x, **k)
        return f
    monkeypatch.setattr(wg, "save_state", full_disk(wg.save_state))
    monkeypatch.setattr(wg, "create_state", full_disk(wg.create_state))
    w[0], m[0] = W0 + 20 - 4, 1020.0
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True                 # the first write fails; the push fails
    assert "kmsg/a#1" in waiting(wg, i)                               # but the mark is on disk
    w[0], m[0] = W0 + 21 - 4, 1021.0
    k = guards(wg, channel, i)                                        # a restart
    k.begin_pass()
    assert k.wake_now([a], [iso(W0)], NO_ASK) is True


def test_a_batch_pushed_at_once_leaves_no_deferral_on_disk(wg, channel, tmp_path, monkeypatch):
    """pxx fc69e7 4, Codex r10 :861: twelve new messages, not due, pushed at once (the bank cut the batch); the push
    fails, eleven are fetched, a restart and a marker: the twelfth was promoted from the saved held list."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=60)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    msgs = [frm("msg/b%02d" % n, PEER_B) for n in range(12)]
    g.begin_pass()
    assert g.wake_now(msgs, [iso(W0)] * 12, NO_ASK) is False
    g.note_attempt()                                                  # pushed at once; the push fails
    assert state_of(wg, i)["held"] == []
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 1, 1001.0
    h = guards(wg, channel, i)                                        # a restart; eleven were fetched
    h.begin_pass()
    assert h.wake_now([msgs[11]], [iso(W0)], NO_ASK) is False         # the twelfth waits as usual


def test_a_cut_batch_keeps_the_mark_of_mail_queued_behind_it(wg, channel, tmp_path, monkeypatch):
    """Codex r10 :804 (variant 1): a cut batch pruned the reset mark of a message that was still queued behind it
    (+49 s on a 45 s cap with a 4 s step, against +21 s)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    others = [frm("msg/q%02d" % n, PEER_B) for n in range(3)]
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()                                                    # a is marked
    w[0], m[0] = W0 + 6, 1006.0
    g.begin_pass()
    assert g.wake_now(others, [iso(W0 + 6)] * 3, NO_ASK, cut=True) is True       # a is queued behind the cut
    g.record_push(others)
    w[0], m[0] = W0 + 9 - 4, 1009.0                                   # the wall clock 4 s back
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True


def test_an_exempt_push_in_a_new_session_keeps_the_saved_marks(wg, channel, tmp_path, monkeypatch):
    """Codex r10 :804 (variant 2): a restarted session answered an exempt batch without loading, and its push
    record overwrote the saved mark of a message still waiting."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a, q = frm("msg/a", PEER_A), frm("msg/q", PEER_B)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # marked and saved; the push fails
    w[0], m[0] = W0 + 9, 1009.0
    h = guards(wg, channel, i)                                        # a restart
    h.begin_pass()
    assert h.wake_now([q], [iso(W0 + 9)], lambda d: d["key"] == "msg/q") is True
    h.record_push([q])
    assert "kmsg/a#1" in waiting(wg, i)
    w[0], m[0] = W0 + 12 - 4, 1012.0
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True


def test_reconciling_marks_drops_the_record_of_mail_already_pushed(wg, channel, tmp_path, monkeypatch):
    """Codex r10 P3 (:687): writing owed marks into a file that is there kept a mark for a message this process had
    already pushed."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()                                                    # the file holds a's mark
    assert waiting(wg, i) == ["kmsg/a#1"]
    g._ready, g._pushed = {"kmsg/b#1"}, {"kmsg/a#1"}                  # a went (its record could not be written)
    g._reconcile_marks()
    assert waiting(wg, i) == ["kmsg/b#1"]


def test_a_good_write_clears_the_note_that_the_file_was_unreadable(wg, channel, tmp_path, monkeypatch):
    """a reviewer 2845ed P3, Codex r10 :561: after an unreadable file was replaced by a good one, its later
    deletion was still taken for the deletion of an unreadable file, and new mail skipped the settle window."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    path = Path(wg.state_path(i))
    path.write_text(json.dumps(V3), encoding="utf-8")
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 10, 1010.0)
    a, c = frm("msg/a", PEER_A), frm("msg/c", PEER_B)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True
    g.record_push([a])                                                # the push went: a good file is written
    path.unlink()
    w[0], m[0] = W0 + 12, 1012.0
    g.begin_pass()
    assert g.wake_now([c], [iso(W0 + 11)], NO_ASK) is False           # c arrived after the deletion: it waits


def test_a_state_file_an_earlier_build_of_this_change_wrote_is_read_once_as_unknown(wg, tmp_path):
    """Codex r10 P3, pxx INFO: 0713ea48 and 79e989f9 wrote version 4 too, without the deferral list, so the README's
    upgrade sentence was wrong for their files. The version is 5 now."""
    p = tmp_path / "g.json"
    p.write_text(json.dumps({"v": 4, "gen": "ab", "anchor": [W0, 1000.0], "last_push_at": None, "peers": [],
                             "pushes": [], "defer": None, "last_reason": None}), encoding="utf-8")
    assert wg.load_state(str(p))[1] is False



# oxxxxxx's Claude read of 7905b591 (42c6f1).

@pytest.mark.parametrize("how", ["marker", "deletion"])
def test_a_reset_keeps_the_count_of_a_message_in_flight_that_was_never_deferred(wg, channel, tmp_path, monkeypatch,
                                                                                 how):
    """Claude r10 P2: a message first seen in a pass that was already due (here a stamp in the future after a 4 s
    step) is in no deferral list; its push failed and a reset in the retry sleep dropped its wait record, so its
    wait was counted again from its stamp (49 s after arrival on a 45 s cap). A reset now keeps every wait record
    with the time it has waited, re-based to the new anchor."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 4 - 4, 1004.0)            # real 4 s; the wall clock 4 s back
    a = frm("msg/a", PEER_A)                                          # it arrived at real 3 s
    g.begin_pass()
    assert g.wake_now([a], [iso(W0 + 3)], NO_ASK) is True             # a future stamp: due; the push fails
    if how == "marker":
        Path(i["log"] + ".channel.guards.reset").touch()
    else:
        Path(wg.state_path(i)).unlink()                               # (this process wrote it last: no reread)
    w[0], m[0] = W0 + 10 - 4, 1010.0
    g.begin_pass()                                                    # the reset in the retry sleep
    w[0], m[0] = W0 + 49 - 4, 1049.0                                  # 45 s since it was first seen
    g.begin_pass()
    assert g.wake_now([a], [iso(W0 + 3)], NO_ASK) is True


def test_a_reset_in_a_new_session_keeps_the_count_of_a_record_written_while_due(wg, channel, tmp_path, monkeypatch):
    """Claude r10 P2, the new-session shape (pxx's C3 plus a 4 s step): B rode with a companion at its cap, the push
    failed, the companion was fetched, a restart and a marker: B's wait was counted again from its stamp (34 s on
    a 30 s cap, against 30 s without the marker)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    old, b = frm("msg/old", PEER_A), frm("msg/b", PEER_B)
    g.begin_pass()
    assert g.wake_now([old, b], [iso(W0 - 31), iso(W0)], NO_ASK) is True        # due for old; the push fails
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5 - 4, 1005.0                                   # a restart; the wall clock 4 s back
    h = guards(wg, channel, i)
    h.begin_pass()
    assert h.wake_now([b], [iso(W0)], NO_ASK) is False                # b is not promoted (pxx C3)
    w[0], m[0] = W0 + 30 - 4, 1030.0                                  # 30 s since b was first seen
    h.begin_pass()
    assert h.wake_now([b], [iso(W0)], NO_ASK) is True


def test_an_exclusive_create_that_fails_while_writing_leaves_no_file(wg, tmp_path, monkeypatch):
    """Claude r10 P3: where hard links are refused, create_state writes with an exclusive create; a write that then
    failed (a full disk) left an empty file, read as unknown until a push replaced it."""
    path = str(tmp_path / "g.json")
    monkeypatch.setattr(wg.os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError(1, "links refused")))
    real, calls = wg.os.fsync, []

    def fsync(fd):
        calls.append(fd)
        if len(calls) == 2:                                           # the second: the exclusive file's own
            raise OSError(28, "No space left on device")
        return real(fd)
    monkeypatch.setattr(wg.os, "fsync", fsync)
    with pytest.raises(OSError):
        wg.create_state(path, wg._fresh())
    assert not Path(path).exists()



def test_a_wait_that_cannot_be_rebased_at_a_reset_is_marked_due(wg, channel, tmp_path, monkeypatch):
    """Claude r10 P2: when the old clocks disagree at the reset (a 10 s step), a wait record cannot be re-based,
    so it is marked due instead of being dropped."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=30)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    old, a = frm("msg/old", PEER_A), frm("msg/a", PEER_B)
    g.begin_pass()
    assert g.wake_now([old, a], [iso(W0 - 31), iso(W0)], NO_ASK) is True        # due for old; the push fails
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0, 1010.0                                           # 10 s on, the wall clock 10 s back
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # old was fetched; a is due


def test_a_reset_pass_whose_collection_failed_marks_the_next_batch(wg, channel, tmp_path, monkeypatch):
    """pxx c2f93a: a reset over an unreadable file whose own pass collected nothing (Bank.collect raised) left
    nothing marked, and the wait was counted again from its stamp at the next pass."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    Path(wg.state_path(i)).write_text(json.dumps(V3), encoding="utf-8")
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 10, 1010.0)
    a = frm("msg/a", PEER_A)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # unreadable; the push fails
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 20 - 4, 1020.0
    g.begin_pass()                                                    # the reset; collection then raises
    w[0], m[0] = W0 + 21 - 4, 1021.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True
    assert "kmsg/a#1" in waiting(wg, i)


def test_a_quiet_pass_after_a_reset_over_an_unreadable_file_leaves_later_mail_alone(wg, channel, tmp_path,
                                                                                     monkeypatch):
    """The other side of pxx c2f93a: a reset pass that collected nothing because nothing was there is a quiet pass,
    and mail that arrives after it waits as usual."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    Path(wg.state_path(i)).write_text(json.dumps(V3), encoding="utf-8")
    Path(i["log"] + ".channel.guards.reset").touch()
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    g.begin_pass()
    g.note_held([])                                                   # the reset pass was quiet
    w[0], m[0] = W0 + 2, 1002.0
    g.begin_pass()
    assert g.wake_now([frm("msg/b", PEER_B)], [iso(W0 + 1)], NO_ASK) is False



# r12 (oxxxxxx d9c7a5): the cut-batch and recovery points that happen without any fault, from the r11 reads
# (a reviewer ca3e32, Codex and Claude r11 in the r12 pack).

def test_a_marked_message_behind_a_cut_batch_keeps_its_mark_across_a_restart(wg, channel, tmp_path, monkeypatch):
    """Claude r11 probe cut-unsaved / Codex r11 :923: a's mark is owed (its reset's save failed); a cut batch of three
    others is counted (a queued behind it); its push fails; a restart; the batch goes; the wall clock 4 s back.
    The cut pass's write replaced every record with the batch's own, so the new session counted a from its stamp
    (49 s on a 45 s cap). Now the cut pass keeps what is behind it, a's mark included."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    others = [frm("msg/q%02d" % n, PEER_B) for n in range(3)]
    orx = [iso(W0 + 1)] * 3
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    real, fails = wg.save_state, [1]

    def full(*x, **k):
        if fails:
            fails.pop()
            raise OSError(28, "No space left on device")
        return real(*x, **k)
    monkeypatch.setattr(wg, "save_state", full)
    Path(wg.state_path(i)).unlink()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()                                                    # the reset's save fails: a's mark is owed
    w[0], m[0] = W0 + 6, 1006.0
    g.begin_pass()
    g.wake_now(others, orx, NO_ASK, cut=True)
    g.note_attempt()                                                  # the cut push fails
    assert "kmsg/a#1" in waiting(wg, i)
    h = guards(wg, channel, i)                                        # a restart
    w[0], m[0] = W0 + 7 - 4, 1007.0
    h.begin_pass()
    h.wake_now(others, orx, NO_ASK, cut=True)
    h.note_attempt()
    h.record_push(others)
    w[0], m[0] = W0 + 9 - 4, 1009.0
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True


def test_a_cut_batch_keeps_the_wait_of_an_ordinary_message_behind_it(wg, channel, tmp_path, monkeypatch):
    """Codex r11 P2 2: no reset and no restart. front (stamp 46 s old) and tail (new) are counted together and the
    push fails; next pass only front fits (a cut); it goes; the wall clock 4 s back: tail lost the time it had
    waited and went at 49 s on a 45 s cap. Now its record is carried through the partial push."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    front, tail = frm("msg/front", PEER_A), frm("msg/tail", PEER_B)
    g.begin_pass()
    assert g.wake_now([front, tail], [iso(W0 - 46), iso(W0)], NO_ASK) is True    # the push fails
    w[0], m[0] = W0 + 6, 1006.0
    g.begin_pass()
    assert g.wake_now([front], [iso(W0 - 46)], NO_ASK, cut=True) is True
    g.note_attempt()
    g.record_push([front])
    due = None
    for t in range(8, 60):
        w[0], m[0] = W0 + t - 4, 1000.0 + t
        g.begin_pass()
        if g.wake_now([tail], [iso(W0)], NO_ASK):
            due = t
            break
    assert due == 45


def test_a_reset_carried_out_during_a_push_owes_the_next_batch_nothing(wg, channel, tmp_path, monkeypatch):
    """a reviewer ca3e32 P2-3, Claude r11 P3: a marker made while a push is in flight is carried out by that push's
    load over an unreadable file; the recover flag stayed set and the NEXT batch, mail that came after, skipped
    both windows."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    Path(wg.state_path(i)).write_text(json.dumps(V3), encoding="utf-8")
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 10, 1010.0)
    a, b = frm("msg/a", PEER_A), frm("msg/b", PEER_B)
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True
    g.note_attempt()
    Path(i["log"] + ".channel.guards.reset").touch()
    g.record_push([a])
    w[0], m[0] = W0 + 12, 1012.0
    g.begin_pass()
    assert g.wake_now([b], [iso(W0 + 11)], NO_ASK) is False


def test_owed_marks_are_saved_when_an_arrival_time_cannot_be_read(wg, channel, tmp_path, monkeypatch):
    """a reviewer ca3e32 P2-2: the retry of owed marks was skipped when the batch held a line with no arrival time
    (an edit), so a restart counted the wait again (49 s on 45 s)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    Path(wg.state_path(i)).write_text(json.dumps(V3), encoding="utf-8")
    Path(i["log"] + ".channel.guards.reset").touch()
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 10, 1010.0)
    a = frm("msg/a", PEER_A)
    edit = {"event": "edit", "key": "msg/e", "version": 2}
    g.begin_pass()                                                    # the reset over the unreadable file
    assert g.wake_now([a, edit], [iso(W0), None], NO_ASK) is True     # the push fails
    assert "kmsg/a#1" in waiting(wg, i)
    w[0], m[0] = W0 + 20 - 4, 1020.0
    h = guards(wg, channel, i)                                        # a restart
    h.begin_pass()
    assert h.wake_now([a], [iso(W0)], NO_ASK) is True


def test_a_reset_over_an_unreadable_file_whose_first_batch_is_cut_marks_the_mail_behind(wg, channel, tmp_path,
                                                                                         monkeypatch):
    """a reviewer ca3e32 P3, Claude r11 P3 (recover-cut): the flag was spent on a cut batch, and a, which arrived
    before the reset but was queued behind it, was counted from its stamp."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    Path(wg.state_path(i)).write_text(json.dumps(V3), encoding="utf-8")
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 1, 1001.0)
    a = frm("msg/a", PEER_A)
    others = [frm("msg/q%02d" % n, PEER_B) for n in range(3)]
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()
    g.wake_now(others, [iso(W0)] * 3, NO_ASK, cut=True)
    g.note_attempt()
    g.record_push(others)
    w[0], m[0] = W0 + 6 - 4, 1006.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0 + 1)], NO_ASK) is True


def _session_end(r):
    """End the channel session: close every fd it opened (its lock with them), so a new tail() takes over."""
    import os
    for fd in list(r.session_fds):
        try:
            os.close(fd)
        except OSError:
            pass
    r.session_fds.clear()


@pytest.mark.parametrize("variant", ["none", "reset-ok", "reset-fail", "reset-fail-restart"])
def test_channel_a_marked_message_behind_a_cut_batch(channel, rig, monkeypatch, variant):
    """Through the real loop and bank, after Claude's r11 probe: hop limit 1, cooldown 600, cap 45, settle 60. An
    ask from B at 1 s (pushed; B at its limit); eleven B lines at 2 s (hop-held); x and a from A at 3 s (deferred);
    the wall clock 4 s back at 5 s. A marker at 10 s releases the eleven, which the bank puts first, so the batch is
    cut at 12 and a is queued behind it. That push works or fails, and the channel restarts in the retry sleep or
    not. a must never go later than with no reset (its cap by elapsed time). The channel hands cut= to the guards
    (Claude r11: mutant MCH_nocut survived). STATED: on this rig the eleven lines go in the 12-line batch at 3 s
    (cut, with x) and a at 5 s, the same on 0931cb85, so this loop proves the cut= hand-over and the bound, not the
    restart shape; the guard-level tests above carry that red proof."""
    r = rig
    r.release()
    r.i["wake_hop_limit"] = 1
    r.i["wake_cooldown_s"] = 600
    r.i["wake_max_defer_s"] = 45
    clocked(channel, monkeypatch, r, 60)
    skew = [0]
    skewed_loop(channel, monkeypatch, r, skew)
    real, pushes, st = channel.push, [], {"armed": False}
    cuts = []
    real_wake = channel.wake_guards.Guards.wake_now

    def wake(self, *a, **k):
        cuts.append(k.get("cut"))
        return real_wake(self, *a, **k)
    monkeypatch.setattr(channel.wake_guards.Guards, "wake_now", wake)

    def push(content, **meta):
        ks = [meta["key"]] if meta.get("kind") == "message" else (
            [x["key"] for x in json.loads(meta["items"])] if meta.get("kind") == "batch" else [])
        if ks and st["armed"]:
            st["armed"] = False
            raise OSError("pipe closed")
        if ks:
            pushes.append((int(round(r.clock[0] - W0)), "msg/a" in ks))
        return real(content, **meta)
    monkeypatch.setattr(channel, "push", push)

    def at2():
        for n in range(11):
            append(r.i["log"], frm("msg/b%02d" % n, PEER_B, r.clock[0], requires_ack=False))

    def at3():
        append(r.i["log"], frm("msg/x", PEER_A, r.clock[0]))
        append(r.i["log"], frm("msg/a", PEER_A, r.clock[0]))

    def at10():
        if variant != "none":
            Path(r.i["log"] + ".channel.guards.reset").touch()
        if variant.startswith("reset-fail"):
            st["armed"] = True
    script = {1: lambda: append(r.i["log"], frm("msg/q", PEER_B, r.clock[0], requires_ack=True)),
              2: at2, 3: at3, 5: lambda: skew.__setitem__(0, 4), 10: at10}
    if variant == "reset-fail-restart":
        loop_seconds(channel, r, script, stop_at=15)                  # ends in the retry sleep after the failed push
        _session_end(r)
        loop_seconds(channel, r, {}, stop_at=150)
    else:
        loop_seconds(channel, r, script, stop_at=150)
    d = delivered(r)
    assert len(d) == len(set(d)) and "msg/a" in d
    a_at = [t for t, has_a in pushes if has_a][0]
    assert a_at <= 3 + 45 + 1, (variant, pushes)                      # never later than its cap with no reset
    if variant != "none":
        assert True in cuts                                           # the channel said the batch was cut



# r13 (pxx b34a31, oxxxxxx f8aae6): a FULL cut, the bank's usual 12 messages.

@pytest.mark.parametrize("size", [11, 12])
def test_a_full_cut_batch_keeps_the_mark_of_the_message_behind_it(wg, channel, tmp_path, monkeypatch, size):
    """pxx b34a31: A waits, a marker marks it, its push fails, a restart, then a cut batch of 12 others with A behind:
    the batch's own records filled all 12 places and A's mark was dropped (with 11 it was kept)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    others = [frm("msg/q%02d" % n, PEER_B) for n in range(size)]
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # marked; the push fails
    h = guards(wg, channel, i)                                        # a restart
    w[0], m[0] = W0 + 6, 1006.0
    h.begin_pass()
    h.wake_now(others, [iso(W0 + 1)] * size, NO_ASK, cut=True)
    h.note_attempt()
    assert "kmsg/a#1" in waiting(wg, i)
    k = guards(wg, channel, i)                                        # the cut push fails too; a restart
    w[0], m[0] = W0 + 7 - 4, 1007.0
    k.begin_pass()
    assert k.wake_now([a], [iso(W0)], NO_ASK) is True


def test_a_full_cut_of_old_mail_keeps_the_mark_of_the_message_behind_it(wg, channel, tmp_path, monkeypatch):
    """#728 (the last review round of #726): the cut batch's OWN records of mail 900 s or more old count as marks too,
    and went first, so a full cut of 12 such messages dropped the mark of A queued behind it. The kept records of the
    mail behind the cut now go first, the batch's own after them (it is being pushed at once)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    a = frm("msg/a", PEER_A)
    others = [frm("msg/o%02d" % n, PEER_B) for n in range(wg.MAX_WAITS)]
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is False
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0)], NO_ASK) is True                 # marked; the push fails
    h = guards(wg, channel, i)                                        # a restart
    w[0], m[0] = W0 + 6, 1006.0
    h.begin_pass()
    old = iso(W0 - 2 * wg.DEFER_MAX_S)                                # each of the twelve is 1,800 s old
    h.wake_now(others, [old] * wg.MAX_WAITS, NO_ASK, cut=True)
    h.note_attempt()
    assert "kmsg/a#1" in waiting(wg, i), "A's mark was dropped behind a full cut of old mail"
    k = guards(wg, channel, i)                                        # the cut push fails too; a restart
    w[0], m[0] = W0 + 7 - 4, 1007.0
    k.begin_pass()
    assert k.wake_now([a], [iso(W0)], NO_ASK) is True


def test_a_reset_marked_message_inside_an_overfull_cut_batch_keeps_its_mark(wg, channel, tmp_path, monkeypatch):
    """oxxxxxx f2f80b P3 on #743: with the kept records first, a cut pass with 9 waits behind it and a batch of 4 whose
    last message Z is reset-marked has 13 records for 12 places. Among the batch's own records the marks now go first,
    so the trim drops an ordinary record of the batch, not Z's mark."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    z = frm("msg/z", PEER_A)
    nine = [frm("msg/n%02d" % n, PEER_B) for n in range(9)]
    three = [frm("msg/b%02d" % n, PEER_B) for n in range(3)]
    g.begin_pass()
    assert g.wake_now([z], [iso(W0)], NO_ASK) is False
    Path(i["log"] + ".channel.guards.reset").touch()
    w[0], m[0] = W0 + 5, 1005.0
    g.begin_pass()
    assert g.wake_now([z], [iso(W0)], NO_ASK) is True                 # marked; the push fails
    h = guards(wg, channel, i)                                        # a restart
    w[0], m[0] = W0 + 6, 1006.0
    h.begin_pass()
    h.wake_now(nine, [iso(W0 + 1)] * 9, NO_ASK, cut=True)             # the nine are cut, Z queued behind
    h.note_attempt()
    k = guards(wg, channel, i)                                        # that push fails too; a restart
    w[0], m[0] = W0 + 7, 1007.0
    k.begin_pass()
    k.wake_now(three + [z], [iso(W0 + 2)] * 3 + [iso(W0)], NO_ASK, cut=True)   # Z in the batch, the nine behind
    k.note_attempt()
    assert "kmsg/z#1" in waiting(wg, i), "Z's mark was trimmed from an overfull cut"


def test_channel_a_reset_marked_message_behind_a_full_cut_batch(channel, rig, monkeypatch):
    """The same through the real loop and bank: twelve messages are in the spool first but the read ledger has them
    as fetched, so A (at 1 s) is the batch and waits for the settle window; the wall clock 4 s back at 7 s. A marker
    at 10 s marks A, and that push fails; in the retry sleep the ledger forgets the twelve and the channel restarts.
    The next pass collects the twelve (a full cut) with A queued behind. A must go at once after them, not at its cap
    counted from its stamp (the step makes that later than its cap by elapsed time)."""
    import os
    r = rig
    r.release()
    r.i["wake_cooldown_s"] = 600
    r.i["wake_max_defer_s"] = 45
    clocked(channel, monkeypatch, r, 60)
    skew = [0]
    skewed_loop(channel, monkeypatch, r, skew)
    fetched = {"msg/c%02d" % n for n in range(12)}
    monkeypatch.setattr(channel.delivery_bank, "fetched_reader",
                        lambda ident, report=None: (lambda: {k: [(1, None, "2026-12-09T00:00:00Z")] for k in fetched}))
    real, pushes, st = channel.push, [], {"armed": False}

    def push(content, **meta):
        ks = [meta["key"]] if meta.get("kind") == "message" else (
            [x["key"] for x in json.loads(meta["items"])] if meta.get("kind") == "batch" else [])
        if ks and st["armed"]:
            st["armed"] = False
            fetched.clear()                                           # the ledger forgets the twelve
            raise OSError("pipe closed")
        if ks:
            pushes.append((int(round(r.clock[0] - W0)), len(ks), "msg/a" in ks))
        return real(content, **meta)
    monkeypatch.setattr(channel, "push", push)

    def at0():
        for n in range(12):
            append(r.i["log"], frm("msg/c%02d" % n, PEER_B, r.clock[0]))

    def at5():
        Path(r.i["log"] + ".channel.guards.reset").touch()
        st["armed"] = True
    loop_seconds(channel, r, {0: at0, 1: lambda: append(r.i["log"], frm("msg/a", PEER_A, r.clock[0])),
                              7: lambda: skew.__setitem__(0, 4), 10: at5}, stop_at=12)
    for fd in list(r.session_fds):                                    # a restart in the retry sleep
        try:
            os.close(fd)
        except OSError:
            pass
    r.session_fds.clear()
    loop_seconds(channel, r, {}, stop_at=120)
    d = delivered(r)
    assert len(d) == len(set(d)) and "msg/a" in d, (d, pushes)
    cut = [p for p in pushes if p[1] == 12]
    a_at = [t for t, _n, has_a in pushes if has_a][0]
    assert cut and not cut[0][2], pushes                              # the full cut went first, without A
    assert a_at < 1 + 45, pushes                                      # A did not wait out a cap again



# oxxxxxx 91df67 (the r12 reads): carried ordinary waits survive a full cut; a cut push's own reset still owes the
# mail behind it; a step across a cut marks what cannot be re-based.

def test_a_full_cut_batch_keeps_the_ordinary_wait_of_the_message_behind_it(wg, channel, tmp_path, monkeypatch):
    """antigravity r12 P2-1 / Claude FIX_keptfirst: with marks first only, an ordinary wait behind a FULL cut of 12
    was still dropped, and after the push it counted from its stamp (49 s on a 45 s cap with a 4 s step)."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    tail = frm("msg/tail", PEER_A)
    others = [frm("msg/q%02d" % n, PEER_B) for n in range(12)]
    g.begin_pass()
    assert g.wake_now([tail], [iso(W0)], NO_ASK) is False             # tail waits
    w[0], m[0] = W0 + 6, 1006.0
    g.begin_pass()
    g.wake_now(others, [iso(W0 + 5)] * 12, NO_ASK, cut=True)          # a full cut, tail queued behind
    assert "kmsg/tail#1" in waiting(wg, i)
    g.note_attempt()
    g.record_push(others)
    due = None
    for t in range(8, 60):
        w[0], m[0] = W0 + t - 4, 1000.0 + t
        g.begin_pass()
        if g.wake_now([tail], [iso(W0)], NO_ASK):
            due = t
            break
    assert due == 45


def test_a_reset_carried_out_by_a_cut_push_still_owes_the_mail_behind(wg, channel, tmp_path, monkeypatch):
    """Claude r12 P3 2 (zero faults): a marker made while a CUT batch is being pushed is carried out by that push's
    own load over an unreadable file; it cleared the flag, and a, which had arrived before and was queued behind the
    cut, counted from its stamp."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    Path(wg.state_path(i)).write_text(json.dumps(V3), encoding="utf-8")
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0 + 1, 1001.0)
    a = frm("msg/a", PEER_A)
    others = [frm("msg/q%02d" % n, PEER_B) for n in range(3)]
    g.begin_pass()
    assert g.wake_now(others, [iso(W0)] * 3, NO_ASK, cut=True) is True        # unreadable: delivered
    g.note_attempt()
    Path(i["log"] + ".channel.guards.reset").touch()                  # made during the push
    g.record_push(others)
    w[0], m[0] = W0 + 6 - 4, 1006.0
    g.begin_pass()
    assert g.wake_now([a], [iso(W0 + 1)], NO_ASK) is True


def test_a_cut_across_a_large_step_marks_the_waits_it_cannot_rebase(wg, channel, tmp_path, monkeypatch):
    """antigravity r12 P2-2: with the clocks more than 5 s apart, a cut pass started the history again and dropped
    the records of the mail behind it."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    tail = frm("msg/tail", PEER_A)
    others = [frm("msg/q%02d" % n, PEER_B) for n in range(3)]
    g.begin_pass()
    assert g.wake_now([tail], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 10 - 10, 1010.0                                 # the wall clock 10 s back
    g.begin_pass()
    g.wake_now(others, [iso(W0 - 1)] * 3, NO_ASK, cut=True)
    g.note_attempt()
    g.record_push(others)
    w[0], m[0] = W0 + 11 - 10, 1011.0
    g.begin_pass()
    assert g.wake_now([tail], [iso(W0)], NO_ASK) is True



def test_an_exempt_cut_push_across_a_large_step_marks_the_waits_behind_it(wg, channel, tmp_path, monkeypatch):
    """antigravity r12 P2-2, the record_push half: an exempt batch, cut, answered without loading; its push across a
    step over 5 s started the history again with no record of the mail behind it."""
    i = ident(tmp_path, wake_cooldown_s=600, wake_max_defer_s=45)
    g = guards(wg, channel, i)
    w, m = two_clocks(wg, monkeypatch, W0, 1000.0)
    tail, q = frm("msg/tail", PEER_A), frm("msg/q", PEER_B)
    g.begin_pass()
    assert g.wake_now([tail], [iso(W0)], NO_ASK) is False
    w[0], m[0] = W0 + 10 - 10, 1010.0                                 # the wall clock 10 s back
    g.begin_pass()
    assert g.wake_now([q], [iso(W0 - 1)], lambda d: d["key"] == "msg/q", cut=True) is True
    g.note_attempt()
    g.record_push([q])
    w[0], m[0] = W0 + 11 - 10, 1011.0
    g.begin_pass()
    assert g.wake_now([tail], [iso(W0)], NO_ASK) is True


# Follow-up of #726 (pxx 48f98d point 2).

def test_a_malformed_operator_list_on_a_seat_with_no_wake_guard_is_said_to_be_ignored(wg):
    """With no wake_* setting there is no guard to turn off: the notice says the list is ignored, not that the
    cooldown and the hop limit are off "until it is fixed"."""
    said = []
    s = wg.settings({"name": "seat", "operator_peer_ids": ["typo"]}, said.append)
    assert not s.active and len(said) == 1
    assert "it is ignored, since no wake guard is on" in said[0] and "until it is fixed" not in said[0]
    said = []
    wg.settings({"name": "seat", "wake_hop_limit": 2, "operator_peer_ids": ["typo"]}, said.append)
    assert len(said) == 1 and "no cooldown and no hop limit until it is fixed" in said[0]          # the control
