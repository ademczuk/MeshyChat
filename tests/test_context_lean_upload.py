"""Lean transcript upload (oxxxxxx 93b254, Mon 7 Dec 2026): three rules, each off until the uploader's --lean.

  1. A tool call's input or a tool result over 8 KB goes out as its first 2 KB, a marker with its whole size and
     sha256, and its last 1 KB (calls too: oxxxxxx 9ee8ac). Prose is untouched, and the screens still read the whole
     call and result.
  2. A one-part tool_exchange this source already sent is not sent again (skipped tool_repeat).
  3. An item whose turn time is older than the uploader's floor (now minus --max-backfill-h) is not sent.

Each rule has a test that fails when it is taken out, with the control beside it. Synthetic text only; no database.
"""
import hashlib
import importlib.util
import json
import math
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LOADER_DIR = str(ROOT / "tools" / "transcript_cards")
if LOADER_DIR not in sys.path:
    sys.path.insert(0, LOADER_DIR)

import context_parser as cp  # noqa: E402

SEAT = "fixture-seat"
NS = "shared/transcript-context"          # unscreened, as production
SECRET = "-----BEGIN PRIVATE KEY-----"


def t(minute):
    return "2026-12-07T08:%02d:00.000Z" % minute


def cl(kind, uuid, minute, content):
    return {"type": kind, "sessionId": "lean-sess", "uuid": uuid, "timestamp": t(minute),
            "message": {"role": kind, "content": content}}


def call(uuid, minute, tool_id, inp=None):
    return cl("assistant", uuid, minute, [{"type": "tool_use", "id": tool_id, "name": "Bash",
                                           "input": inp if inp is not None else {"command": "cat f"}}])


def result(uuid, minute, tool_id, body):
    return cl("user", uuid, minute, [{"type": "tool_result", "tool_use_id": tool_id, "content": body}])


def said(uuid, minute, text):
    return cl("user", uuid, minute, text)


def parser(trim=True, namespace=NS, **kw):
    p = cp.ContextParser(SEAT, "claude", namespace=namespace, f3=True, **kw)
    p.trim = trim
    return p


def feed(p, records):
    for r in records:
        p.feed(r)
    return p


def exchanges(p):
    return [i for i in p.items if i["item"] == "tool_exchange"]


def resumed(p):
    q = cp.ContextParser.from_state(json.loads(json.dumps(p.state())), namespace=NS)
    return q


# ---- rule 1: big tool results are trimmed ----------------------------------------------------------------------------

def test_rule1_a_result_over_8_kb_is_its_head_a_marker_and_its_tail():
    body = "".join("line %05d\n" % n for n in range(2000))            # 22,000 bytes
    p = feed(parser(), [call("a1", 1, "T1"), result("u1", 1, "T1", body)])
    [x] = exchanges(p)
    got = json.loads(x["text"])
    raw = body.encode("utf-8")
    marker = "\n[... %d bytes omitted; the whole result is %d bytes, sha256 %s ...]\n" % (
        len(raw) - 2048 - 1024, len(raw), hashlib.sha256(raw).hexdigest())
    assert got == {"tool": "Bash", "call": '{"command":"cat f"}', "result": body[:2048] + marker + body[-1024:]}
    assert (x["part"], x["parts"]) == (1, 1)
    assert x["text_sha256"] == x["exchange_sha256"] == cp._sha(x["text"])
    off = feed(parser(trim=False), [call("a1", 1, "T1"), result("u1", 1, "T1", body)])
    assert json.loads(exchanges(off)[0]["text"])["result"] == body, "control: lean off sends the result whole"


def test_rule1_the_limit_is_8192_bytes_and_cuts_never_split_a_character():
    at = "x" * 8192
    over = "x" + "é" * 4097                                           # 8,195 bytes: byte 2,048 is inside an é
    p = feed(parser(), [call("a1", 1, "A"), result("u1", 1, "A", at), call("a2", 2, "B"), result("u2", 2, "B", over)])
    first, second = (json.loads(x["text"])["result"] for x in exchanges(p))
    assert first == at, "a result of exactly 8,192 bytes is sent whole"
    assert second.startswith("x" + "é" * 1023 + "\n[... ") and second.endswith("...]\n" + "é" * 512)
    assert "the whole result is 8195 bytes" in second and "\ufffd" not in second


def test_rule1_a_call_input_over_8_kb_is_cut_the_same_way_and_prose_is_untouched():
    long_call = {"blob": "c" * 20_000}
    whole_call = json.dumps(long_call, separators=(",", ":"))          # the parser's _tool_text form
    p = feed(parser(), [call("a1", 1, "A", inp=long_call), result("u1", 1, "A", "short"), said("u2", 2, "p" * 20_000)])
    [x] = exchanges(p)
    got = json.loads(x["text"])
    raw = whole_call.encode("utf-8")
    marker = "\n[... %d bytes omitted; the whole call is %d bytes, sha256 %s ...]\n" % (
        len(raw) - 2048 - 1024, len(raw), hashlib.sha256(raw).hexdigest())
    assert got == {"tool": "Bash", "call": whole_call[:2048] + marker + whole_call[-1024:], "result": "short"}
    assert [i["text"] for i in p.items if i["item"] == "user_text"] == ["p" * 20_000], "prose is never cut"
    off = feed(parser(trim=False), [call("a1", 1, "A", inp=long_call), result("u1", 1, "A", "short")])
    assert json.loads(exchanges(off)[0]["text"])["call"] == whole_call, "control: lean off sends the call whole"


def test_rule1_the_screens_read_the_whole_call_and_result_before_the_cut():
    body = "z" * 10_000 + SECRET + "z" * 10_000                       # the secret sits in the part the cut removes
    p = feed(parser(namespace=None), [call("a1", 1, "A"), result("u1", 1, "A", body),
                                      call("a2", 2, "B", inp={"blob": body}), result("u2", 2, "B", "ok")])
    assert [(i["item"], i.get("omitted_reason")) for i in p.items] == [("omitted", "secret")] * 2
    plain = feed(parser(namespace=None), [call("a1", 1, "A"), result("u1", 1, "A", "z" * 21_000)])
    assert [i["item"] for i in plain.items] == ["tool_exchange"], "control: the same size with no secret is sent"


# ---- rule 2: a repeated one-part exchange is not sent again ---------------------------------------------------------

def test_rule2_the_same_call_and_result_again_is_skipped_as_tool_repeat():
    recs = [call("a1", 1, "A"), result("u1", 1, "A", "same"), call("a2", 2, "B"), result("u2", 2, "B", "same"),
            call("a3", 3, "C"), result("u3", 3, "C", "different")]
    p = feed(parser(), recs)
    assert [json.loads(x["text"])["result"] for x in exchanges(p)] == ["same", "different"]
    assert [s[0] for s in p.skipped].count("tool_repeat") == 1
    assert [i["ordinal"] for i in p.items] == [0, 1], "a skipped repeat takes no ordinal"
    off = feed(parser(trim=False), recs)
    assert len(exchanges(off)) == 3, "control: lean off sends the repeat"


def test_rule2_survives_a_checkpoint_round_trip():
    p = feed(parser(), [call("a1", 1, "A"), result("u1", 1, "A", "same")])
    q = feed(resumed(p), [call("a2", 2, "B"), result("u2", 2, "B", "same")])
    assert exchanges(q) == [] and [s[0] for s in q.skipped] == ["tool_repeat"]
    assert q.state()["sent"] == p.state()["sent"] and len(p.state()["sent"]) == 1


def test_rule2_never_skips_a_part_of_a_split_exchange(monkeypatch):
    # With rule 1 on, no exchange is big enough to split; with its limit lifted one can, and its parts all go out.
    monkeypatch.setattr(cp, "RESULT_TRIM_OVER", 10 ** 9)
    big_call = {"blob": "k" * 100_000}
    recs = [call("a1", 1, "A", inp=big_call), result("u1", 1, "A", "ok"),
            call("a2", 2, "B", inp=big_call), result("u2", 2, "B", "ok")]
    p = feed(parser(), recs)
    parts = exchanges(p)
    assert len(parts) == 4 and [x["part"] for x in parts] == [1, 2, 1, 2]
    assert p.sent == []


def test_rule2_remembers_at_most_sent_shas(monkeypatch):
    monkeypatch.setattr(cp, "SENT_SHAS", 2)
    recs = []
    for n, body in enumerate(("one", "two", "three", "one"), 1):
        recs += [call("a%d" % n, n, "T%d" % n), result("u%d" % n, n, "T%d" % n, body)]
    p = feed(parser(), recs)
    assert [json.loads(x["text"])["result"] for x in exchanges(p)] == ["one", "two", "three", "one"]
    assert len(p.sent) == 2


# ---- rule 3: turns older than the floor are not sent ----------------------------------------------------------------

def test_rule3_items_before_the_floor_are_skipped_and_take_no_ordinal():
    p = parser()
    p.raise_floor(t(5))
    feed(p, [said("u1", 3, "old"), call("a1", 4, "A"), result("u2", 4, "A", "old result"),
             said("u3", 5, "at the floor"), said("u4", 6, "new")])
    assert [(i["ordinal"], i["text"]) for i in p.items] == [(0, "at the floor"), (1, "new")]
    assert p.skipped.count(("before_window", None)) == 2
    assert p.sent == [], "an exchange the floor dropped is not remembered as sent"
    off = feed(parser(), [said("u1", 3, "old"), said("u4", 6, "new")])
    assert [i["text"] for i in off.items] == ["old", "new"], "control: no floor, every age"


def test_rule3_the_floor_only_rises_and_rides_the_checkpoint():
    p = parser(trim=False)
    p.raise_floor(t(5))
    p.raise_floor(t(2))
    assert p.floor == t(5)
    q = resumed(p)
    assert q.floor == t(5)
    feed(q, [said("u1", 4, "old"), said("u2", 7, "new")])
    assert [i["text"] for i in q.items] == ["new"]
    with pytest.raises(ValueError):
        p.raise_floor("yesterday")


def test_rule3_applies_without_f3_too():
    p = cp.ContextParser(SEAT, "claude", namespace=NS)
    p.raise_floor(t(5))
    feed(p, [said("u1", 4, "old"), said("u2", 6, "new")])
    assert [i["text"] for i in p.items] == ["new"]


# ---- the checkpoint ----------------------------------------------------------------------------------------------

def test_a_v8_checkpoint_resumes_with_the_lean_rules_off():
    p = feed(cp.ContextParser(SEAT, "claude", namespace=NS, f3=True), [said("u1", 1, "hi")])
    v8 = {k: v for k, v in json.loads(json.dumps(p.state())).items() if k not in ("trim", "sent", "floor")}
    v8["v"] = 8
    frozen = json.dumps(v8, sort_keys=True)
    q = cp.ContextParser.from_state(v8, namespace=NS)
    assert (q.state()["v"], q.trim, q.sent, q.floor) == (9, False, [], "")
    assert json.dumps(v8, sort_keys=True) == frozen, "the caller's v8 dict must not be mutated"


def test_a_checkpoint_with_bad_lean_fields_is_refused():
    good = json.loads(json.dumps(feed(parser(), [call("a1", 1, "A"), result("u1", 1, "A", "x")]).state()))
    cp.ContextParser.from_state(good, namespace=NS)
    off = json.loads(json.dumps(cp.ContextParser(SEAT, "claude", namespace=NS).state()))
    for state in (dict(good, trim="yes"), dict(good, sent=["Z" * 32]), dict(good, sent=good["sent"] * 2),
                  dict(good, sent="abc"), dict(good, floor="noon"), dict(good, floor=None),
                  dict(off, sent=["a" * 32])):
        with pytest.raises(ValueError):
            cp.ContextParser.from_state(state, namespace=NS)


# ---- the worker passes the identity's lean settings to the uploader ----------------------------------------------------

def _worker():
    spec = importlib.util.spec_from_file_location("lean_ctx_worker", ROOT / "tools" / "postbox" / "context_worker.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / "tools" / "postbox"))
    spec.loader.exec_module(mod)
    return mod


def test_the_worker_forwards_lean_and_max_backfill_h_only_when_set_right():
    cw = _worker()
    ident = {"python": "py", "state": "s.json", "base_url": "http://x", "context": {}}

    def argv(**ctx):
        return cw.build_upload_argv(dict(ident, context=ctx), store_dir="st", seat="s", dialect="claude",
                                    sources=["f"], max_batches=1)
    on = argv(lean=True, max_backfill_h=72)
    assert on[-1] == "--json" and "--lean" in on and on[on.index("--max-backfill-h") + 1] == "72.0"
    assert argv(max_backfill_h=0)[-3:] == ["--max-backfill-h", "0.0", "--json"]
    plain = argv()
    for bad in ({"lean": "yes"}, {"lean": 1}, {"max_backfill_h": True}, {"max_backfill_h": -1},
                {"max_backfill_h": "72"}, {"max_backfill_h": math.nan}, {"max_backfill_h": math.inf}):
        assert argv(**bad) == plain, bad
    assert "--lean" not in plain and "--max-backfill-h" not in plain
