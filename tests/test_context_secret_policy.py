"""The upload policy hold-omit-v1 (tools/transcript_cards/secret_policy.py): Bxxxxx's GO of 18 Dec 2026 for ONE seat,
built against that seat's acceptance list (codex-oxxxxxx-cli c60ae1, forwarded in oxxxxxx 9683c9), items 1 to 7.

Synthetic data only: every "key" here is an inert string put together at run time, so that no file of the repository
holds a key-shaped literal. No server and no database: the Server below keeps write-once rows as memory.write does
(the one tests/test_context_upload.py uses). Each "nothing was sent" has its control beside it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "transcript_cards"))
sys.path.insert(0, str(ROOT))

import context_parser as cp  # noqa: E402
import context_upload as cu  # noqa: E402
import screened_outbox as so  # noqa: E402
import secret_dry_run  # noqa: E402
import secret_policy as sp  # noqa: E402
from tools.postbox import context_worker as cw  # noqa: E402

BUILDER, OTHER = "codex-oxxxxxx-cli", "fixture-seat"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
V = "Wint3r" + "2026x9"
CLEAN = "The meeting is on Tuesday at nine; bring the plan."
HOLD = {
    "pem_block": "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
    "vendor_key": "the key sk-" + "Ab1" * 8 + " was pasted",
    "jwt": "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxIn0x" + "." + "c2lnbmF0dXJl",
    "bearer_header": "Authorization: " + "Bearer " + "abcdef0123456789abcdef01",
    "aws_secret_label": "aws_secret_access_key " + "A1b2C3d4E5" * 4,
}
OMIT = {
    "url_credentials": "post" + "gres://app:" + "s3cretpw" + "@db.example.invalid/x",
    "named_secret": "api_key = " + "Zx9Kq2Lm8Pw4Rt6Y",
    "password_assignment": "password: " + V,
    "pass_assignment": "pass = " + V,
    "password_phrase_wide": "the password is " + V,
    "password_block_value": "password:\n    " + V + "\n",
    "password_next_line": "Username:\nvexor\nPassword:\n" + V + "\n",
    "mac_address": "the adapter reports " + "0a:1b:2c:" + "3d:4e:5f" + " today",
    "hardware_hash": "firmware digest " + "0f1e2d3c" * 8,
}
#: What must never be found in anything written: the part of each fixture that would be the secret.
MARKS = [V, "s3cretpw", "Zx9Kq2Lm8Pw4Rt6Y", "Ab1" * 8, "hbGciOiJIUzI1NiJ9", "abcdef0123456789abcdef01", "A1b2C3d4E5" * 4,
         "OPENSSH PRIVATE KEY", "0a:1b:2c:" + "3d:4e:5f", "0f1e2d3c" * 8]


def ts(when):
    return when.strftime("%Y-%m-%dT%H:%M:%S.000Z")


T0 = ts(NOW - timedelta(minutes=90))


def cl(kind, uuid, content, stamp=T0, session="sess-1"):
    rec = {"type": kind, "sessionId": session, "uuid": uuid, "message": {"role": kind, "content": content}}
    if stamp is not None:
        rec["timestamp"] = stamp
    return rec


def said(uuid, text, stamp=T0):
    return cl("user", uuid, text, stamp)


def answer(uuid, text, stamp=T0):
    return cl("assistant", uuid, [{"type": "text", "text": text}], stamp)


def call(uuid, tool_id, inp, stamp=T0):
    return cl("assistant", uuid, [{"type": "tool_use", "id": tool_id, "name": "Bash", "input": inp}], stamp)


def result(uuid, tool_id, body, stamp=T0):
    return cl("user", uuid, [{"type": "tool_result", "tool_use_id": tool_id, "content": body}], stamp)


def write_lines(path, records, age_min=60):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    old = (NOW - timedelta(minutes=age_min)).timestamp()
    os.utime(path, (old, old))
    return path


class Server:
    def __init__(self):
        self.rows, self.writes, self.down = {}, [], False

    def write(self, key, value):
        if self.down:
            raise cu.Unreachable("down")
        self.writes.append(key)
        if key in self.rows:
            return {"status": "failed", "result_signature_verified": True, "error_code": "E_USE_MEMORY_EDIT"}
        self.rows[key] = value
        return {"status": "completed", "result_signature_verified": True, "result": {"key": key, "version": 1}}

    def reconcile(self, outbox, batch_key):
        if self.down:
            raise cu.Unreachable("down")
        action = outbox.next_action(batch_key)
        assert action.kind == "read"
        value = self.rows.get(action.record.key)
        artifact = json.dumps({"key": action.record.key, "token": action.attempt.token}).encode()
        return outbox.observe(action.attempt, value=None if value is None else cp.serialize(value),
                              evidence_sha256=hashlib.sha256(artifact).hexdigest(), evidence_artifact=artifact)


def cfg(home, src, seat=BUILDER, policy=sp.POLICY, **kw):
    return cu.Config(seat=seat, dialect="claude", store_dir=home / "store", sources=[str(src)], secret_policy=policy, **kw)


def run(home, src, server, **kw):
    return cu.run_pass(cfg(home, src, **kw), server, now=NOW)


def texts(server):
    return sorted(v.get("text", "") for k, v in server.rows.items() if k.startswith("ctx/") and v["item"] != "omitted")


def omitted(server):
    return sorted(v["omitted_reason"] for k, v in server.rows.items() if k.startswith("ctx/") and v["item"] == "omitted")


def manifests(server):
    return [v for k, v in server.rows.items() if k.startswith("ctxm/")]


def written(home, server, *reports):
    """Everything this seat wrote anywhere but its own transcript: the server's rows, the reports, every store file."""
    blob = json.dumps(server.rows, ensure_ascii=False).encode() + b"".join(
        json.dumps(r.as_json(), ensure_ascii=False).encode() for r in reports)
    store = home / "store"
    if store.exists():
        for p in sorted(store.rglob("*")):
            if p.is_file():
                blob += p.read_bytes()
    return blob


def no_marks(blob):
    return [m for m in MARKS if m.encode() in blob] == []


@pytest.fixture(autouse=True)
def no_time_passes_inside_a_pass(monkeypatch):
    """A pass's own running time counts toward a turn's age (to the whole second). These tests sit exactly on the
    bound, so a pass that took a second on a loaded machine would move them: the pass clock stands still here, and the
    tests about a pass that runs long put their own clock in."""
    monkeypatch.setattr(cu, "_monotonic", lambda: 0.0)


def release(h, key, value="omit", when=None):
    """The operator's entry, saved at `when` on the tests' own clock (an hour after NOW unless said): an omit counts
    only when it was saved after the hold it answers took its present form."""
    path = h / "store" / cu.SECRET_RELEASE
    path.write_text(json.dumps({key: value}), encoding="utf-8")
    at = (when or NOW + timedelta(hours=1)).timestamp()
    os.utime(path, (at, at))


def home(tmp_path, name):
    d = tmp_path / name
    d.mkdir()
    return d


# ---- item 1: scope and isolation ------------------------------------------------------------------------------------

@pytest.mark.parametrize("policy", [None, "", "hold-omit-v0", "HOLD-OMIT-V1"], ids=["missing", "empty", "other", "case"])
def test_item1_the_seat_that_must_screen_sends_nothing_without_exactly_its_policy(tmp_path, policy):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", "A plain answer.")])
    server = Server()
    report = run(h, src, server, policy=policy)
    assert (report.status(), report.exit_code()) == ("held", cu.EXIT_HELD)
    assert server.writes == [] and not (h / "store").exists(), "no source is opened, no store is made, nothing is sent"
    assert [x["code"] for x in report.secret_holds] == [sp.LOCAL_POLICY]


def test_item1_an_unknown_policy_name_sends_nothing_for_any_seat(tmp_path):
    """A mistyped policy must not run as "no policy": the seat asked to be screened."""
    h = home(tmp_path, "o")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN)])
    server = Server()
    report = run(h, src, server, seat=OTHER, policy="hold-omit-v2")
    assert (report.status(), server.writes) == ("held", []) and not (h / "store").exists()
    assert [x["code"] for x in report.secret_holds] == [sp.LOCAL_POLICY]


def test_item1_one_clean_admission_and_no_change_at_all_for_another_identity(tmp_path):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", "A plain answer.")])
    server = Server()
    report = run(h, src, server)
    assert (report.status(), report.exit_code(), report.secret_holds) == ("progressed", 0, [])
    assert texts(server) == sorted([CLEAN, "A plain answer."]) and omitted(server) == []
    # CONTROL, the other identity: no policy, so a key-shaped text is stored as written (Bxxxxx, 24 Oct and 18 Dec),
    # byte for byte what the parser makes without any of this, and none of the policy's files appear.
    o = home(tmp_path, "o")
    src2 = write_lines(o / "a.jsonl", [said("u1", CLEAN), answer("a1", HOLD["vendor_key"]), said("u2", OMIT["named_secret"])])
    other = Server()
    rep2 = run(o, src2, other, seat=OTHER, policy=None)
    plain, _ = cp.parse_file(str(src2), OTHER, "claude", namespace=cu.NAMESPACE)
    assert {k: v for k, v in other.rows.items() if k.startswith("ctx/")} == {cp.item_key(i): i for i in plain.items}
    assert HOLD["vendor_key"] in texts(other) and OMIT["named_secret"] in texts(other)
    assert rep2.secret_holds == [] and "secret_holds" not in rep2.as_json()
    assert not [p.name for p in (o / "store").rglob("secret-*")]
    assert cw.build_upload_argv({"python": "py", "state": "s", "base_url": "u", "context": {}}, store_dir="d", seat=OTHER,
                                dialect="claude", sources=["f"], max_batches=None).count("--secret-policy") == 0
    argv = cw.build_upload_argv({"python": "py", "state": "s", "base_url": "u", "context": {"secret_policy": sp.POLICY}},
                                store_dir="d", seat=BUILDER, dialect="claude", sources=["f"], max_batches=None)
    assert argv[argv.index("--secret-policy") + 1] == sp.POLICY


# ---- item 2: a near-certain key holds the whole batch ---------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(HOLD))
def test_item2_a_hold_class_holds_the_whole_batch_until_an_omit_and_a_second_screen(tmp_path, name):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", HOLD[name]), said("u2", OMIT["url_credentials"])])
    server = Server()
    first = run(h, src, server)
    assert (first.status(), first.exit_code()) == ("held", cu.EXIT_HELD), "HOLD wins over the clean item and the omission"
    assert server.writes == [] and (first.emitted, first.batches_committed, first.items_committed) == (0, 0, 0)
    [hold] = first.secret_holds
    assert hold["code"] == sp.SECRET and name in hold["classes"] and (hold["gen"], hold["batch"], hold["items"]) == (1, 1, 1)
    assert re.fullmatch(r"[0-9a-f]{32}", hold["src"]) and hold["new"] is True
    again = run(h, src, server)                                   # a restart, a retry: the same hold, still nothing sent
    assert (again.status(), server.writes, again.emitted) == ("held", [], 0)
    assert [(x["src"], x["batch"], x["code"]) for x in again.secret_holds] == [(hold["src"], 1, sp.SECRET)]
    key = "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"])
    for not_a_release in ("send", "send as written", True, {"omit": True}):
        release(h, key, not_a_release)
        assert run(h, src, server).status() == "held" and server.writes == [], "there is no send as written"
    assert no_marks(written(h, server, first, again))
    release(h, key, when=NOW - timedelta(seconds=1))
    assert run(h, src, server).status() == "held" and server.writes == [], "an omit saved before the hold answers nothing"
    release(h, key)
    freed = run(h, src, server)
    assert (freed.status(), freed.exit_code(), freed.secret_holds) == ("progressed", 0, [])
    assert texts(server) == [CLEAN] and omitted(server) == ["secret", "secret"]
    assert [m["counts"]["omitted_secret"] for m in manifests(server)] == [2]
    assert no_marks(written(h, server, first, again, freed))


# ---- item 3: looser shapes are omitted and counted; a class nobody sorted holds --------------------------------------

@pytest.mark.parametrize("name", sorted(OMIT))
def test_item3_an_omit_class_is_omitted_its_clean_neighbour_goes_and_it_is_counted_once(tmp_path, name):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", OMIT[name])])
    assert name in sp.classify([OMIT[name]])[1] and sp.classify([OMIT[name]])[0] == (), "the fixture is of its class only"
    server = Server()
    report = run(h, src, server)
    assert (report.status(), report.exit_code(), report.secret_holds) == ("progressed", 0, [])
    assert texts(server) == [CLEAN] and omitted(server) == ["secret"]
    assert [m["counts"]["omitted_secret"] for m in manifests(server)] == [1]
    daily = json.loads((h / "store" / cu.SECRET_DAILY).read_text(encoding="utf-8"))
    assert daily == {"2026-12-18": 1}
    sent = list(server.writes)
    again = run(h, src, server)                                   # a restart: nothing is sent or counted a second time
    assert server.writes == sent and again.status() == "drained"
    assert json.loads((h / "store" / cu.SECRET_DAILY).read_text(encoding="utf-8")) == {"2026-12-18": 1}
    assert no_marks(written(h, server, report, again))


def test_item3_a_detector_class_on_neither_list_holds(tmp_path, monkeypatch):
    monkeypatch.setattr(sp.tc, "DETECTORS", list(sp.tc.DETECTORS) + [("class_added_later", re.compile("ZZMARKERZZ"))])
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", "a line with ZZMARKERZZ in it")])
    server = Server()
    report = run(h, src, server)
    assert report.status() == "held" and server.writes == []
    assert [x["classes"] for x in report.secret_holds] == [["class_added_later"]]


# ---- item 4: a screen that cannot run holds; one alert per held batch ------------------------------------------------

class _Raises:
    def search(self, text):
        raise RuntimeError("detector broke on: " + text)


class _Truthy:
    def search(self, text):
        return True


def _break(monkeypatch, how):
    d = list(sp.tc.DETECTORS)
    if how == "absent":
        monkeypatch.setattr(sp.tc, "DETECTORS", [x for x in d if x[0] != "jwt"])
    elif how == "none":
        monkeypatch.setattr(sp.tc, "DETECTORS", [])
    elif how == "exception":
        monkeypatch.setattr(sp.tc, "DETECTORS", d + [("zz_raises", _Raises())])
    elif how == "invalid":
        monkeypatch.setattr(sp.tc, "DETECTORS", d + [("zz_true", _Truthy())])
    elif how == "timeout":
        monkeypatch.setattr(sp, "SCREEN_BUDGET_S", -1.0)


@pytest.mark.parametrize("how", ["absent", "none", "exception", "invalid", "timeout"])
def test_item4_a_screen_that_cannot_run_holds_like_a_key_and_alerts_once(tmp_path, monkeypatch, how):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", "A plain answer.")])
    _break(monkeypatch, how)
    server = Server()
    first = run(h, src, server)
    assert (first.status(), first.exit_code(), server.writes, first.emitted) == ("held", cu.EXIT_HELD, [], 0)
    [hold] = first.secret_holds
    assert (hold["code"], hold["classes"], hold["new"]) == (sp.UNAVAILABLE, [], True)
    again = run(h, src, server)                                   # a restart: still held, still no alert sent, so still new
    assert (again.status(), server.writes) == ("held", []) and again.secret_holds[0]["new"] is True
    # the worker's alert: one, without content; a failed alert is tried again and never touches the hold
    notes, sent = [], []
    holds = cw.sanitize_secret_holds(again.as_json()["secret_holds"])
    ctx = {"secret_alert_to": "oxxxxxx"}
    assert cw.alert_secret_holds(BUILDER, {}, ctx, holds, str(h / "store"), notes.append, lambda to, text: False) == 0
    assert run(h, src, server).secret_holds[0]["new"] is True, "the alert failed: the hold stands and is alerted again"
    assert cw.alert_secret_holds(BUILDER, {}, ctx, holds, str(h / "store"), notes.append,
                                 lambda to, text: sent.append((to, text)) or True) == 1
    after = run(h, src, server)
    assert (after.status(), server.writes, after.secret_holds[0]["new"]) == ("held", [], False), "alerted once, held on"
    assert cw.alert_secret_holds(BUILDER, {}, ctx, cw.sanitize_secret_holds(after.as_json()["secret_holds"]),
                                 str(h / "store"), notes.append, lambda to, text: sent.append((to, text)) or True) == 0
    [(to, text)] = sent
    assert to == "oxxxxxx" and sp.UNAVAILABLE in text and BUILDER in text and hold["src"] in text
    everything = written(h, server, first, again, after) + "".join(notes).encode() + text.encode()
    assert CLEAN.encode() not in everything and b"plain answer" not in everything and str(tmp_path).encode() not in text.encode()
    assert b"detector broke" not in everything, "a detector's own error text never leaves the screen"


def test_item4_the_alert_fields_are_fixed_shapes_whatever_the_uploader_prints():
    dirty = [{"src": "../../etc/passwd", "gen": "1; rm", "batch": 2, "code": "E_CONTEXT_SECRET " + V,
              "classes": ["jwt", V, "a b", 7], "items": "many", "new": True, "text": V, "path": "C:/x"}]
    [got] = cw.sanitize_secret_holds(dirty)
    assert got == {"src": None, "gen": None, "batch": 2, "code": "UNKNOWN_CODE", "classes": ["jwt"], "items": 0, "new": True}
    assert V not in cw.secret_alert_text(BUILDER, got)


def test_item4_the_second_screen_before_the_freeze_refuses_what_a_parser_let_through(tmp_path, monkeypatch):
    """The parser omits every hit. If it did not (a fault, another parser version), the records are screened once more
    exactly as they would be frozen, and a hit of any class holds the batch."""
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", OMIT["named_secret"])])
    monkeypatch.setattr(cp.ContextParser, "_screen", lambda self, *texts, time=None: None)
    server = Server()
    report = run(h, src, server)
    # The uploader reads every item as it will be stored before the freeze: what the parser let through is written as an
    # omission there, and the batch goes on (a HOLD class would hold it, with its release).
    assert (report.status(), report.secret_holds) == ("progressed", []) and texts(server) == [CLEAN] and omitted(server) == ["secret"]
    assert no_marks(written(h, server, report))
    # And with that reading out of the way too, the screen INSIDE the freeze is still the last net: held, nothing sent.
    h2 = home(tmp_path, "c")
    src2 = write_lines(h2 / "a.jsonl", [said("u1", CLEAN), answer("a1", OMIT["named_secret"])])
    server2 = Server()
    monkeypatch.setattr(cu.SourcePass, "_screen_as_stored", lambda self, batch_items: [])
    report = run(h2, src2, server2)
    assert (report.status(), server2.writes, report.emitted) == ("held", [], 0)
    assert [(x["code"], x["batch"]) for x in report.secret_holds] == [(sp.SECRET, 1)]
    assert no_marks(written(h2, server2, report))
    item = {"kind": "item", "item": "assistant_text", "text": HOLD["jwt"]}
    assert so.policy_refusal(item, sp.POLICY) == sp.SECRET
    assert so.policy_refusal(dict(item, text=CLEAN), sp.POLICY) is None
    assert so.policy_refusal({"kind": "item", "item": "omitted", "omitted_reason": "secret"}, sp.POLICY) is None
    assert so.policy_refusal(item, "hold-omit-v0") == sp.LOCAL_POLICY
    assert so.policy_refusal(dict(item, text=7), sp.POLICY) is None and so.policy_refusal(None, sp.POLICY) == sp.UNAVAILABLE


# ---- item 5: the whole item, before any cut; nothing frozen under another policy goes out unscreened -----------------

def test_item5_a_hit_in_the_cut_middle_of_a_long_tool_result_and_one_inside_nested_json(tmp_path):
    h = home(tmp_path, "b")
    long_body = "a" * 6000 + "\n" + OMIT["url_credentials"] + "\n" + "b" * 6000          # the hit is in what lean cuts away
    nested = {"note": json.dumps({"password": V})}                                        # quoted, one JSON layer down
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), call("a1", "T1", {"command": "cat f"}), result("u2", "T1", long_body),
                                      call("a2", "T2", nested), result("u3", "T2", "done")])
    server = Server()
    report = run(h, src, server, f3=True, lean=True)
    assert (report.status(), report.secret_holds) == ("progressed", [])
    assert texts(server) == [CLEAN] and omitted(server) == ["secret", "secret"]
    assert no_marks(written(h, server, report))
    # CONTROL: the other identity, lean off, sends both exchanges as written
    o = home(tmp_path, "o")
    other = Server()
    run(o, write_lines(o / "a.jsonl", [said("u1", CLEAN), call("a1", "T1", {"command": "cat f"}), result("u2", "T1", long_body),
                                       call("a2", "T2", nested), result("u3", "T2", "done")]), other, seat=OTHER, policy=None, f3=True)
    assert any("s3cretpw" in t for t in texts(other)) and any(V in t for t in texts(other))


def test_item5_a_key_in_an_exchange_too_large_for_one_item_holds_before_it_is_split(tmp_path):
    h = home(tmp_path, "b")
    body = "".join("line %06d\n" % n for n in range(6000)) + HOLD["pem_block"] + "\n" + "".join("more %06d\n" % n for n in range(6000))
    assert len(body.encode()) > 2 * cp.MAX_VALUE_BYTES, "the exchange would be several parts"
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), call("a1", "T1", {"command": "cat f"}), result("u2", "T1", body)])
    server = Server()
    report = run(h, src, server, f3=True)
    assert (report.status(), server.writes) == ("held", [])
    assert [x["classes"] for x in report.secret_holds] == [["pem_block"]]
    assert no_marks(written(h, server, report))


def test_item5_a_batch_frozen_before_the_policy_is_screened_before_it_is_sent(tmp_path):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", OMIT["named_secret"])])
    server = Server()
    server.down = True
    before = run(h, src, server, seat=OTHER, policy=None)          # frozen as written, the server away: nothing sent yet
    assert before.status() == "unreachable" and before.emitted == 2 and server.rows == {}
    server.down = False
    after = run(h, src, server, seat=OTHER)                        # the same seat, now under the policy
    assert after.status() == "held" and texts(server) == [CLEAN], "the clean item goes, the unscreened one is held"
    assert [x["code"] for x in after.context_held] == [sp.FROZEN] and manifests(server) == []
    [hold] = cw.sanitize_secret_holds(after.as_json()["secret_holds"])
    text = cw.secret_alert_text(OTHER, hold)
    assert hold["code"] == sp.FROZEN and "no omit entry releases a frozen record" in text and "Nothing releases this" in text
    assert "goes on only after an omit" not in text, "the alert must not ask for an omit that cannot release it"
    release(h, "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"]))
    assert run(h, src, server, seat=OTHER).status() == "held" and manifests(server) == [], "and an omit does not release it"
    assert not any("Zx9Kq2Lm8Pw4Rt6Y" in json.dumps(v) for v in server.rows.values())
    assert run(h, src, server, seat=OTHER).status() == "held", "and it stays held"


# ---- item 6: the turn-time bound ------------------------------------------------------------------------------------

FLOOR = NOW - timedelta(hours=1728)
#: The oldest turn that is still FROZEN at NOW: the freeze stops FREEZE_MARGIN_S short of the bound (oxxxxxx cf9e6e).
EDGE = FLOOR + timedelta(seconds=cu.FREEZE_MARGIN_S)


def _mixed(path):
    return write_lines(path, [
        said("u0", "exactly at the freeze edge", ts(EDGE)),
        said("u1", "one second inside the edge", ts(EDGE + timedelta(seconds=1))),
        said("u2", "one second too old", ts(FLOOR - timedelta(seconds=1))),
        said("u3", "a turn with no time at all", None),
        said("u4", "a turn with a time that is not one", "the day before yesterday"),
        call("a5", "T5", {"command": "an old call"}, ts(FLOOR - timedelta(hours=1))),
        result("u5", "T5", "its result arrived inside the bound", ts(FLOOR + timedelta(hours=1))),
        said("u6", "a turn of today", ts(NOW - timedelta(hours=2))),
    ], age_min=10)                                                 # the FILE is recent: its age decides nothing


def test_item6_turns_are_bounded_by_their_own_time_to_the_second(tmp_path):
    h = home(tmp_path, "b")
    src = _mixed(h / "a.jsonl")
    server = Server()
    report = run(h, src, server, f3=True, lean=True, max_backfill_h=1728.0)
    assert report.status() == "progressed" and report.secret_holds == []
    assert texts(server) == sorted(["exactly at the freeze edge", "one second inside the edge", "a turn of today"])
    everything = json.dumps(server.rows)
    assert "an old call" not in everything and "its result arrived" not in everything, "no old text in a kept exchange"
    sent = list(server.writes)
    assert run(h, src, server, f3=True, lean=True, max_backfill_h=1728.0).status() == "drained" and server.writes == sent
    # the same answer from a parser resumed from its checkpoint, and from the dry run (no store, no server)
    dry = secret_dry_run.dry_run([str(src)], BUILDER, "claude", max_backfill_h=1728.0, f3=True, now=NOW)
    assert (dry["items_written"], dry["skipped"].get("before_window"), dry["skipped"].get("no_time")) == (3, 2, 2)
    # A turn with no time, or with one that is not a time, is dropped by the dialect itself (no_time), for every seat.
    # Under the policy the last step refuses such a value too, whatever made it (a later dialect, a fault upstream):
    p = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, secret_policy_name=sp.POLICY)
    for bad in (None, "", "the day before yesterday", "2026-12-18", 7):
        p._push({"item": "user_text", "time": bad, "text": "x"})
    assert p.items == [] and [s[0] for s in p.skipped] == ["bad_time"] * 5
    plain = cp.ContextParser(OTHER, "claude", namespace=cu.NAMESPACE)
    plain._push({"item": "user_text", "time": "the day before yesterday", "text": "x"})
    assert len(plain.items) == 1, "CONTROL: without a policy that last step is as it was"


def test_item6_a_later_pass_never_lowers_the_bound_and_a_resumed_parser_drops_the_same_turns(tmp_path):
    p = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY)
    p.raise_floor(ts(FLOOR))
    p.raise_floor(ts(FLOOR - timedelta(days=30)))
    assert p.floor == ts(FLOOR)
    q = cp.ContextParser.from_state(json.loads(json.dumps(p.state())), namespace=cu.NAMESPACE, secret_policy_name=sp.POLICY)
    for rec in [said("u2", "one second too old", ts(FLOOR - timedelta(seconds=1))), said("u0", "exactly at the bound", ts(FLOOR))]:
        q.feed(rec)
    assert [i["text"] for i in q.items] == ["exactly at the bound"] and q.floor == ts(FLOOR)
    assert json.loads(json.dumps(p.state())) == cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True).state() | {
        "floor": ts(FLOOR)}, "the policy is not in the checkpoint: the same bytes with and without it"
    with pytest.raises(ValueError):
        cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, secret_policy_name="hold-omit-v0")


def test_item6_a_key_in_a_turn_the_bound_drops_holds_nothing_and_is_not_sent(tmp_path):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u0", HOLD["vendor_key"], ts(FLOOR - timedelta(days=3))),
                                      said("u1", "a turn of today", ts(NOW - timedelta(hours=2)))], age_min=10)
    server = Server()
    report = run(h, src, server, lean=True, max_backfill_h=1728.0)
    assert (report.status(), report.secret_holds) == ("progressed", []) and texts(server) == ["a turn of today"]
    assert omitted(server) == [] and no_marks(written(h, server, report))
    # CONTROL: the same key inside the bound holds
    c = home(tmp_path, "c")
    inside = run(c, write_lines(c / "a.jsonl", [said("u0", HOLD["vendor_key"], ts(FLOOR + timedelta(days=3)))], age_min=10),
                 Server(), lean=True, max_backfill_h=1728.0)
    assert inside.status() == "held" and [x["classes"] for x in inside.secret_holds] == [["vendor_key"]]


def test_item4_an_omit_does_not_lift_a_screen_that_could_not_run_only_a_screen_that_runs_does(tmp_path, monkeypatch):
    """A detector failure holds the batch until a successful recheck (the seat's own ruling, 9baf0f): the operator's
    omit entry changes nothing while the screen cannot run, and nothing is omitted unread."""
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", "A plain answer.")])
    server = Server()
    with monkeypatch.context() as broken:
        _break(broken, "timeout")
        [hold] = run(h, src, server).secret_holds
        release(h, "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"]))
        still = run(h, src, server)
        assert (still.status(), server.writes) == ("held", []) and [x["code"] for x in still.secret_holds] == [sp.UNAVAILABLE]
    recheck = run(h, src, server)                                  # the screen runs again: the batch is screened and goes
    assert (recheck.status(), recheck.secret_holds) == ("progressed", [])
    assert texts(server) == sorted([CLEAN, "A plain answer."]) and omitted(server) == []


def test_item4_a_missing_policy_alerts_once_per_worker_run_and_an_alert_counts_only_when_it_landed():
    hold = cw.sanitize_secret_holds([{"src": None, "gen": None, "batch": None, "code": sp.LOCAL_POLICY, "classes": [],
                                      "items": 0, "new": True}])
    seen, sent = {}, []
    send = lambda to, text: sent.append(text) or True               # noqa: E731
    ctx = {"secret_alert_to": "oxxxxxx"}
    assert [cw.alert_secret_holds(BUILDER, {}, ctx, hold, "nowhere", lambda line: None, send, seen) for _ in range(3)] == [1, 0, 0]
    assert len(sent) == 1 and sp.LOCAL_POLICY in sent[0]
    landed = '{"warning": "recipient_unavailable", "label": "oxxxxxx"}\r\n{\r\n  "key": "msg/1-kxxx-abc",\r\n  "status": "completed"\r\n}\r\n'
    assert cw.secret_alert_landed(landed) and cw.secret_alert_landed('{"key": "msg/1-kxxx-abc", "status": "completed"}')
    for not_landed in ("", "done", '{\n  "refused": "local path"\n}\n', '{\n  "key": "msg/1", "status": "failed"\n}', None,
                       '{\n  "status": "completed"\n}'):
        assert not cw.secret_alert_landed(not_landed)


# ---- item 7: a counts-only dry run with no effect at all ------------------------------------------------------------

def test_item7_the_dry_run_counts_and_touches_nothing(tmp_path, capsys):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", HOLD["jwt"]), said("u2", OMIT["named_secret"]),
                                      answer("a2", HOLD["vendor_key"]), said("u3", "another clean line")])
    before = sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in h.rglob("*"))
    assert secret_dry_run.main([str(src), "--seat", BUILDER, "--dialect", "claude"]) == 0
    out = capsys.readouterr().out
    got = json.loads(out)
    assert (got["files"], got["items"], got["items_written"], got["omitted_secret"], got["batches_held"]) == (1, 5, 2, 3, 1)
    assert got["hold_classes"] == {"jwt": 1, "vendor_key": 1} and got["policy"] == sp.POLICY
    assert sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in h.rglob("*")) == before, "no store, no file, no change"
    assert no_marks(out.encode()) and str(tmp_path) not in out
    assert secret_dry_run.dry_run([str(h / "missing.jsonl")], BUILDER, "claude")["files_unreadable"] == 1



def test_768_item5_a_log_only_alert_the_log_refused_is_not_marked_sent_and_is_tried_again(tmp_path):
    """No secret_alert_to: the log line is the whole alert. note() answers False when the log refused the line (the
    postbox's append does), and before this the batch was marked alerted all the same, so nobody ever heard of it."""
    SRC = "0123456789abcdef0123456789abcdef"
    KEY = SRC + "/1/3"
    store = tmp_path / "store"
    store.mkdir()
    ledger = store / cw.SECRET_HOLDS_FILE
    entry = {"code": sp.SECRET, "classes": ["vendor_key"], "items": 1, "since": 1.0, "alerted": False}
    ledger.write_text(json.dumps({KEY: entry}), encoding="utf-8")
    holds = cw.sanitize_secret_holds([{"src": SRC, "gen": 1, "batch": 3, "code": sp.SECRET, "classes": ["vendor_key"],
                                       "items": 1, "new": True}])
    lines = []
    refused = lambda line: bool(lines.append(line))                 # noqa: E731 - False: the log said no
    assert cw.alert_secret_holds(BUILDER, {}, {}, holds, str(store), refused, None, {}) == 0
    assert refused("x") is False and holds[0]["src"] == SRC, "CONTROL: the stand-in answers False, and the hold names a batch"
    assert json.loads(ledger.read_text(encoding="utf-8"))[KEY]["alerted"] is False and len(lines) == 2
    seen = {}
    assert cw.alert_secret_holds(BUILDER, {}, {}, holds, str(store), refused, None, seen) == 0 and seen == {}, (
        "and the same worker run tries again: nothing remembers a line that was never written")
    taken = lambda line: lines.append(line) or True                 # noqa: E731
    assert cw.alert_secret_holds(BUILDER, {}, {}, holds, str(store), taken, None, {}) == 1
    assert json.loads(ledger.read_text(encoding="utf-8"))[KEY]["alerted"] is True
    ledger.write_text(json.dumps({KEY: entry}), encoding="utf-8")
    assert cw.alert_secret_holds(BUILDER, {}, {}, holds, str(store), lambda line: None, None, {}) == 1, (
        "CONTROL: a note that answers nothing counts as written, as every caller before this had it")
    ledger.write_text(json.dumps({KEY: entry}), encoding="utf-8")
    sent = []
    assert cw.alert_secret_holds(BUILDER, {}, {"secret_alert_to": "oxxxxxx"}, holds, str(store), refused,
                                 lambda to, text: sent.append(to) or True, {}) == 1 and sent == ["oxxxxxx"], (
        "CONTROL: with a recipient the message decides, whatever the log did")


def test_768_item6_the_dry_run_reads_each_item_as_it_will_be_stored_and_counts_what_the_upload_omits(tmp_path):
    """The exchange of test_the_stored_form_of_an_item_...: the parser passes it, its stored form looks like a
    password, and the upload writes it as an omission. The dry run called it written."""
    src = write_lines(tmp_path / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "cat policy.cfg"}),
                                             result("u2", "t1", STORED_ONLY), said("u3", "and a turn after it")])
    got = secret_dry_run.dry_run([str(src)], BUILDER, "claude", f3=True, now=NOW)
    assert (got["items"], got["items_written"], got["omitted_secret"], got["stored_form_only"]) == (3, 2, 1, 1)
    assert (got["batches_held"], got["hold_classes"]) == (0, {}), "an OMIT class in the stored form: omitted, nothing held"
    server = Server()
    h = home(tmp_path, "b")
    run(h, write_lines(h / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "cat policy.cfg"}),
                                       result("u2", "t1", STORED_ONLY), said("u3", "and a turn after it")]), server, f3=True)
    assert [m["counts"]["omitted_secret"] for m in manifests(server)] == [got["omitted_secret"]], "as the upload counts it"
    clean = write_lines(tmp_path / "c.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "ls"}), result("u2", "t1", "ok\n")])
    got = secret_dry_run.dry_run([str(clean)], BUILDER, "claude", f3=True, now=NOW)
    assert (got["items_written"], got["omitted_secret"], got["stored_form_only"], got["screen_unavailable"]) == (2, 0, 0, 0), (
        "CONTROL: a clean exchange is written")


def test_768_item6_a_hold_class_only_the_stored_form_shows_is_a_held_batch_in_the_dry_run(tmp_path, monkeypatch):
    src = write_lines(tmp_path / "a.jsonl", [said("u1", CLEAN), answer("a1", "an answer whose stored form shows a key")])
    real = secret_dry_run._as_stored
    monkeypatch.setattr(secret_dry_run, "_as_stored",
                        lambda item: (("vendor_key",), ()) if "stored form shows a key" in json.dumps(item) else real(item))
    got = secret_dry_run.dry_run([str(src)], BUILDER, "claude", now=NOW)
    assert (got["items_written"], got["omitted_secret"], got["batches_held"], got["hold_classes"]) == (1, 1, 1, {"vendor_key": 1})
    monkeypatch.setattr(secret_dry_run, "_as_stored", lambda item: (_ for _ in ()).throw(sp.ScreenUnavailable("timeout")))
    got = secret_dry_run.dry_run([str(src)], BUILDER, "claude", now=NOW)
    assert got["screen_unavailable"] == 2 and got["items_written"] == 2, "a reading that cannot run is counted, not hidden"




def test_768_item6_one_part_of_a_longer_exchange_the_stored_form_flags_is_a_held_batch_whatever_the_class(tmp_path, monkeypatch):
    """The uploader does not rewrite one part of a longer exchange: the screen before the freeze refuses it, and that
    holds the batch even for an OMIT class. The dry run counts it so."""
    body = "".join("line %06d\n" % n for n in range(6000)) + "".join("more %06d\n" % n for n in range(6000))
    assert len(body.encode()) > 2 * cp.MAX_VALUE_BYTES
    src = write_lines(tmp_path / "a.jsonl", [said("u1", CLEAN), call("a1", "T1", {"command": "cat f"}), result("u2", "T1", body)])
    plain = secret_dry_run.dry_run([str(src)], BUILDER, "claude", f3=True, now=NOW)
    assert plain["batches_held"] == 0 and plain["stored_form_only"] == 0 and plain["items_written"] >= 3, "CONTROL: clean, several parts"
    monkeypatch.setattr(secret_dry_run, "_as_stored", lambda item: ((), ("named_secret",)) if item.get("part") == 2 else ((), ()))
    got = secret_dry_run.dry_run([str(src)], BUILDER, "claude", f3=True, now=NOW)
    assert (got["stored_form_only"], got["batches_held"], got["hold_classes"]) == (1, 1, {"named_secret": 1})
    assert got["items_written"] == plain["items_written"] - 1


# ---- issue #768: a tool call with a key is screened when it is read, not when it is flushed 24 h later ----------------

KEY_CALL = {"command": "curl -H 'Authorization: Bearer " + HOLD["vendor_key"] + "' https://example.invalid/"}


def test_768_a_tool_call_the_policy_flags_is_due_when_it_is_read_and_a_clean_one_waits():
    p = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY)
    p.feed(said("u1", CLEAN))
    p.feed(call("a1", "t1", {"command": "ls"}))
    assert len(p.tool_pending) == 1 and p.secret_holds == [] and len(p.items) == 1, "CONTROL: a clean call waits for its result"
    p.feed(call("a2", "t2", KEY_CALL))
    assert len(p.tool_pending) == 1, "the flagged call does not wait"
    assert [i.get("omitted_reason") for i in p.items] == [None, "secret"] and [c for _b, c in p.secret_holds] == [("vendor_key",)]
    p.feed(result("u3", "t2", "HTTP/1.1 200 OK\n"))
    assert [i.get("omitted_reason") for i in p.items] == [None, "secret", "secret"] and len(p.secret_holds) == 1, (
        "its result, when one comes, is omitted too, as it was while the two were one exchange; no second hold")
    assert "200 OK" not in json.dumps(p.items)
    p.feed(result("u3b", "t2", "HTTP/1.1 200 OK\n"))
    assert len(p.items) == 3 and p.skipped[-1][0] == "tool_duplicate_result", "and a second result for it is a duplicate"
    p.feed(result("u4", "t1", "a.txt\n"))
    assert p.tool_pending == [] and len(p.items) == 4 and p.items[3]["item"] == "tool_exchange", (
        "CONTROL: the clean call is joined to its result as before")
    assert HOLD["vendor_key"] not in json.dumps(p.items)
    restored = cp.ContextParser.from_state(json.loads(json.dumps(p.state())), namespace=cu.NAMESPACE, secret_policy_name=sp.POLICY)
    assert restored.tool_seen == p.tool_seen, "the checkpoint keeps the mark"
    q = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY)
    q.feed(call("b1", "t5", KEY_CALL))
    q.feed(result("u5", "t5", "it printed " + HOLD["jwt"]))
    assert [c for _b, c in q.secret_holds] == [("vendor_key",), ("jwt",)], "a key in the result holds as well"
    o = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY)
    o.feed(call("c1", "t6", {"note": json.dumps({"password": V})}))
    assert len(o.tool_pending) == 1 and o.items == [], "CONTROL: a call with only an OMIT class waits; it never held or alerted"
    plain = cp.ContextParser(OTHER, "claude", namespace=cu.NAMESPACE, f3=True)
    plain.feed(call("a2", "t2", KEY_CALL))
    assert len(plain.tool_pending) == 1 and plain.items == [], "CONTROL: without a policy every call waits, as before"



def test_768_a_call_with_a_key_and_no_usable_time_is_not_sent_early_so_its_hold_is_not_lost():
    """Sent early, such a call is dropped before its screen (no_time; under a policy a turn without a real time never
    goes), no hold is recorded, and its result would then be omitted with nobody told. It waits instead, and is
    screened with its result under the result's time, as before."""
    for stamp in ("", "not a time"):
        p = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY)
        p.feed(call("a1", "t1", KEY_CALL, stamp))
        assert len(p.tool_pending) == 1 and p.items == [] and p.tool_seen == [], "it waits: " + repr(stamp)
        p.feed(result("u2", "t1", "HTTP/1.1 200 OK\n"))
        assert [c for _b, c in p.secret_holds] == [("vendor_key",)] and [i.get("omitted_reason") for i in p.items] == ["secret"], (
            "joined to its result and held under the result's time: " + repr(stamp))
        assert p.tool_pending == [] and HOLD["vendor_key"] not in json.dumps(p.items)


def ag(step, rtype, **extra):
    return dict({"step_index": step, "source": "MODEL", "type": rtype, "status": "DONE", "created_at": T0}, **extra)


def ag_parser():
    return cp.ContextParser(BUILDER, "antigravity", namespace=cu.NAMESPACE, session_id="ag-768", f3=True,
                            secret_policy_name=sp.POLICY)


def test_768_an_antigravity_call_with_a_key_and_no_id_of_its_own_still_has_its_result_omitted():
    """Antigravity pairs a call that has no id of its own with its result by step: the call at place idx of planner step
    P has its result at step P + 1 + idx. Sent early for its key, the call had left tool_pending when the step was to
    be noted, so it was not noted, and the result went out as an ordinary exchange where the whole exchange was
    omitted before (GitHub Codex on #773 at e92820a7). The step is noted for such a call too."""
    p = ag_parser()
    p.feed(ag(2, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": KEY_CALL},
                                                 {"name": "read_file", "args": {"Path": "/x"}}]))
    assert [i.get("omitted_reason") for i in p.items] == ["secret"] and len(p.tool_pending) == 1, (
        "the flagged call went out when it was read, the clean one of the same line waits")
    assert [c for _b, c in p.secret_holds] == [("vendor_key",)]
    restored = cp.ContextParser.from_state(json.loads(json.dumps(p.state())), namespace=cu.NAMESPACE, secret_policy_name=sp.POLICY)
    assert restored.f3_dialect == p.f3_dialect and restored.tool_seen == p.tool_seen, "the checkpoint keeps the step and the mark"
    for q, before in ((p, 1), (restored, 0)):
        q.feed(ag(3, "GENERIC", content="HTTP/1.1 200 OK\n"))
        assert len(q.items) == before + 1 and q.items[-1].get("omitted_reason") == "secret", (
            "its result goes out at once and is omitted too, paired by step")
        assert "early" not in q.f3_dialect and "200 OK" not in json.dumps(q.items)
        q.feed(ag(4, "GENERIC", content="contents-x"))
        last = q.items[-1]
        assert q.tool_pending == [] and last["item"] == "tool_exchange" and last.get("omitted_reason") is None, (
            "CONTROL: the clean call of the same planner line is joined to its own result")
        assert "contents-x" in last["text"] and "steps" not in q.f3_dialect and len(q.items) == before + 2
    assert [i.get("omitted_reason") for i in p.items] == ["secret", "secret", None] and len(p.secret_holds) == 1
    assert HOLD["vendor_key"] not in json.dumps(p.items)
    # CONTROL: a result that came BEFORE its planner line was omitted already (the early queue hands it to the call)
    e = ag_parser()
    e.feed(ag(3, "GENERIC", content="HTTP/1.1 200 OK\n"))
    e.feed(ag(2, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": KEY_CALL}]))
    assert [i.get("omitted_reason") for i in e.items] == ["secret", "secret"] and "200 OK" not in json.dumps(e.items)
    # CONTROL: a call with an id of its own is paired by that id and needs no step
    x = ag_parser()
    x.feed(ag(2, "PLANNER_RESPONSE", tool_calls=[{"id": "call-A", "name": "run_command", "args": KEY_CALL}]))
    assert "steps" not in x.f3_dialect, "no step is kept for a call that has an id"
    x.feed(ag(3, "GENERIC", content="HTTP/1.1 200 OK\n", tool_call_id="call-A"))
    assert [i.get("omitted_reason") for i in x.items] == ["secret", "secret"] and "200 OK" not in json.dumps(x.items)
    # NOT CHANGED, and the same on main: the dialect drops every open step at the next planner line. On main the call
    # went out there with its result missing; here it went out when it was read. A result that comes after that line is
    # an ordinary exchange either way, screened on its own.
    late = ag_parser()
    late.feed(ag(2, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": KEY_CALL}]))
    late.feed(dict(ag(5, "PLANNER_RESPONSE", content="next line"), created_at=ts(NOW - timedelta(minutes=89))))
    assert "steps" not in late.f3_dialect
    late.feed(dict(ag(3, "GENERIC", content="HTTP/1.1 200 OK\n"), created_at=ts(NOW - timedelta(minutes=89))))
    late.flush_pending(everything=True)
    assert [(i["item"], i.get("omitted_reason")) for i in late.items] == [
        ("omitted", "secret"), ("assistant_text", None), ("tool_exchange", None)] and len(late.secret_holds) == 1
    # CONTROL: without a policy the call waits and the pair goes out as one exchange, as before
    plain = cp.ContextParser(OTHER, "antigravity", namespace=cu.NAMESPACE, session_id="ag-768", f3=True)
    plain.feed(ag(2, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": {"cmd": "ls"}}]))
    plain.feed(ag(3, "GENERIC", content="a.txt"))
    assert [i["item"] for i in plain.items] == ["tool_exchange"] and "a.txt" in plain.items[0]["text"]


def test_768_the_result_of_a_call_sent_early_is_screened_even_when_it_has_no_time_of_its_own():
    """The pair used to go out under the call's time. Sent on its own, a result with no usable time was dropped as
    no_time BEFORE its screen, so a key only in the result held and alerted nothing (GitHub Codex on #773 at 4392a39b).
    It goes out under the parser's newest record time, which is at or after its call's."""
    for stamp in (None, "not a time"):
        p = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY)
        p.feed(call("a1", "t1", KEY_CALL))
        p.feed(result("u2", "t1", "it printed " + HOLD["jwt"], stamp))
        assert [c for _b, c in p.secret_holds] == [("vendor_key",), ("jwt",)], "the key in the result holds too: " + repr(stamp)
        assert [i.get("omitted_reason") for i in p.items] == ["secret", "secret"] and "no_time" not in [s for s, _r in p.skipped]
        assert p.items[1]["time"] == T0 and HOLD["jwt"] not in json.dumps(p.items)
    q = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY)
    q.feed(call("a1", "t1", KEY_CALL))
    q.feed(result("u2", "t1", "it printed " + HOLD["jwt"], ts(NOW - timedelta(minutes=80))))
    assert q.items[1]["time"] == ts(NOW - timedelta(minutes=80)), "CONTROL: a result with a time of its own keeps it"


def _k_records(dialect, own_id, timed, where, result_first):
    call_args = KEY_CALL if where in ("call", "both") else {"command": "ls"}
    body = ("it printed " + HOLD["jwt"]) if where in ("result", "both") else "a.txt\n"
    if dialect == "claude":
        return [said("u1", CLEAN), call("a1", "t1", call_args), result("u2", "t1", body, T0 if timed else None)]
    c = dict({"name": "run_command", "args": call_args}, **({"id": "call-A"} if own_id else {}))
    r = ag(3, "GENERIC", content=body, **({"tool_call_id": "call-A"} if own_id else {}))
    if not timed:
        del r["created_at"]
    plan = ag(2, "PLANNER_RESPONSE", tool_calls=[c])
    return [r, plan] if result_first else [plan, r]


def _k_outcome(dialect, records, early):
    """What a parser under the policy writes and holds for the records. With early False the early send is switched
    off, and that is main's path: the call waits for its result and the two go out as one exchange."""
    p = cp.ContextParser(BUILDER, dialect, namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY,
                         **({"session_id": "ag-768"} if dialect == "antigravity" else {}))
    if not early:
        p._call_holds = lambda name, call_text: False
    for r in records:
        p.feed(r)
    p.flush_pending(everything=True)
    written = [(i["item"], i.get("text")) for i in p.items if i.get("omitted_reason") is None]
    return written, {c for _b, classes in p.secret_holds for c in classes}, json.dumps(p.items)


K_CASES = [(d, own, timed, where, first)
           for d, own in (("claude", True), ("antigravity", True), ("antigravity", False))
           for timed in (True, False) for where in ("call", "result", "both")
           for first in ((False, True) if d == "antigravity" else (False,))]


@pytest.mark.parametrize("dialect,own_id,timed,where,result_first", K_CASES,
                         ids=["%s-%s-%s-key_in_%s-%s" % (d, "id" if o else "noid", "timed" if t else "untimed", w,
                                                         "result_first" if f else "call_first") for d, o, t, w, f in K_CASES])
def test_768_every_path_of_a_call_sent_early_writes_what_main_writes_and_holds_at_least_its_classes(
        dialect, own_id, timed, where, result_first):
    """The rule for the "k" mark, case by case (30 cases): whether the call has an id of its own, whether its result
    has a usable time, whether the HOLD class is in the call, in the result or in both, in the Claude and the
    Antigravity dialect, and there with the result before or after its planner line. Sending the call when it is read
    must write exactly the items the waiting path writes, and hold at least the classes it holds."""
    records = _k_records(dialect, own_id, timed, where, result_first)
    written, classes, dump = _k_outcome(dialect, records, early=True)
    main_written, main_classes, _dump = _k_outcome(dialect, records, early=False)
    assert written == main_written, "the same items are written"
    assert classes >= main_classes, "no hold class of the waiting path is lost: %r against %r" % (classes, main_classes)
    assert HOLD["vendor_key"] not in dump and HOLD["jwt"] not in dump


def test_768_a_session_that_ends_on_a_tool_call_with_a_key_is_held_and_alerted_in_the_same_pass(tmp_path):
    """Before: the call waited for a result that never came, nothing was held and nobody was told until the idle
    flush, F3_IDLE_FLUSH_S = 24 h after the call."""
    assert cp.F3_IDLE_FLUSH_S == 24 * 3600
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", KEY_CALL)])
    server = Server()
    report = run(h, src, server, f3=True)
    assert report.status() == "held" and [(x["classes"], x["new"]) for x in report.secret_holds] == [(["vendor_key"], True)]
    assert server.writes == [] and HOLD["vendor_key"].encode() not in written(h, server, report)
    other = home(tmp_path, "c")
    server_c = Server()
    clean = run(other, write_lines(other / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "ls"})]), server_c, f3=True)
    assert clean.secret_holds == [] and CLEAN in texts(server_c), "CONTROL: a clean call at the end holds nothing; the turn before it goes"


def test_768_a_screen_that_cannot_run_when_a_call_is_read_is_not_a_clean_call(monkeypatch):
    p = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY)

    def cannot(texts, **kw):
        raise sp.ScreenUnavailable("timeout")
    monkeypatch.setattr(cp.secret_policy, "classify", cannot)
    with pytest.raises(sp.ScreenUnavailable):
        p.feed(call("a1", "t1", {"command": "ls"}))
    assert p.tool_pending == [] and p.items == [], "nothing is kept of a call the screen never read"



# ---- issue #768 (c): the effective mode per source; a policy seat's text-only source under --f3 is held ---------------

def _enrolled_text_only(tmp_path, name, **kw):
    h = home(tmp_path, name)
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN)])
    server = Server()
    first = run(h, src, server, **kw)
    assert first.secret_holds == [] and first.as_json()["source_modes"] == {"text_only": 1}, "CONTROL: enrolled without --f3"
    write_lines(h / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", KEY_CALL), result("u2", "t1", "ok\n"),
                                said("u3", "a later clean turn")])
    return h, src, server


def test_768_c_a_policy_seat_holds_a_source_that_would_resume_text_only_under_f3_and_alerts_once(tmp_path):
    """Before: the source went on text-only. Its tool output was not sent, the key in the call held nothing, nobody was
    told, and the later clean turn went out."""
    h, src, server = _enrolled_text_only(tmp_path, "b")
    before = len(server.writes)
    report = run(h, src, server, f3=True)
    assert report.status() == "held" and server.writes[before:] == []
    assert [(x["code"], x["batch"], x["classes"], x["new"]) for x in report.secret_holds] == [(sp.TEXT_ONLY, None, [], True)]
    assert report.as_json()["source_modes"] == {"text_only": 1} and len(report.f3_deferred) == 1
    holds, sent = cw.sanitize_secret_holds(report.as_json()["secret_holds"]), []
    assert cw.alert_secret_holds(BUILDER, {}, {"secret_alert_to": "oxxxxxx"}, holds, str(h / "store"), lambda line: None,
                                 lambda to, text: sent.append(text) or True, {}) == 1
    assert sp.TEXT_ONLY in sent[0] and "No omit entry lifts this" in sent[0] and no_marks(sent[0].encode())
    again = run(h, src, server, f3=True)
    assert (again.status(), [x["new"] for x in again.secret_holds], server.writes[before:]) == ("held", [False], []), (
        "held on every pass, alerted once")
    assert "a later clean turn" not in texts(server)



def test_768_c_a_held_text_only_source_goes_on_when_its_file_is_written_anew(tmp_path):
    """The alert says a new generation lifts the hold. The hold is therefore raised after the old generation's frozen
    batches are sent and after a rewritten file has opened its next generation, never before."""
    h, src, server = _enrolled_text_only(tmp_path, "b")
    held = run(h, src, server, f3=True)
    assert [x["code"] for x in held.secret_holds] == [sp.TEXT_ONLY]
    write_lines(h / "a.jsonl", [said("v1", "the file written anew, another first line"), call("b1", "t9", {"command": "ls"}),
                                result("v2", "t9", "a.txt\n")], age_min=10)
    reports = [cu.run_pass(cfg(h, src, f3=True), server, now=NOW + timedelta(hours=1, seconds=i)) for i in range(4)]
    [record] = [json.loads(p.read_text(encoding="utf-8")) for p in (h / "store").rglob("enrollment.json")]
    assert record["gen"] == 2, "the rewrite opened the next generation"
    assert all(sp.TEXT_ONLY not in [x["code"] for x in r.secret_holds] for r in reports[1:]), [r.as_json() for r in reports]
    assert "the file written anew, another first line" in texts(server)
    assert any(v.get("item") == "tool_exchange" for k, v in server.rows.items() if k.startswith("ctx/")), (
        "and the new generation runs with tool output")


def test_768_c_controls_no_policy_resumes_text_only_as_before_and_an_f3_source_is_counted_as_f3(tmp_path):
    h, src, server = _enrolled_text_only(tmp_path, "o", seat=OTHER, policy=None)
    report = run(h, src, server, seat=OTHER, policy=None, f3=True)
    assert report.secret_holds == [] and len(report.f3_deferred) == 1 and "a later clean turn" in texts(server), (
        "CONTROL: a seat without a policy goes on text-only, listed as deferred")
    assert report.as_json()["source_modes"] == {"text_only": 1}
    f = home(tmp_path, "f")
    server_f = Server()
    fresh = run(f, write_lines(f / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "ls"}), result("u2", "t1", "ok\n")]),
                server_f, f3=True)
    assert fresh.secret_holds == [] and fresh.f3_deferred == [] and fresh.as_json()["source_modes"] == {"f3": 1}, (
        "CONTROL: a source the policy seat enrolls with --f3 runs f3")


# ---- item 6, the other ways a turn reaches the server: a budgeted backfill, a tail lane, a delayed send --------------

def _long_mixed(path, n=12):
    recs = []
    for i in range(n):
        recs.append(said("o%d" % i, "old turn number %02d, well outside the bound" % i, ts(FLOOR - timedelta(days=1, minutes=i))))
        recs.append(said("n%d" % i, "new turn number %02d, inside the bound" % i, ts(FLOOR + timedelta(days=1, minutes=i))))
    return write_lines(path, recs, age_min=10)


def _until_drained(h, src, server, when=NOW, **kw):
    seen = []
    for _ in range(40):
        report = cu.run_pass(cfg(h, src, **kw), server, now=when)
        seen.append(report.status())
        assert report.secret_holds == [] and report.conflicts == [], report.as_json()
        if report.status() == "drained":
            return seen
    raise AssertionError("never drained: %s" % seen)


WANT = sorted("new turn number %02d, inside the bound" % i for i in range(12))


@pytest.mark.parametrize("how", ["one-pass", "backfill", "tail"])
def test_item6_the_bound_gives_the_same_turns_by_backfill_and_by_a_tail_lane(tmp_path, how):
    h = home(tmp_path, "b")
    src = _long_mixed(h / "a.jsonl")
    server = Server()
    kw = {"lean": True, "max_backfill_h": 1728.0, "batch_items": 4}
    if how == "backfill":
        kw["max_batches"] = 1                                      # one batch a pass: many passes, restarts between them
    if how == "tail":
        kw.update(tail_window_bytes=600, tail_threshold_bytes=600)   # the last bytes first, as a lane of their own
    passes = _until_drained(h, src, server, **kw)
    assert texts(server) == WANT, "exactly the turns inside the bound, whichever way they were read"
    assert not any("old turn" in json.dumps(v) for v in server.rows.values())
    if how == "backfill":
        assert len(passes) > 3, "CONTROL: it really took several passes"


def test_item6_a_frozen_item_that_ages_past_the_bound_before_it_is_sent_is_held_and_never_sent(tmp_path):
    """The bound is on what leaves the seat (the Builder's closure read 3bcbd6, gap 3): frozen inside it, sent late."""
    kw = dict(lean=True, max_backfill_h=1728.0)
    h = home(tmp_path, "b")
    src = _long_mixed(h / "a.jsonl")
    server = Server()
    server.down = True
    first = run(h, src, server, **kw)
    assert first.status() == "unreachable" and server.rows == {} and first.emitted == 12
    server.down = False
    late = cu.run_pass(cfg(h, src, **kw), server, now=NOW + timedelta(days=3))   # every frozen turn is 2 days past it
    assert (late.status(), server.rows, late.items_committed) == ("held", {}, 0)
    assert [(x["code"], x["batch"]) for x in late.secret_holds] == [(sp.AGED, 1)]
    text = cw.secret_alert_text(BUILDER, cw.sanitize_secret_holds(late.as_json()["secret_holds"])[0])
    assert sp.AGED in text and "never sent" in text and "stays held" in text and "omit entry" not in text
    # CONTROL: the same outage, over while the turns are still inside the bound: all of them go, and nothing older
    c = home(tmp_path, "c")
    src_c, server_c = _long_mixed(c / "a.jsonl"), Server()
    server_c.down = True
    assert run(c, src_c, server_c, **kw).status() == "unreachable"
    server_c.down = False
    _until_drained(c, src_c, server_c, when=NOW + timedelta(hours=12), **kw)
    assert texts(server_c) == WANT
    # to the second: frozen exactly at the bound and sent in that same second it goes; one second later it does not
    for name, delay, sent in (("e", cu.FREEZE_MARGIN_S, ["a turn exactly at the bound"]), ("f", cu.FREEZE_MARGIN_S + 1, [])):
        d = home(tmp_path, name)
        one = write_lines(d / "a.jsonl", [said("u0", "a turn exactly at the bound", ts(EDGE))], age_min=10)   # at the bound WHEN SENT
        srv = Server()
        srv.down = True
        assert run(d, one, srv, **kw).emitted == 1
        srv.down = False
        cu.run_pass(cfg(d, one, **kw), srv, now=NOW + timedelta(seconds=delay))
        assert texts(srv) == sent, delay


# ---- item 7, the worker: the policy reaches the uploader, one alert goes out, and the seat's mail state is untouched ---

import datetime as _dt  # noqa: E402


def _ident(tmp_path, name, policy):
    root = tmp_path / ("root_" + name)
    root.mkdir()
    pin = root / "rollout-2026-12-18T10-00-00-019a5b2c-0000-7d3e-9f10-aabbccddeeff.jsonl"
    pin.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    state = tmp_path / (name + "-state.json")
    state.write_text("{}", encoding="utf-8")
    (tmp_path / "client").mkdir(exist_ok=True)
    ctx = {"enabled": True, "seat": name, "dialect": "codex", "app_root": str(ROOT), "allowed_roots": [str(root)],
           "pins": [str(pin)]}
    if policy:
        ctx.update(secret_policy=policy, secret_alert_to="oxxxxxx", lean=True, max_backfill_h=1728)
    return {"name": name, "cli": "codex", "enabled": True, "python": sys.executable, "client": str(tmp_path / "client"),
            "state": str(state), "base_url": "http://127.0.0.1:6310", "context": ctx}


def _worker_pass(ident, tmp_path, statuses, notes, runner, seat_notes):
    return cw.run_seat_pass(
        ident, store_dir=str(tmp_path / ("st_" + ident["name"])),
        rate_controller=cw.RateController(probe_fn=lambda _u: True, now_fn=lambda: _dt.datetime(2026, 12, 18, 12, 0, tzinfo=_dt.timezone.utc)),
        box_enrolled_inodes={}, quarantined_seats=set(), missing_driver_logged=set(),
        set_status=lambda n, **k: statuses.setdefault(n, {}).update(k), note=notes.append, runner=runner, seat_notes=seat_notes)


def test_item7_the_worker_passes_the_policy_alerts_once_and_leaves_the_seats_mail_alone(tmp_path):
    ident = _ident(tmp_path, BUILDER, sp.POLICY)
    store = tmp_path / ("st_" + BUILDER)
    store.mkdir()
    src32 = "ab" * 16
    (store / cw.SECRET_HOLDS_FILE).write_text(json.dumps({src32 + "/1/1": {"code": sp.SECRET, "classes": ["jwt"], "items": 1,
                                                                            "since": 1.0, "alerted": False}}), encoding="utf-8")
    # the seat's own mail state, as a postbox keeps it: a spool with one message not yet delivered, and its cursor
    mail = tmp_path / "postbox"
    mail.mkdir()
    (mail / "seat.log").write_bytes(b'{"key": "msg/1-synthetic-000001", "body": "a pending synthetic message"}\n')
    (mail / "seat.log.offset.bank.json").write_text(json.dumps({"consumer": "codex:synthetic", "offset": 0}), encoding="utf-8")
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in mail.iterdir()}
    held = {"status": "held", "batches_committed": 0, "items_committed": 0, "context_held": [],
            "secret_holds": [{"src": src32, "gen": 1, "batch": 1, "code": sp.SECRET, "classes": ["jwt"], "items": 1, "new": True}]}
    calls = []

    def runner(argv, cwd, timeout_s, env=None):
        calls.append(list(argv))
        if "tools.meshy_node" in argv:
            return 0, '{\n  "key": "msg/2-alert-000002",\n  "status": "completed"\n}\n', ""
        return 3, json.dumps(held), ""

    statuses, notes, seat_notes = {}, [], {}
    out = _worker_pass(ident, tmp_path, statuses, notes, runner, seat_notes)
    upload = [c for c in calls if "tools.transcript_cards.context_upload" in c]
    sends = [c for c in calls if "tools.meshy_node" in c]
    assert out["outcome"] == "held" and len(upload) == 1 and len(sends) == 1
    assert upload[0][upload[0].index("--secret-policy") + 1] == sp.POLICY and "--lean" in upload[0]
    assert upload[0][upload[0].index("--max-backfill-h") + 1] == "1728.0"
    send = sends[0]
    assert send[send.index("--to") + 1] == "oxxxxxx" and send[send.index("--thread") + 1] == cw.SECRET_ALERT_THREAD
    body = send[send.index("--body") + 1]
    assert src32 in body and sp.SECRET in body and "jwt" in body and str(tmp_path) not in body
    assert statuses[BUILDER]["context_worker"] == "held" and statuses[BUILDER]["context_secret_holds"][0]["batch"] == 1
    assert json.loads((store / cw.SECRET_HOLDS_FILE).read_text(encoding="utf-8"))[src32 + "/1/1"]["alerted"] is True
    held["secret_holds"][0]["new"] = False                         # what the uploader prints once the ledger says alerted
    del calls[:]
    _worker_pass(ident, tmp_path, statuses, notes, runner, seat_notes)
    assert [c for c in calls if "tools.meshy_node" in c] == [], "the second pass sends no second alert"
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in mail.iterdir()} == before, (
        "the pending message, its spool and its cursor are byte for byte as they were: no skip, no duplicate")
    # CONTROL, another identity on the same box, no policy: no flag, and nothing is sent whatever the child prints
    other = _ident(tmp_path, OTHER, None)
    del calls[:]
    _worker_pass(other, tmp_path, statuses, notes, runner, {})
    assert all("--secret-policy" not in c for c in calls)


# ---- the Builder's closure read of 91fdfa8b (codex-oxxxxxx-cli 3bcbd6, oxxxxxx a39db5): its two blocking items --------

def test_item2_a_held_batch_stays_held_when_its_turn_ages_past_the_bound(tmp_path, monkeypatch):
    """Gap 1. A flagged turn exactly at the bound holds the batch; one second later the turn is past the bound and is no
    longer in the batch. Without a release the clean neighbour must still not go, on any later pass, whatever else
    happens to the screen in between."""
    kw = dict(lean=True, max_backfill_h=1728.0)

    def lines(path):
        return write_lines(path, [said("u0", HOLD["vendor_key"], ts(FLOOR)),
                                  said("u1", "a clean turn of today", ts(NOW - timedelta(hours=2)))], age_min=10)
    h = home(tmp_path, "b")
    src, server = lines(h / "a.jsonl"), Server()
    first = run(h, src, server, **kw)
    assert (first.status(), server.writes) == ("held", []) and [x["classes"] for x in first.secret_holds] == [["vendor_key"]]
    later = NOW + timedelta(seconds=1)
    second = cu.run_pass(cfg(h, src, **kw), server, now=later)
    assert (second.status(), server.writes, second.emitted, second.batches_committed, second.items_committed) == (
        "held", [], 0, 0, 0), "one second later, no release: nothing is frozen, nothing sent"
    [hold] = second.secret_holds
    assert (hold["code"], hold["classes"], hold["gen"], hold["batch"], hold["items"]) == (sp.SECRET, ["vendor_key"], 1, 1, 1)
    key = "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"])
    assert cu.run_pass(cfg(h, src, **kw), server, now=NOW + timedelta(days=2)).status() == "held" and server.writes == []
    with monkeypatch.context() as m:                              # a pass on which the screen cannot run
        m.setattr(sp.tc, "DETECTORS", [])
        broken = cu.run_pass(cfg(h, src, **kw), server, now=later)
        assert [x["code"] for x in broken.secret_holds] == [sp.UNAVAILABLE] and server.writes == []
    after = cu.run_pass(cfg(h, src, **kw), server, now=later)     # the screen runs again: the key's hold is still there
    assert (after.status(), server.writes) == ("held", []) and [x["code"] for x in after.secret_holds] == [sp.SECRET]
    assert json.loads((h / "store" / cu.SECRET_HOLDS).read_text(encoding="utf-8"))[key]["key"]["classes"] == ["vendor_key"]
    release(h, key)
    freed = cu.run_pass(cfg(h, src, **kw), server, now=later)
    assert (freed.status(), freed.secret_holds) == ("progressed", []) and texts(server) == ["a clean turn of today"]
    assert key not in json.loads((h / "store" / cu.SECRET_HOLDS).read_text(encoding="utf-8")), "frozen: resolved"
    assert no_marks(written(h, server, first, second, broken, after, freed))
    # CONTROL (item 6 as before): a file first seen when the turn is already past the bound was never held
    c = home(tmp_path, "c")
    server_c = Server()
    fresh = cu.run_pass(cfg(c, lines(c / "a.jsonl"), **kw), server_c, now=later)
    assert (fresh.status(), fresh.secret_holds) == ("progressed", []) and texts(server_c) == ["a clean turn of today"]


@pytest.mark.parametrize("bad", ["{not json", "[]", '{"x": '], ids=["not-json", "a-list", "cut-short"])
def test_item2_a_hold_ledger_that_cannot_be_read_holds_the_batch_and_is_never_written_over(tmp_path, bad):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", "A plain answer.")])
    (h / "store").mkdir()
    ledger = h / "store" / cu.SECRET_HOLDS
    ledger.write_text(bad, encoding="utf-8")
    server = Server()
    report = run(h, src, server)
    assert (report.status(), server.writes, report.emitted) == ("held", [], 0), "a hold may be recorded in it: nothing goes"
    assert [x["code"] for x in report.secret_holds] == [sp.UNAVAILABLE] and ledger.read_text(encoding="utf-8") == bad
    holds, seen, sent = cw.sanitize_secret_holds(report.as_json()["secret_holds"]), {}, []
    for _ in range(3):                                            # three passes of one worker run: one alert
        cw.alert_secret_holds(BUILDER, {}, {"secret_alert_to": "oxxxxxx"}, holds, str(h / "store"), lambda line: None,
                              lambda to, text: sent.append(text) or True, seen)
    assert len(sent) == 1 and ledger.read_text(encoding="utf-8") == bad
    ledger.unlink()
    assert run(h, src, server).status() == "progressed" and texts(server) == sorted([CLEAN, "A plain answer."])


def test_item4_the_inventory_is_the_loaders_whole_list_and_the_three_lists_do_not_overlap():
    names = [name for name, _rx in sp.tc.DETECTORS]
    assert sp.EXPECTED_CLASSES == set(names) and len(names) == len(set(names)) == 27, (
        "a class added to the loader is sorted into one of the three lists in the same change")
    assert not (sp.HOLD_CLASSES & sp.OMIT_CLASSES) and not (sp.DEFAULT_HOLD_CLASSES & (sp.HOLD_CLASSES | sp.OMIT_CLASSES))
    assert {"quoted_code", "opaque_token", "otp_or_pin", "pairing_code", "auth_scheme_value"} <= sp.DEFAULT_HOLD_CLASSES


@pytest.mark.parametrize("missing", sorted(name for name, _rx in sp.tc.DETECTORS))    # = EXPECTED_CLASSES, see the test above
def test_item4_any_class_missing_from_the_inventory_holds_a_clean_batch(tmp_path, monkeypatch, missing):
    """Gap 2. With one class absent, credential-shaped text only that class knows would pass both screens: so no
    screen with a class missing may admit anything, a clean batch included, at the freeze or at a retry."""
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", "A plain answer.")])
    server = Server()
    with monkeypatch.context() as m:
        m.setattr(sp.tc, "DETECTORS", [x for x in sp.tc.DETECTORS if x[0] != missing])
        report = run(h, src, server)
        assert (report.status(), server.writes, report.emitted, report.batches_committed) == ("held", [], 0, 0), missing
        [hold] = report.secret_holds
        assert (hold["code"], hold["classes"], hold["new"]) == (sp.UNAVAILABLE, [], True)
        assert so.policy_refusal({"kind": "item", "item": "user", "text": CLEAN}, sp.POLICY) == sp.UNAVAILABLE, (
            "a frozen record about to be sent is refused the same way")
        with pytest.raises(sp.ScreenUnavailable):
            sp.classify([CLEAN])
        sent = []
        assert cw.alert_secret_holds(BUILDER, {}, {"secret_alert_to": "oxxxxxx"}, cw.sanitize_secret_holds(report.as_json()["secret_holds"]),
                                     str(h / "store"), lambda line: None, lambda to, text: sent.append(text) or True) == 1
        assert run(h, src, server).secret_holds[0]["new"] is False, "one alert"
        assert "an omit entry does not lift" in sent[0] and "run on it successfully" in sent[0] and CLEAN not in sent[0]
    assert run(h, src, server).status() == "progressed" and texts(server) == sorted([CLEAN, "A plain answer."]), (
        "CONTROL: the whole inventory back, the same batch goes, with no omit entry")


def test_item4_the_alert_says_what_lifts_each_kind_of_hold():
    def text(code):
        return cw.secret_alert_text(BUILDER, {"src": "ab" * 16, "gen": 1, "batch": 2, "code": code, "classes": [], "items": 0})
    assert "after an omit entry for this batch AND a screen that then runs" in text(sp.SECRET)
    assert "omit entry does not lift" in text(sp.UNAVAILABLE) and "after an omit entry" not in text(sp.UNAVAILABLE)
    assert "Nothing releases this" in text(sp.AGED) and "omit" not in text(sp.AGED)
    assert "after its cause is fixed" in text(sp.LOCAL_POLICY) and "omit" not in text(sp.LOCAL_POLICY)
    assert "no omit entry releases a frozen record" in text(sp.FROZEN) and "after an omit" not in text(sp.FROZEN)


# ---- the independent read of 91fdfa8b (oxxxxxx 57441a): escaped JSON, HOLD over OMIT, an omit and a later key ---------
# Its tests, taken in: they run the CODEX dialect (f3, lean, 1728 h), which is what the seat runs.

PW = "Wint3r" + "2026x9"
AWSV = "Ab3dEf6h/" + "Jk9mNp2Qr5t/" + "Vw8yZa1Cd4fGh7jKm0P"   # 40 of the AWS secret alphabet; the slashes keep opaque_token off it
SID = "019a5b2c-0000-7d3e-9f10-aabbccddeeff"


def ccfg(h, src, **kw):
    return cu.Config(seat=BUILDER, dialect="codex", store_dir=h / "store", sources=[str(src)],
                     secret_policy=sp.POLICY, f3=True, lean=True, max_backfill_h=1728.0, **kw)


def meta(stamp=T0):
    return {"type": "session_meta", "timestamp": stamp, "payload": {"id": SID}}


def fcall(cid, args, stamp=T0):
    return {"type": "response_item", "timestamp": stamp,
            "payload": {"type": "function_call", "name": "shell", "arguments": args, "call_id": cid}}


def fout(cid, out, stamp=T0):
    return {"type": "response_item", "timestamp": stamp, "payload": {"type": "function_call_output", "call_id": cid, "output": out}}


def umsg(text, stamp=T0):
    return {"type": "response_item", "timestamp": stamp,
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}


def rollout(h, records, age_min=60):
    return write_lines(h / ("rollout-2026-12-18T10-00-00-%s.jsonl" % SID), records, age_min=age_min)


def blob(server):
    return json.dumps(server.rows, ensure_ascii=False)


def test_codex_control_a_key_in_a_tool_call_holds_and_a_clean_exchange_goes(tmp_path):
    h = home(tmp_path, "b")
    src = rollout(h, [meta(), umsg(CLEAN), fcall("c1", json.dumps({"command": ["bash", "-lc", "echo " + HOLD["jwt"]]})),
                      fout("c1", "Exit code: 0\nOutput:\nok\n")])
    server = Server()
    report = cu.run_pass(ccfg(h, src), server, now=NOW)
    assert report.status() == "held" and server.writes == [] and [x["classes"] for x in report.secret_holds] == [["jwt"]]
    c = home(tmp_path, "c")
    server_c = Server()
    clean = cu.run_pass(ccfg(c, rollout(c, [meta(), umsg(CLEAN), fcall("c1", json.dumps({"command": ["bash", "-lc", "ls"]})),
                                            fout("c1", "Exit code: 0\nOutput:\nnotes.txt\n")])), server_c, now=NOW)
    assert clean.secret_holds == [] and "notes.txt" in blob(server_c) and CLEAN in blob(server_c)


@pytest.mark.parametrize("shape", ["plain_text_output", "json_output"])
def test_codex_an_escaped_json_password_in_a_tool_result_is_not_sent(tmp_path, shape):
    """A secrets-manager read prints its SecretString as JSON inside a JSON string: the quotes arrive escaped. Whether
    Codex wraps the output as text or as JSON, the escaped form is what the screens read."""
    stdout = '{"SecretString": "{\\"username\\":\\"app\\",\\"password\\":\\"' + PW + '\\"}"}\n'
    out = ("Exit code: 0\nOutput:\n" + stdout) if shape == "plain_text_output" else json.dumps(
        {"output": stdout, "metadata": {"exit_code": 0}})
    h = home(tmp_path, "b")
    src = rollout(h, [meta(), umsg(CLEAN), fcall("c1", json.dumps({"command": ["bash", "-lc", "get-secret"]})), fout("c1", out)])
    server = Server()
    report = cu.run_pass(ccfg(h, src), server, now=NOW)
    assert server.writes and CLEAN in blob(server), "control: the pass did send the clean message"
    assert PW not in blob(server) and omitted(server) == ["secret"] and report.secret_holds == [], "omitted, and counted"
    assert no_marks(written(h, server, report))


def test_codex_an_escaped_json_aws_secret_in_a_tool_result_holds(tmp_path):
    stdout = '{"SecretString": "{\\"aws_secret_access_key\\":\\"' + AWSV + '\\"}"}\n'
    h = home(tmp_path, "b")
    src = rollout(h, [meta(), umsg(CLEAN), fcall("c1", json.dumps({"command": ["bash", "-lc", "get-secret"]})),
                      fout("c1", "Exit code: 0\nOutput:\n" + stdout)])
    server = Server()
    report = cu.run_pass(ccfg(h, src), server, now=NOW)
    assert (report.status(), server.writes) == ("held", []) and [x["classes"] for x in report.secret_holds] == [["aws_secret_label"]]
    assert AWSV.encode() not in written(h, server, report)


def test_escaped_json_in_plain_dialogue_and_how_many_layers_are_undone():
    inner = json.dumps({"password": PW})
    layers = [inner]
    for _ in range(4):
        layers.append(json.dumps(layers[-1])[1:-1])              # one more layer of escaping each
    assert sp.classify([layers[0]])[1] == ("password_assignment",) or "password_assignment" in sp.classify([layers[0]])[1]
    for depth in (1, 2, 3):
        hold, omit = sp.classify(["he said: " + layers[depth]])
        assert "password_assignment" in omit, "escaped %d times" % depth
    assert sp.classify(["he said: " + layers[4]]) == ((), ()), "four layers: past what is undone (named in the PR text)"
    assert "aws_secret_label" in sp.classify(['x \\u0022aws_secret_access_key\\u0022:\\u0022' + AWSV + '\\u0022'])[0], "\\u0022 is a quote too"
    assert sp._unescaped("no escapes here") == ["no escapes here"]
    assert so.policy_refusal({"kind": "item", "item": "user", "text": "he said: " + layers[2]}, sp.POLICY) == sp.SECRET, (
        "the screen before the freeze and before a send reads the same forms")


def test_codex_hold_wins_when_the_raw_text_has_an_omit_class_and_only_the_decoded_strings_a_hold_class(tmp_path):
    inner = json.dumps({"aws_secret_access_key": AWSV})          # one layer down: its quotes are escaped in the raw text
    out = json.dumps({"output": "DB_PASSWORD=" + PW + "\n" + inner, "metadata": {"exit_code": 0}})
    h = home(tmp_path, "b")
    src = rollout(h, [meta(), umsg(CLEAN), fcall("c1", json.dumps({"command": ["bash", "-lc", "cat cfg"]})), fout("c1", out)])
    server = Server()
    report = cu.run_pass(ccfg(h, src), server, now=NOW)
    assert (report.status(), server.writes) == ("held", []), "HOLD wins over OMIT: the batch is held, not just the item omitted"
    assert "aws_secret_label" in report.secret_holds[0]["classes"]
    assert AWSV.encode() not in written(h, server, report) and PW.encode() not in written(h, server, report)


def test_one_screen_over_raw_and_decoded_strings_so_a_hold_class_only_in_the_decoded_ones_holds(tmp_path, monkeypatch):
    """The same, with the escape handling taken out of the picture: the HOLD class is visible ONLY to a detector that
    reads the decoded strings, the OMIT class is in the raw text. Two screens in a row stopped at the first."""
    monkeypatch.setattr(sp, "UNESCAPE_LAYERS", 0)
    body = json.dumps([{"type": "text", "text": "DB_PASSWORD=" + PW}, {"type": "text", "text": json.dumps({"aws_secret_access_key": AWSV})}])
    assert sp.classify([body]) == ((), ("password_assignment",)), "raw, with no unescaping: the OMIT class only"
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "cat cfg"}),
                                      result("u2", "t1", [{"type": "text", "text": "DB_PASSWORD=" + PW},
                                                          {"type": "text", "text": json.dumps({"aws_secret_access_key": AWSV})}])])
    report = run(h, src, Server(), f3=True)
    assert report.status() == "held" and "aws_secret_label" in report.secret_holds[0]["classes"]


def test_json_too_deep_to_walk_is_a_screen_that_could_not_run(tmp_path):
    deep = "[" * 200000 + "]" * 200000
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "make-deep"}), result("u2", "t1", deep)])
    server = Server()
    report = run(h, src, server, f3=True)
    assert (report.status(), server.writes) == ("held", []) and [x["code"] for x in report.secret_holds] == [sp.UNAVAILABLE]


def test_item2_an_omit_does_not_release_a_key_that_joins_the_batch_after_it(tmp_path):
    """P2-2. Batch 1 is held for one jwt and the operator saves the omit. Before the next pass a vendor key lands in
    the same, still unfrozen batch. The omit answered the first alert: the batch stays held, the new hold is alerted,
    and it stays held on every pass until the omit is saved again."""
    h = home(tmp_path, "b")
    first_lines = [said("u1", CLEAN), answer("a1", HOLD["jwt"])]
    src = write_lines(h / "a.jsonl", first_lines)
    server = Server()

    def at(minutes):
        return cu.run_pass(cfg(h, src), server, now=NOW + timedelta(minutes=minutes))
    first = at(0)
    [hold] = first.secret_holds
    assert first.status() == "held" and (hold["classes"], hold["batch"], hold["items"]) == (["jwt"], 1, 1)
    key = "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"])
    assert cw.alert_secret_holds(BUILDER, {}, {}, cw.sanitize_secret_holds(first.as_json()["secret_holds"]), str(h / "store"),
                                 lambda line: None, lambda to, text: True) == 1
    release(h, key, when=NOW + timedelta(minutes=10))
    write_lines(h / "a.jsonl", first_lines + [answer("a2", "now " + HOLD["vendor_key"], ts(NOW - timedelta(minutes=70)))])
    second = at(20)
    assert (second.status(), server.writes) == ("held", [])
    assert [(x["classes"], x["items"], x["new"]) for x in second.secret_holds] == [(["jwt", "vendor_key"], 2, True)], (
        "what holds the batch changed: alerted again")
    third = at(21)
    assert (third.status(), server.writes) == ("held", []), "and not released one pass later by the old omit"
    release(h, key, when=NOW + timedelta(minutes=30))             # the operator answers the second alert
    freed = at(31)
    assert (freed.status(), freed.secret_holds) == ("progressed", []) and texts(server) == [CLEAN]
    assert omitted(server) == ["secret", "secret"] and no_marks(written(h, server, first, second, third, freed))
    # CONTROL: nothing joins: the first omit releases the batch as before
    c = home(tmp_path, "c")
    src_c, server_c = write_lines(c / "a.jsonl", first_lines), Server()
    [hold_c] = cu.run_pass(cfg(c, src_c), server_c, now=NOW).secret_holds
    release(c, "%s/%s/%s" % (hold_c["src"], hold_c["gen"], hold_c["batch"]), when=NOW + timedelta(minutes=10))
    assert cu.run_pass(cfg(c, src_c), server_c, now=NOW + timedelta(minutes=20)).status() == "progressed"


# ---- the Builder's two blocking cases again, in its own configuration: codex, f3, lean, 1728 h ------------------------

def test_codex_a_held_batch_stays_held_when_its_turn_ages_past_the_bound(tmp_path):
    h = home(tmp_path, "b")
    src = rollout(h, [meta(ts(FLOOR)), umsg("please use " + HOLD["vendor_key"], ts(FLOOR)),
                      umsg("a clean turn of today", ts(NOW - timedelta(hours=2)))], age_min=10)
    server = Server()
    first = cu.run_pass(ccfg(h, src), server, now=NOW)
    assert (first.status(), server.writes) == ("held", []) and [x["classes"] for x in first.secret_holds] == [["vendor_key"]]
    later = cu.run_pass(ccfg(h, src), server, now=NOW + timedelta(seconds=1))
    assert (later.status(), server.writes, later.emitted, later.batches_committed) == ("held", [], 0, 0), (
        "one second later the flagged turn is past the bound; with no release nothing is committed or sent")
    [hold] = later.secret_holds
    release(h, "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"]))
    freed = cu.run_pass(ccfg(h, src), server, now=NOW + timedelta(hours=2))
    assert freed.status() == "progressed" and "a clean turn of today" in blob(server) and no_marks(written(h, server, first, later, freed))


@pytest.mark.parametrize("missing", ["quoted_code", "opaque_token", "otp_or_pin", "pairing_code", "auth_scheme_value", "jwt"])
def test_codex_a_class_missing_from_the_inventory_holds_a_clean_batch(tmp_path, monkeypatch, missing):
    h = home(tmp_path, "b")
    src = rollout(h, [meta(), umsg(CLEAN), fcall("c1", json.dumps({"command": ["bash", "-lc", "ls"]})), fout("c1", "Exit code: 0\nOutput:\nok\n")])
    server = Server()
    with monkeypatch.context() as m:
        m.setattr(sp.tc, "DETECTORS", [x for x in sp.tc.DETECTORS if x[0] != missing])
        report = cu.run_pass(ccfg(h, src), server, now=NOW)
        assert (report.status(), server.writes, report.emitted) == ("held", [], 0)
        assert [(x["code"], x["new"]) for x in report.secret_holds] == [(sp.UNAVAILABLE, True)]
    assert cu.run_pass(ccfg(h, src), server, now=NOW).status() == "progressed" and CLEAN in blob(server)


def test_item7_the_dry_run_screens_a_tool_call_that_never_got_its_result(tmp_path):
    """GitHub Codex on #766: a transcript that ends on a tool call is not clear because nothing answered the call."""
    src = write_lines(tmp_path / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "echo " + HOLD["vendor_key"]})])
    got = secret_dry_run.dry_run([str(src)], BUILDER, "claude", f3=True, now=NOW)
    assert (got["batches_held"], got["hold_classes"], got["omitted_secret"]) == (1, {"vendor_key": 1}, 1)
    clean = write_lines(tmp_path / "b.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "ls"})])
    got = secret_dry_run.dry_run([str(clean)], BUILDER, "claude", f3=True, now=NOW)
    assert (got["batches_held"], got["omitted_secret"], got["items_written"]) == (0, 0, 2), "CONTROL: the clean call is counted as written"
    assert not [p for p in tmp_path.iterdir() if p.name not in ("a.jsonl", "b.jsonl")], "and nothing is written"


def test_item2_a_second_screen_refusal_leaves_the_keys_record_and_the_omit_given_for_it_standing(tmp_path, monkeypatch):
    """The second screen's refusal is a hold of its own kind (no release lifts it while it lasts). It must not rewrite
    what the key's hold was, or the omit the operator gave for that key would count as given before a 'new' hold."""
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", HOLD["jwt"])])
    server = Server()

    def at(minutes):
        return cu.run_pass(cfg(h, src), server, now=NOW + timedelta(minutes=minutes))
    [hold] = at(0).secret_holds
    key = "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"])
    release(h, key, when=NOW + timedelta(minutes=10))

    def refuse(*a, **kw):
        raise so.AdmissionError(sp.SECRET)
    with monkeypatch.context() as m:
        m.setattr(cu, "freeze_screened", refuse)
        refused = at(20)
        assert (refused.status(), server.writes) == ("held", [])
        assert [(x["code"], x["classes"], x["items"]) for x in refused.secret_holds] == [(sp.SECRET, [], 0)]
    record = json.loads((h / "store" / cu.SECRET_HOLDS).read_text(encoding="utf-8"))[key]["key"]
    assert (record["classes"], record["items"], record["since"]) == (["jwt"], 1, NOW.timestamp()), "the key's record is as it was"
    assert at(21).status() == "progressed" and texts(server) == [CLEAN], "the screens agree again: the omit for the jwt stands"


# ---- the Builder's second closure read (codex-oxxxxxx-cli, round 2 of 0f78bbd1): a hold must not hang on a write -------

def _failing_writes(monkeypatch, when):
    """cu._write_json raising OSError for the writes that when(path, value) picks; returns the list of refused writes."""
    real, refused = cu._write_json, []

    def write(path, value):
        if when(path, value):
            refused.append(path.name)
            raise OSError("synthetic: the disk said no")
        return real(path, value)
    monkeypatch.setattr(cu, "_write_json", write)
    return refused


def _boundary_rollout(h):
    return rollout(h, [meta(ts(FLOOR)), umsg("please use " + HOLD["vendor_key"], ts(FLOOR)),
                       umsg("a clean turn of today", ts(NOW - timedelta(hours=2)))], age_min=10)


@pytest.mark.parametrize("fails", ["once", "on-every-pass"])
def test_codex_a_hold_survives_a_hold_ledger_that_could_not_be_written(tmp_path, monkeypatch, fails):
    """Its case: codex, f3, lean, 1728 h; a flagged turn at the bound and a newer clean neighbour; the first write of
    the hold ledger fails. One second later the turn is past the bound, nothing records the hold, and no omit was
    given: the clean neighbour must still not go. The hold is decided from the turn's own time."""
    h = home(tmp_path, "b")
    src, server = _boundary_rollout(h), Server()
    with monkeypatch.context() as m:
        refused = _failing_writes(m, lambda path, value: path.name == cu.SECRET_HOLDS)
        first = cu.run_pass(ccfg(h, src), server, now=NOW)
        assert (first.status(), server.writes) == ("held", []) and refused == [cu.SECRET_HOLDS]
        assert not (h / "store" / cu.SECRET_HOLDS).exists(), "nothing records the hold"
        if fails == "on-every-pass":
            for later in (timedelta(seconds=1), timedelta(days=2)):
                again = cu.run_pass(ccfg(h, src), server, now=NOW + later)
                assert (again.status(), server.writes, again.emitted, again.batches_committed) == ("held", [], 0, 0), later
            key = "%s/%s/%s" % tuple(again.secret_holds[0][k] for k in ("src", "gen", "batch"))
            release(h, key, when=NOW + timedelta(days=3))
            assert cu.run_pass(ccfg(h, src), server, now=NOW + timedelta(days=4)).status() == "held" and server.writes == [], (
                "an omit cannot release a hold that is on no record: fail closed")
    second = cu.run_pass(ccfg(h, src), server, now=NOW + timedelta(days=5))     # writes work again; no omit that counts
    assert (second.status(), server.writes, second.emitted, second.batches_committed) == ("held", [], 0, 0)
    [hold] = second.secret_holds
    assert (hold["code"], hold["classes"], hold["items"]) == (sp.SECRET, ["vendor_key"], 1)
    release(h, "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"]), when=NOW + timedelta(days=6))
    freed = cu.run_pass(ccfg(h, src), server, now=NOW + timedelta(days=7))
    assert freed.status() == "progressed" and "a clean turn of today" in blob(server)
    assert no_marks(written(h, server, first, second, freed))


def test_the_floor_a_hold_is_measured_from_is_on_record_before_anything_is_read(tmp_path, monkeypatch):
    h = home(tmp_path, "b")
    src, server = _boundary_rollout(h), Server()
    with monkeypatch.context() as m:
        refused = _failing_writes(m, lambda path, value: path.name == "enrollment.json" and "hold_floor" in value)
        stopped = cu.run_pass(ccfg(h, src), server, now=NOW)
        assert (stopped.status(), server.writes, stopped.emitted) == ("held", [], 0) and refused == ["enrollment.json"]
        assert [(x["code"], x["src"]) for x in stopped.secret_holds] == [(sp.UNAVAILABLE, None)], "the lane was not read"
    first = cu.run_pass(ccfg(h, src), server, now=NOW)
    assert first.status() == "held" and [x["classes"] for x in first.secret_holds] == [["vendor_key"]]
    [record] = [json.loads(p.read_text(encoding="utf-8")) for p in (h / "store").rglob("enrollment.json")]
    assert record["hold_floor"] == ts(FLOOR), "the bound of the pass that first read the lane"
    key = "%s/%s/%s" % tuple(first.secret_holds[0][k] for k in ("src", "gen", "batch"))
    release(h, key)
    assert cu.run_pass(ccfg(h, src), server, now=NOW + timedelta(hours=2)).status() == "progressed"
    [record] = [json.loads(p.read_text(encoding="utf-8")) for p in (h / "store").rglob("enrollment.json")]
    assert record["hold_floor"] == ts(FLOOR + timedelta(hours=2)), "a freeze with nothing held behind it moves it on"
    # CONTROL, item 6 as before: a key in a turn already past the bound when the lane is first read holds nothing
    c = home(tmp_path, "c")
    old = rollout(c, [meta(ts(FLOOR - timedelta(days=3))), umsg("please use " + HOLD["vendor_key"], ts(FLOOR - timedelta(days=3))),
                      umsg("a clean turn of today", ts(NOW - timedelta(hours=2)))], age_min=10)
    server_c = Server()
    fresh = cu.run_pass(ccfg(c, old), server_c, now=NOW)
    assert (fresh.status(), fresh.secret_holds) == ("progressed", []) and "a clean turn of today" in blob(server_c)
    # and a record whose floor is no time at all holds for every dropped turn, rather than for none
    d = home(tmp_path, "d")
    old_d = rollout(d, [meta(ts(FLOOR - timedelta(days=3))), umsg("please use " + HOLD["vendor_key"], ts(FLOOR - timedelta(days=3))),
                        umsg("a clean turn of today", ts(NOW - timedelta(hours=2)))], age_min=10)
    with monkeypatch.context() as m:
        _failing_writes(m, lambda path, value: path.name == "enrollment.json" and "hold_floor" in value)
        cu.run_pass(ccfg(d, old_d), Server(), now=NOW)                      # enrolled, floor not yet on record
    [path] = list((d / "store").rglob("enrollment.json"))
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["hold_floor"] = "last tuesday"
    path.write_text(json.dumps(damaged), encoding="utf-8")
    assert cu.run_pass(ccfg(d, old_d), Server(), now=NOW).status() == "held"


def test_a_turn_past_the_bound_when_its_batch_first_comes_up_holds_nothing_in_that_pass_or_the_next(tmp_path, monkeypatch):
    """Batch 1 is held by a key and released an hour later. Batch 2 behind it was never up before; by then its flagged
    turn is past the bound. Batch 1's freeze moves the floor on, for the rest of that pass too: the turn is dropped
    and holds nothing (item 6), in that pass and in the next, whether or not a hold of it could have been written."""
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [
        said("k1", HOLD["jwt"], ts(FLOOR + timedelta(hours=5))), said("c1", "clean one", ts(NOW - timedelta(hours=3))),
        said("k2", HOLD["vendor_key"], ts(FLOOR + timedelta(minutes=30))), said("c2", "clean two", ts(NOW - timedelta(hours=2)))],
        age_min=10)
    server = Server()
    kw = dict(lean=True, max_backfill_h=1728.0, batch_items=2)

    def at(delta):
        return cu.run_pass(cfg(h, src, **kw), server, now=NOW + delta)
    first = at(timedelta(0))
    assert [(x["batch"], x["classes"]) for x in first.secret_holds] == [(1, ["jwt"])] and server.writes == []
    release(h, "%s/%s/1" % (first.secret_holds[0]["src"], first.secret_holds[0]["gen"]), when=NOW + timedelta(minutes=10))
    refused = _failing_writes(monkeypatch, lambda path, value: path.name == cu.SECRET_HOLDS and any(k.endswith("/2") for k in value))
    second = at(timedelta(hours=1))
    assert second.secret_holds == [] and refused == [], "no hold of batch 2 was even attempted"
    third = at(timedelta(hours=2))
    assert third.secret_holds == [] and texts(server) == ["clean one", "clean two"] and omitted(server) == ["secret"]
    [record] = [json.loads(p.read_text(encoding="utf-8")) for p in (h / "store").rglob("enrollment.json")]
    assert record["hold_floor"] >= ts(FLOOR + timedelta(hours=1))
    assert no_marks(written(h, server, first, second, third))
    # CONTROL: the same file read while k2 is still inside the bound when batch 2 comes up: batch 2 is held
    c = home(tmp_path, "c")
    src_c, server_c = write_lines(c / "a.jsonl", [
        said("k1", HOLD["jwt"], ts(FLOOR + timedelta(hours=5))), said("c1", "clean one", ts(NOW - timedelta(hours=3))),
        said("k2", HOLD["vendor_key"], ts(FLOOR + timedelta(minutes=30))), said("c2", "clean two", ts(NOW - timedelta(hours=2)))],
        age_min=10), Server()
    one = cu.run_pass(cfg(c, src_c, **kw), server_c, now=NOW)
    release(c, "%s/%s/1" % (one.secret_holds[0]["src"], one.secret_holds[0]["gen"]), when=NOW + timedelta(minutes=5))
    two = cu.run_pass(cfg(c, src_c, **kw), server_c, now=NOW + timedelta(minutes=10))
    assert [(x["batch"], x["classes"]) for x in two.secret_holds] == [(2, ["vendor_key"])] and texts(server_c) == ["clean one"]
    later = cu.run_pass(cfg(c, src_c, **kw), server_c, now=NOW + timedelta(days=2))     # k2 long past the bound: still held
    assert [(x["batch"], x["code"]) for x in later.secret_holds] == [(2, sp.SECRET)] and texts(server_c) == ["clean one"]


def test_item6_the_age_before_a_send_is_measured_at_the_send_not_at_the_start_of_the_pass(tmp_path, monkeypatch):
    """The Builder's detail (i): a frozen turn that is exactly at the bound when a later pass starts crosses it while
    that pass runs. Whole seconds: 0.99 s into the pass it goes, 1.0 s into it it is held."""
    kw = dict(lean=True, max_backfill_h=1728.0)
    for name, elapsed, sent, codes in (("b", 1.0, [], [sp.AGED]), ("c", 0.99, ["frozen at the edge"], []),
                                       ("e", 0.0, ["frozen at the edge"], [])):
        d = home(tmp_path, name)
        one = write_lines(d / "a.jsonl", [said("u0", "frozen at the edge", ts(EDGE))], age_min=10)
        srv = Server()
        srv.down = True
        assert run(d, one, srv, **kw).emitted == 1                # frozen at NOW, 300 s inside the bound
        srv.down = False
        ticks = iter([100.0] + [100.0 + elapsed] * 200)          # the pass starts at 100.0; every later reading is later
        monkeypatch.setattr(cu, "_monotonic", lambda: next(ticks))
        late = cu.run_pass(cfg(d, one, **kw), srv, now=NOW + timedelta(seconds=cu.FREEZE_MARGIN_S))   # exactly at the bound now
        assert (texts(srv), [x["code"] for x in late.secret_holds]) == (sent, codes), elapsed
        monkeypatch.setattr(cu, "_monotonic", lambda: 0.0)


def test_item6_a_clean_turn_in_its_last_300_s_before_the_bound_is_not_frozen_and_never_sent(tmp_path, monkeypatch):
    """The freeze stops FREEZE_MARGIN_S short of the bound (oxxxxxx cf9e6e), so that the check before a send never
    meets, in the pass that froze it, a turn it must refuse for good. The batch waits, with no hold; when the turn has
    aged past the bound the parser drops it and the rest goes."""
    kw = dict(lean=True, max_backfill_h=1728.0)
    assert cu.FREEZE_MARGIN_S == 300.0
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u0", "in its last five minutes", ts(EDGE - timedelta(seconds=1))),
                                      said("u1", "a turn of today", ts(NOW - timedelta(hours=2)))], age_min=10)
    server = Server()
    for wait in (0, 10, 299):                                     # until the turn is past the bound: nothing, and no hold
        waiting = cu.run_pass(cfg(h, src, **kw), server, now=NOW + timedelta(seconds=wait))
        assert (server.writes, waiting.emitted, waiting.secret_holds, waiting.conflicts) == ([], 0, [], []), wait
    cu.run_pass(cfg(h, src, **kw), server, now=NOW + timedelta(seconds=300))
    assert texts(server) == ["a turn of today"], "one second past the bound the parser drops it and the rest goes"
    c = home(tmp_path, "c")                                        # CONTROL: one second younger, at the edge: both go at once
    server_c = Server()
    run(c, write_lines(c / "a.jsonl", [said("u0", "exactly at the freeze edge", ts(EDGE)),
                                       said("u1", "a turn of today", ts(NOW - timedelta(hours=2)))], age_min=10), server_c, **kw)
    assert texts(server_c) == sorted(["exactly at the freeze edge", "a turn of today"])
    d = home(tmp_path, "d")                                        # a pass that has run 2 s: the edge has moved by 2 s
    server_d = Server()
    src_d = write_lines(d / "a.jsonl", [said("u0", "exactly at the freeze edge", ts(EDGE)),
                                        said("u1", "a turn of today", ts(NOW - timedelta(hours=2)))], age_min=10)
    ticks = iter([100.0] + [102.0] * 200)
    monkeypatch.setattr(cu, "_monotonic", lambda: next(ticks))
    assert (run(d, src_d, server_d, **kw).emitted, server_d.writes) == (0, [])
    monkeypatch.setattr(cu, "_monotonic", lambda: 0.0)
    e = home(tmp_path, "e")                                        # and with the margin taken away the bound is to the second
    monkeypatch.setattr(cu, "FREEZE_MARGIN_S", 0.0)
    server_e = Server()
    run(e, write_lines(e / "a.jsonl", [said("u0", "exactly at the bound", ts(FLOOR)),
                                       said("u1", "a turn of today", ts(NOW - timedelta(hours=2)))], age_min=10), server_e, **kw)
    assert texts(server_e) == sorted(["exactly at the bound", "a turn of today"])


@pytest.mark.parametrize("f3", [True, False], ids=["f3", "text-only"])
def test_codex_a_plan_nested_too_deep_to_read_does_not_stop_the_pass_or_the_next_source(tmp_path, f3):
    """The closure read of 0f78bbd1 (oxxxxxx feed86; it predates this PR): update_plan arguments nested about 10,000
    deep raised RecursionError out of run_pass on every pass, and a clean second source in the same pass got nothing."""
    deep = '{"plan": ' + "[" * 10000 + "]" * 10000 + "}"
    h = home(tmp_path, "b")
    bad = rollout(h, [meta(), umsg("a clean turn in the session with the deep plan"),
                      {"type": "response_item", "timestamp": T0,
                       "payload": {"type": "function_call", "name": "update_plan", "arguments": deep, "call_id": "p1"}}])
    other = write_lines(h / ("rollout-2026-12-18T11-00-00-%s.jsonl" % SID.replace("aabb", "ccdd")),
                        [{"type": "session_meta", "timestamp": T0, "payload": {"id": SID.replace("aabb", "ccdd")}}, umsg(CLEAN)])
    server = Server()
    config = cu.Config(seat=BUILDER, dialect="codex", store_dir=h / "store", sources=[str(bad), str(other)],
                       secret_policy=sp.POLICY, f3=f3, lean=True, max_backfill_h=1728.0)
    for _ in range(3):
        report = cu.run_pass(config, server, now=NOW)             # no exception, on any pass
    assert CLEAN in blob(server), "the clean second source is served"
    assert "[[[[" not in blob(server) and report.conflicts == []


def test_item2_a_batch_a_key_has_held_stays_held_when_a_later_screen_no_longer_sees_the_key(tmp_path, monkeypatch):
    """The record of a key's hold stands by itself: a later pass whose screen does not flag the turn any more (a
    loader that changed, say) releases nothing. Only the omit does, on a pass where the screen runs."""
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", HOLD["jwt"])])
    server = Server()
    [hold] = run(h, src, server).secret_holds
    key = "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"])
    with monkeypatch.context() as m:
        blind = [(name, re.compile("ZZ-matches-nothing-ZZ") if name == "jwt" else rx) for name, rx in sp.tc.DETECTORS]
        m.setattr(sp.tc, "DETECTORS", blind)                       # the whole inventory is there; one class sees nothing
        assert sp.classify([HOLD["jwt"]]) == ((), ()), "CONTROL: this screen calls the turn clean"
        again = run(h, src, server)
        assert (again.status(), server.writes) == ("held", [])
        assert [(x["code"], x["classes"], x["items"]) for x in again.secret_holds] == [(sp.SECRET, ["jwt"], 1)], "as recorded"
    release(h, key)
    freed = run(h, src, server)
    assert freed.status() == "progressed" and texts(server) == [CLEAN] and omitted(server) == ["secret"]
    assert no_marks(written(h, server, again, freed))


# ---- the GitHub Codex review of 0f78bbd1 (two P2), and a floor that was not put on record after a rewrite -------------

def todo(uuid, todos, stamp):
    return cl("assistant", uuid, [{"type": "tool_use", "id": "td-" + uuid, "name": "TodoWrite",
                                   "input": {"todos": [{"content": c, "status": s} for c, s in todos]}}], stamp)


def test_codex_review_of_0f78bbd1_a_new_key_of_the_same_class_is_not_released_by_the_omit_for_the_first(tmp_path):
    """Its scenario: a vendor key exactly at the bound is held and its omit saved; a DIFFERENT vendor key is appended
    and two seconds pass. Classes and count would be the same if the aged turn stopped counting; it does not (the
    hold is decided from the turn's own time), so the batch now holds for two and the old omit does not answer that."""
    kw = dict(lean=True, max_backfill_h=1728.0)
    h = home(tmp_path, "b")
    lines = [said("u0", HOLD["vendor_key"], ts(FLOOR)), said("u1", "a clean turn of today", ts(NOW - timedelta(hours=2)))]
    src = write_lines(h / "a.jsonl", lines, age_min=10)
    server = Server()
    [hold] = run(h, src, server, **kw).secret_holds
    key = "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"])
    release(h, key, when=NOW + timedelta(seconds=1))
    other = "another one: sk-" + "Zq9" * 8 + " here"
    write_lines(h / "a.jsonl", lines + [said("u2", other, ts(NOW - timedelta(hours=1)))], age_min=10)
    second = cu.run_pass(cfg(h, src, **kw), server, now=NOW + timedelta(seconds=2))
    assert (second.status(), server.writes) == ("held", [])
    assert [(x["classes"], x["items"], x["new"]) for x in second.secret_holds] == [(["vendor_key"], 2, True)], "alerted again"
    assert cu.run_pass(cfg(h, src, **kw), server, now=NOW + timedelta(seconds=3)).status() == "held" and server.writes == []
    assert ("Zq9" * 8).encode() not in written(h, server, second) and no_marks(written(h, server, second))


def test_codex_review_of_0f78bbd1_an_over_long_plan_step_with_a_key_holds_the_batch_of_each_of_its_events(tmp_path):
    """Its scenario: a TodoWrite adds an over-long step with a key BEFORE the bound and completes it in a recent turn.
    The step's verdict is remembered as "secret"; the hold must be found again for the recent event's batch."""
    kw = dict(lean=True, max_backfill_h=1728.0)
    step = "deploy with " + HOLD["vendor_key"] + " " + "and then check every host in the list " * 40
    assert len(step) > cp.MAX_STEP_CHARS
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [todo("t1", [(step, "pending")], ts(FLOOR - timedelta(days=3))),
                                      said("u1", "a clean turn of today", ts(NOW - timedelta(hours=3))),
                                      todo("t2", [(step, "completed")], ts(NOW - timedelta(hours=2)))], age_min=10)
    server = Server()
    report = run(h, src, server, **kw)
    assert (report.status(), server.writes) == ("held", []) and [x["classes"] for x in report.secret_holds] == [["vendor_key"]]
    assert no_marks(written(h, server, report))
    # CONTROL: the same step added and completed before the bound: nothing of it is in any batch, nothing holds
    c = home(tmp_path, "c")
    server_c = Server()
    old = run(c, write_lines(c / "a.jsonl", [todo("t1", [(step, "pending")], ts(FLOOR - timedelta(days=3))),
                                             todo("t2", [(step, "completed")], ts(FLOOR - timedelta(days=2))),
                                             said("u1", "a clean turn of today", ts(NOW - timedelta(hours=3)))], age_min=10),
              server_c, **kw)
    assert (old.status(), old.secret_holds) == ("progressed", []) and texts(server_c) == ["a clean turn of today"]
    # the parser alone: a looser shape in the step omits and holds nothing; after a resume, with the step REMOVED (its
    # text is gone and the checkpoint keeps only the verdict), the parser cannot tell and holds
    loose = "set " + OMIT["password_assignment"] + " " + "and then check every host in the list " * 40
    p = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, secret_policy_name=sp.POLICY)
    p.feed(todo("t1", [(loose, "pending")], T0))
    p.feed(todo("t2", [(loose, "completed")], T0))
    assert [i["item"] for i in p.items] == ["omitted", "omitted"] and p.secret_holds == []
    q = cp.ContextParser.from_state(json.loads(json.dumps(p.state())), namespace=cu.NAMESPACE, secret_policy_name=sp.POLICY)
    q.feed(todo("t3", [], T0))
    assert [i["item"] for i in q.items] == ["omitted"] and [classes for _b, classes in q.secret_holds] == [("plan_step_unseen",)]
    plain = cp.ContextParser(OTHER, "claude", namespace=cu.NAMESPACE)
    assert plain.state()["oversize"] == {} and json.loads(json.dumps(p.state())).keys() == plain.state().keys(), (
        "the checkpoint has the same fields with and without the policy")


def test_a_rewritten_file_has_the_floor_of_its_new_generation_on_record_before_it_is_read(tmp_path):
    kw = dict(lean=True, max_backfill_h=1728.0)
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", "the first writing of this file", ts(NOW - timedelta(hours=5))),
                                      said("u2", "its second line", ts(NOW - timedelta(hours=4)))], age_min=10)
    server = Server()
    _until_drained(h, src, server, **kw)
    write_lines(h / "a.jsonl", [said("v1", "the file written anew, another first line", ts(NOW - timedelta(hours=3))),
                                said("v2", "and its second", ts(NOW - timedelta(hours=2)))], age_min=10)
    later = NOW + timedelta(hours=1)
    for _ in range(4):
        cu.run_pass(cfg(h, src, **kw), server, now=later)
    [record] = [json.loads(p.read_text(encoding="utf-8")) for p in (h / "store").rglob("enrollment.json")]
    assert record["gen"] == 2, "CONTROL: the rewrite opened the next generation"
    assert record.get("hold_floor") == ts(FLOOR + timedelta(hours=1)), "its floor is on record, and it is this pass's"
    assert "the file written anew, another first line" in texts(server)


# ---- found on real data on this head (counts only): the stored form of an item can show what the transcript did not ----

STORED_ONLY = "password_min_length=8\nuppercase_required: yes\n"   # ordinary config text; nothing in it is a credential


def test_the_stored_form_of_an_item_cannot_make_the_two_screens_disagree_into_a_hold_nothing_releases(tmp_path):
    """A tool exchange is stored as JSON: the line break after "=8" is the two characters backslash-n there, the
    'value' runs on into the next line, and the screen before the freeze took it for a password. The parser, reading
    the transcript, did not. That disagreement was a hold nothing releases (7 of 1,904 items of one real session).
    Now the uploader reads each item as it will be stored first, and writes such an item as an omission."""
    p = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, f3=True, secret_policy_name=sp.POLICY)
    for rec in (said("u1", CLEAN), call("a1", "t1", {"command": "cat policy.cfg"}), result("u2", "t1", STORED_ONLY)):
        p.feed(rec)
    [exchange] = [i for i in p.items if i["item"] == "tool_exchange"]
    as_stored = json.loads(cp.serialize(exchange))
    assert p.secret_holds == [] and so.policy_refusal(as_stored, sp.POLICY) == sp.SECRET, (
        "CONTROL: the parser passes it, the freeze's own screen refuses it as stored")
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "cat policy.cfg"}),
                                      result("u2", "t1", STORED_ONLY), said("u3", "and a turn after it")])
    server = Server()
    report = run(h, src, server, f3=True)
    assert (report.status(), report.secret_holds, report.conflicts) == ("progressed", [], []), "no hold: it went on"
    assert texts(server) == sorted([CLEAN, "and a turn after it"]) and omitted(server) == ["secret"]
    assert [m["counts"]["omitted_secret"] for m in manifests(server)] == [1]
    assert "password_min_length" not in json.dumps(server.rows)
    assert run(h, src, server, f3=True).status() == "drained", "and it stays gone on the next pass"
    other = home(tmp_path, "c")                                    # CONTROL: without a policy the exchange is stored as written
    server_o = Server()
    run(other, write_lines(other / "a.jsonl", [said("u1", CLEAN), call("a1", "t1", {"command": "cat policy.cfg"}),
                                              result("u2", "t1", STORED_ONLY)]), server_o, seat=OTHER, policy=None, f3=True)
    assert "password_min_length" in json.dumps(server_o.rows) and omitted(server_o) == []


def test_a_hold_class_seen_only_in_the_stored_form_holds_the_batch_until_an_omit(tmp_path, monkeypatch):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", "an answer whose stored form shows a key")])
    server = Server()
    real = cu.policy_texts

    def reading(value, validator=None):
        got = real(value, validator)
        return got + [HOLD["jwt"]] if value.get("item") == "assistant_text" else got     # only the stored reading shows it
    monkeypatch.setattr(cu, "policy_texts", reading)
    monkeypatch.setattr(so, "policy_texts", reading)

    def at(minutes):
        return cu.run_pass(cfg(h, src), server, now=NOW + timedelta(minutes=minutes))
    first = at(0)
    assert (first.status(), server.writes) == ("held", []) and [(x["code"], x["classes"], x["items"]) for x in first.secret_holds] == [
        (sp.SECRET, ["jwt"], 1)]
    assert at(1).status() == "held" and server.writes == []
    release(h, "%s/%s/%s" % tuple(first.secret_holds[0][k] for k in ("src", "gen", "batch")), when=NOW + timedelta(minutes=2))
    freed = at(3)
    assert (freed.status(), freed.secret_holds) == ("progressed", []) and texts(server) == [CLEAN] and omitted(server) == ["secret"]


def test_a_stored_form_reading_that_cannot_run_holds_the_batch(tmp_path, monkeypatch):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", CLEAN), answer("a1", "A plain answer.")])
    server = Server()
    with monkeypatch.context() as m:
        m.setattr(cu, "policy_texts", lambda value, validator=None: (_ for _ in ()).throw(RuntimeError("no reading")))
        report = run(h, src, server)
        assert (report.status(), server.writes, report.emitted) == ("held", [], 0)
        assert [x["code"] for x in report.secret_holds] == [sp.UNAVAILABLE]
    assert run(h, src, server).status() == "progressed" and texts(server) == sorted([CLEAN, "A plain answer."])


def test_a_rewritten_file_whose_first_batch_is_held_keeps_that_hold_when_its_record_could_not_be_written(tmp_path, monkeypatch):
    """The floor of a NEW generation must be on record in the pass that opens it. Otherwise the next pass writes its
    own, later floor, and a turn that held the first batch and has aged in between is 'before the floor': its hold
    would lapse if the hold ledger could not be written either."""
    kw = dict(lean=True, max_backfill_h=1728.0)
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u1", "the first writing of this file", ts(NOW - timedelta(hours=5))),
                                      said("u2", "its second line", ts(NOW - timedelta(hours=4)))], age_min=10)
    server = Server()
    _until_drained(h, src, server, **kw)
    write_lines(h / "a.jsonl", [said("v1", "anew: " + HOLD["vendor_key"], ts(FLOOR + timedelta(minutes=30))),
                                said("v2", "the clean rest of the new writing", ts(NOW - timedelta(hours=2)))], age_min=10)
    refused = _failing_writes(monkeypatch, lambda path, value: path.name == cu.SECRET_HOLDS)
    first = run(h, src, server, **kw)                              # opens generation 2 and reads it: held
    assert [(x["gen"], x["classes"]) for x in first.secret_holds] == [(2, ["vendor_key"])] and refused
    later = cu.run_pass(cfg(h, src, **kw), server, now=NOW + timedelta(hours=1))   # the key's turn is past the bound now
    assert [(x["gen"], x["code"]) for x in later.secret_holds] == [(2, sp.SECRET)], "still held, with no record of the hold"
    assert "the clean rest of the new writing" not in texts(server)


def test_a_stored_form_hold_is_given_again_when_the_same_batch_is_looked_at_twice_in_one_pass(monkeypatch):
    """The first look turns the item into an omission; a second look at the same batch (a flush after a capture) must
    still report its HOLD class, or the batch would go."""
    import types
    real = cu.policy_texts
    monkeypatch.setattr(cu, "policy_texts", lambda value, validator=None: real(value, validator) + (
        [HOLD["jwt"]] if value.get("item") == "assistant_text" else []))
    p = cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, secret_policy_name=sp.POLICY)
    for rec in (said("u1", CLEAN), answer("a1", "an answer whose stored form shows a key")):
        p.feed(rec)
    lane = types.SimpleNamespace(_stored_holds={})
    assert cu.SourcePass._screen_as_stored(lane, p.items) == [("jwt",)]
    assert [i["item"] for i in p.items] == ["user_text", "omitted"] and p.items[1]["omitted_reason"] == "secret"
    assert cu.SourcePass._screen_as_stored(lane, p.items) == [("jwt",)], "the second look"
    assert sorted(p.items[1]) == sorted(["schema", "kind", "seat", "src", "gen", "batch", "ordinal", "item", "dialect",
                                         "adapter_version", "time", "native_ref", "omitted_reason"]), "an omission as the parser writes it"


# ---- the Builder's third closure read (0ca738) and the rule for it (oxxxxxx 8b2079) ----------------------------------
# NO LANE'S CURSOR MOVES IN A PASS IN WHICH A HOLD WAS FOUND THAT IS NOT ON RECORD; the next pass finds it from the source.

def _stored_only_hold(monkeypatch):
    """An inert reading: the STORED form of a tool exchange, and only it, shows a HOLD class."""
    real = cu.policy_texts

    def reading(value, validator=None):
        got = real(value, validator)
        return got + [HOLD["jwt"]] if value.get("item") == "tool_exchange" else got
    monkeypatch.setattr(cu, "policy_texts", reading)
    monkeypatch.setattr(so, "policy_texts", reading)


@pytest.mark.parametrize("source", ["parser", "stored-form"])
@pytest.mark.parametrize("fails", ["once", "on-every-pass"])
def test_no_cursor_moves_while_a_hold_is_not_on_record_and_the_next_pass_finds_it_from_the_source(tmp_path, monkeypatch, source, fails):
    """The seat's configuration (codex, f3, lean, 1728 h). A turn exactly at the bound holds its batch, found by the
    parser or only in its stored form; a clean newer turn stands behind it; the hold's record cannot be written. One
    second later the turn is past the bound. With no omit, nothing is committed and the clean turn does not go."""
    h = home(tmp_path, "b")
    if source == "parser":
        old = [umsg("please use " + HOLD["vendor_key"], ts(FLOOR))]
        classes = ["vendor_key"]
    else:
        _stored_only_hold(monkeypatch)
        old = [fcall("c1", json.dumps({"command": ["bash", "-lc", "ls"]}), ts(FLOOR)), fout("c1", "Exit code: 0\nOutput:\nnotes.txt\n", ts(FLOOR))]
        classes = ["jwt"]
    src = rollout(h, [meta(ts(FLOOR))] + old + [umsg("a clean turn of today", ts(NOW - timedelta(hours=2)))], age_min=10)
    server = Server()
    with monkeypatch.context() as m:
        refused = _failing_writes(m, lambda path, value: path.name == cu.SECRET_HOLDS)
        first = cu.run_pass(ccfg(h, src), server, now=NOW)
        assert (first.status(), server.writes, first.emitted) == ("held", [], 0) and refused
        assert [(x["code"], x["classes"]) for x in first.secret_holds] == [(sp.SECRET, classes)]
        if fails == "on-every-pass":
            for later in (timedelta(seconds=1), timedelta(days=2)):
                again = cu.run_pass(ccfg(h, src), server, now=NOW + later)
                assert (again.status(), server.writes, again.emitted, again.batches_committed) == ("held", [], 0, 0), later
    second = cu.run_pass(ccfg(h, src), server, now=NOW + timedelta(days=3))     # writes work again; still no omit
    assert (second.status(), server.writes, second.emitted, second.batches_committed) == ("held", [], 0, 0)
    [hold] = second.secret_holds
    assert (hold["code"], hold["classes"], hold["items"]) == (sp.SECRET, classes, 1), "found again from the source, as it was"
    release(h, "%s/%s/%s" % (hold["src"], hold["gen"], hold["batch"]), when=NOW + timedelta(days=4))
    freed = cu.run_pass(ccfg(h, src), server, now=NOW + timedelta(days=5))
    assert freed.status() == "progressed" and "a clean turn of today" in blob(server)
    assert no_marks(written(h, server, first, second, freed)) and "notes.txt" not in blob(server)


def test_a_screen_that_could_not_run_and_could_not_be_recorded_moves_no_cursor_in_that_pass(tmp_path, monkeypatch):
    h = home(tmp_path, "b")
    src = rollout(h, [meta(), umsg(CLEAN), umsg("a second clean turn")])
    server = Server()
    with monkeypatch.context() as m:
        m.setattr(sp.tc, "DETECTORS", [])
        refused = _failing_writes(m, lambda path, value: path.name == cu.SECRET_HOLDS)
        first = cu.run_pass(ccfg(h, src), server, now=NOW)
        assert (first.status(), server.writes, first.emitted) == ("held", [], 0) and refused
        assert [x["code"] for x in first.secret_holds] == [sp.UNAVAILABLE]
    assert cu.run_pass(ccfg(h, src), server, now=NOW).status() == "progressed", "the screen runs again: nothing was a key"


def test_the_rule_itself_a_lane_with_a_hold_that_is_not_on_record_freezes_nothing_more_this_pass(tmp_path):
    """The check sits at the one place the cursor is advanced, whatever found the hold."""
    h = home(tmp_path, "b")
    src = rollout(h, [meta(), umsg(CLEAN), umsg("a second clean turn")])
    server = Server()
    config = ccfg(h, src)
    report = cu.Report(seat=config.seat) if "seat" in cu.Report.__dataclass_fields__ else cu.Report()
    lane = cu.SourcePass(config, str(src), server, report, NOW, cu.Budget(None))
    lane._hold_unrecorded = True
    lane.capture()
    assert report.emitted == 0 and server.writes == [], "nothing is frozen while the flag stands"
    lane._hold_unrecorded = False
    lane.capture()
    assert report.emitted == 2, "CONTROL: without it the same lane freezes its batch"


# ---- issue #768 (GitHub Codex on #766 at 0a2d8f7d): an over-long plan step whose remembered verdict is not this policy's

LONG = " " + "and then check every host in the list " * 40
KEY_STEP = "deploy with " + HOLD["vendor_key"] + LONG
CLEAN_STEP = "deploy with the staging profile" + LONG
KW768 = dict(lean=True, max_backfill_h=1728.0)


def _lane_records(h):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((h / "store").rglob("enrollment*.json"))]


def _stored_without_the_policy(tmp_path, step):
    """A lane of OTHER's, written with no policy: the step is added, a clean turn follows, everything is sent."""
    h = home(tmp_path, "b")
    first = [todo("t1", [(step, "pending")], ts(NOW - timedelta(hours=5))), said("u0", "an early clean turn", ts(NOW - timedelta(hours=5)))]
    src = write_lines(h / "a.jsonl", first, age_min=10)
    server = Server()
    _until_drained(h, src, server, seat=OTHER, policy=None)
    assert "policy_from_start" not in _lane_records(h)[0], "CONTROL: a lane read without a policy carries no mark"
    return h, src, server, first


def _then_under_the_policy(h, src, server, records):
    write_lines(h / "a.jsonl", records, age_min=10)
    before = len(server.writes)
    reports = []
    for i in range(4):
        reports.append(cu.run_pass(cfg(h, src, seat=OTHER), server, now=NOW + timedelta(minutes=5, seconds=i)))
        if reports[-1].status() in ("held", "drained"):
            break
    return reports, server.writes[before:]


def test_768_the_policy_switched_on_over_an_old_checkpoint_holds_a_key_in_a_step_remembered_as_clean(tmp_path):
    """Before: the completion went out as a too_large omission, the clean turn after it was sent, and nothing held."""
    assert len(KEY_STEP) > cp.MAX_STEP_CHARS
    h, src, server, first = _stored_without_the_policy(tmp_path, KEY_STEP)
    reports, new_writes = _then_under_the_policy(h, src, server, first + [
        todo("t2", [(KEY_STEP, "completed")], ts(NOW - timedelta(hours=2))),
        said("u1", "a clean turn after the completion", ts(NOW - timedelta(hours=1)))])
    last = reports[-1]
    assert (last.status(), new_writes) == ("held", []) and [x["classes"] for x in last.secret_holds] == [["vendor_key"]]
    assert "policy_from_start" not in _lane_records(h)[0], "a policy that came later never marks the lane"


def test_768_the_same_with_the_steps_text_gone_holds_too_because_this_policy_never_saw_it(tmp_path):
    h, src, server, first = _stored_without_the_policy(tmp_path, KEY_STEP)
    reports, new_writes = _then_under_the_policy(h, src, server, first + [
        todo("t2", [], ts(NOW - timedelta(hours=2))), said("u1", "a clean turn after the removal", ts(NOW - timedelta(hours=1)))])
    last = reports[-1]
    assert (last.status(), new_writes) == ("held", []) and [x["classes"] for x in last.secret_holds] == [["plan_step_unseen"]]


def test_768_control_a_clean_step_in_that_old_lane_is_screened_again_when_its_text_is_there_and_goes_out(tmp_path):
    h, src, server, first = _stored_without_the_policy(tmp_path, CLEAN_STEP)
    reports, new_writes = _then_under_the_policy(h, src, server, first + [
        todo("t2", [(CLEAN_STEP, "completed")], ts(NOW - timedelta(hours=2))),
        said("u1", "a clean turn after the completion", ts(NOW - timedelta(hours=1)))])
    assert reports[-1].status() == "drained" and all(r.secret_holds == [] for r in reports) and new_writes
    assert "a clean turn after the completion" in texts(server) and "too_large" in omitted(server)


def test_768_control_a_lane_under_the_policy_from_its_first_record_does_not_hold_a_clean_step_that_is_removed(tmp_path):
    """The mark: such a lane's remembered verdicts are the policy's own, so a clean over-long step that is taken off the
    plan after a restart is a size omission and nothing more. Without the mark every such removal would hold."""
    h = home(tmp_path, "b")
    first = [todo("t1", [(CLEAN_STEP, "pending")], ts(NOW - timedelta(hours=5))), said("u0", "an early clean turn", ts(NOW - timedelta(hours=5)))]
    src = write_lines(h / "a.jsonl", first, age_min=10)
    server = Server()
    _until_drained(h, src, server, seat=OTHER)
    assert _lane_records(h)[0]["policy_from_start"] == sp.POLICY
    reports, new_writes = _then_under_the_policy(h, src, server, first + [
        todo("t2", [], ts(NOW - timedelta(hours=2))), said("u1", "a clean turn after the removal", ts(NOW - timedelta(hours=1)))])
    assert reports[-1].status() == "drained" and all(r.secret_holds == [] for r in reports) and new_writes
    assert "a clean turn after the removal" in texts(server) and omitted(server).count("too_large") == 2


def test_768_a_pass_without_the_policy_takes_the_mark_away_and_a_later_policy_does_not_get_it_back(tmp_path):
    h = home(tmp_path, "b")
    src = write_lines(h / "a.jsonl", [said("u0", "an early clean turn", ts(NOW - timedelta(hours=5)))], age_min=10)
    server = Server()
    _until_drained(h, src, server, seat=OTHER)
    assert _lane_records(h)[0]["policy_from_start"] == sp.POLICY
    cu.run_pass(cfg(h, src, seat=OTHER, policy=None), server, now=NOW + timedelta(minutes=1))
    assert "policy_from_start" not in _lane_records(h)[0]
    cu.run_pass(cfg(h, src, seat=OTHER), server, now=NOW + timedelta(minutes=2))
    assert "policy_from_start" not in _lane_records(h)[0], "the lane had a stretch without the policy: its memory is not trusted"


def test_768_a_mark_that_cannot_be_written_leaves_the_lane_untrusted_and_the_pass_goes_on(tmp_path, monkeypatch):
    h = home(tmp_path, "b")
    first = [todo("t1", [(CLEAN_STEP, "pending")], ts(NOW - timedelta(hours=5))), said("u0", "an early clean turn", ts(NOW - timedelta(hours=5)))]
    src = write_lines(h / "a.jsonl", first, age_min=10)
    server = Server()
    with monkeypatch.context() as m:
        refused = _failing_writes(m, lambda path, value: path.name == "enrollment.json" and "policy_from_start" in value)
        _until_drained(h, src, server, seat=OTHER)
        assert refused and "policy_from_start" not in _lane_records(h)[0]
    reports, new_writes = _then_under_the_policy(h, src, server, first + [todo("t2", [], ts(NOW - timedelta(hours=2)))])
    assert (reports[-1].status(), new_writes) == ("held", []) and [x["classes"] for x in reports[-1].secret_holds] == [["plan_step_unseen"]], (
        "more holds, never fewer")



def test_768_a_mark_that_cannot_be_taken_off_stops_the_lane_before_a_pass_without_the_policy_reads_it(tmp_path, monkeypatch):
    """Codex on 48cee6a5. Before: the pass without the policy went on with the mark still in the file and put a
    key-bearing step into the checkpoint unscreened; the next pass under the policy trusted that memory, so the step's
    removal went out as a too_large omission and the clean turn after it was sent, with nothing held."""
    h = home(tmp_path, "b")
    first = [said("u0", "an early clean turn", ts(NOW - timedelta(hours=5)))]
    src = write_lines(h / "a.jsonl", first, age_min=10)
    server = Server()
    _until_drained(h, src, server, seat=OTHER)
    assert _lane_records(h)[0]["policy_from_start"] == sp.POLICY
    second = first + [todo("t1", [(KEY_STEP, "pending")], ts(NOW - timedelta(hours=4))),
                      said("u1", "a turn of the stretch without the policy", ts(NOW - timedelta(hours=4)))]
    write_lines(h / "a.jsonl", second, age_min=10)
    before = len(server.writes)
    with monkeypatch.context() as m:
        refused = _failing_writes(m, lambda path, value: path.name == "enrollment.json")
        report = cu.run_pass(cfg(h, src, seat=OTHER, policy=None), server, now=NOW + timedelta(minutes=1))
    assert refused == ["enrollment.json"], "the one write the pass tried: taking the mark off"
    assert (report.status(), [c["code"] for c in report.conflicts]) == ("conflict", ["policy_mark_unwritable"])
    assert server.writes[before:] == [] and _lane_records(h)[0]["policy_from_start"] == sp.POLICY, (
        "nothing of the lane was read or sent, and the mark is as it was")
    reports, new_writes = _then_under_the_policy(h, src, server, second + [
        todo("t2", [], ts(NOW - timedelta(hours=2))), said("u2", "a clean turn after the removal", ts(NOW - timedelta(hours=1)))])
    last = reports[-1]
    assert (last.status(), new_writes) == ("held", []) and [x["classes"] for x in last.secret_holds] == [["vendor_key"]], (
        "the step is read for the first time under the policy, and held")
    assert "a clean turn after the removal" not in texts(server)


def test_768_control_with_the_disk_writable_the_same_pass_without_the_policy_takes_the_mark_off_and_reads_on(tmp_path):
    h = home(tmp_path, "b")
    first = [said("u0", "an early clean turn", ts(NOW - timedelta(hours=5)))]
    src = write_lines(h / "a.jsonl", first, age_min=10)
    server = Server()
    _until_drained(h, src, server, seat=OTHER)
    second = first + [todo("t1", [(KEY_STEP, "pending")], ts(NOW - timedelta(hours=4))),
                      said("u1", "a turn of the stretch without the policy", ts(NOW - timedelta(hours=4)))]
    write_lines(h / "a.jsonl", second, age_min=10)
    _until_drained(h, src, server, when=NOW + timedelta(minutes=1), seat=OTHER, policy=None)
    assert "policy_from_start" not in _lane_records(h)[0] and "a turn of the stretch without the policy" in texts(server)
    reports, new_writes = _then_under_the_policy(h, src, server, second + [
        todo("t2", [], ts(NOW - timedelta(hours=2))), said("u2", "a clean turn after the removal", ts(NOW - timedelta(hours=1)))])
    assert (reports[-1].status(), new_writes) == ("held", []), "no mark: the step's remembered verdict is not believed"
    assert [x["classes"] for x in reports[-1].secret_holds] == [["plan_step_unseen"]]


def test_768_the_parser_alone_text_present_text_gone_trusted_and_not(tmp_path):
    plain = cp.ContextParser(OTHER, "claude", namespace=cu.NAMESPACE)
    plain.feed(todo("t1", [(KEY_STEP, "pending")], T0))
    state = json.loads(json.dumps(plain.state()))
    assert [v["reason"] for v in state["oversize"].values()] == [None], "CONTROL: stored without a policy, the step is remembered as clean"

    def resumed(trusted):
        p = cp.ContextParser.from_state(json.loads(json.dumps(state)), namespace=cu.NAMESPACE, secret_policy_name=sp.POLICY)
        p.plan_verdicts_trusted = trusted
        return p
    for trusted in (True, False):
        p = resumed(trusted)
        p.feed(todo("t2", [(KEY_STEP, "completed")], T0))
        assert [(i["item"], i["omitted_reason"]) for i in p.items] == [("omitted", "secret")], "the text is there: it is screened"
        assert [classes for _b, classes in p.secret_holds] == [("vendor_key",)]
        assert [v["reason"] for v in p.state()["oversize"].values()] == ["secret"], "and the memory is put right"
    gone = resumed(False)
    gone.feed(todo("t2", [], T0))
    assert [(i["item"], i["omitted_reason"]) for i in gone.items] == [("omitted", "secret")]
    assert [classes for _b, classes in gone.secret_holds] == [("plan_step_unseen",)]
    kept = resumed(True)
    kept.feed(todo("t2", [], T0))
    assert [(i["item"], i["omitted_reason"]) for i in kept.items] == [("omitted", "too_large")] and kept.secret_holds == []
    assert cp.ContextParser(BUILDER, "claude", namespace=cu.NAMESPACE, secret_policy_name=sp.POLICY).plan_verdicts_trusted is True, (
        "a parser nobody told otherwise reads its own verdicts (the dry run, a first parse)")


def _tail_file(h, step, then="completed"):
    pad = ["a clean turn number %03d that only fills the file up to the cut" % i for i in range(60)]
    recs = ([todo("t1", [(step, "pending")], ts(NOW - timedelta(hours=5)))] +
            [said("p%d" % i, text, ts(NOW - timedelta(hours=4))) for i, text in enumerate(pad)] +
            [todo("t2", [(step, then)] if then else [], ts(NOW - timedelta(hours=2))),
             said("u1", "a clean turn after the completion", ts(NOW - timedelta(hours=1)))])
    return write_lines(h / "a.jsonl", recs, age_min=10)


TAIL768 = dict(KW768, tail_window_bytes=6000, tail_threshold_bytes=6000)


def test_768_a_tail_lane_is_seeded_with_the_policys_own_verdicts_and_holds_the_completion(tmp_path):
    """Before: the parser that seeds a tail lane's plan ran without the policy, the step was remembered as clean, and the
    tail lane sent its batch (21 items) with the completion as a too_large omission."""
    h = home(tmp_path, "b")
    src = _tail_file(h, KEY_STEP)
    raw = Path(src).read_bytes()
    server = Server()
    report = run(h, src, server, **TAIL768)
    [head] = [json.loads(p.read_text(encoding="utf-8")) for p in (h / "store").rglob("enrollment.json")]
    assert raw.index(b"\n") + 1 <= head["cut"] <= raw.rfind(b"\n", 0, raw.rindex(b"completed")) + 1, (
        "CONTROL: the step is added before the cut and completed after it")
    assert (report.status(), server.writes, report.emitted) == ("held", [], 0)
    assert {tuple(x["classes"]) for x in report.secret_holds} == {("vendor_key",)}
    assert no_marks(written(h, server, report))
    assert all(r["policy_from_start"] == sp.POLICY for r in _lane_records(h)), "both lanes began under the policy"


def test_768_a_step_added_before_the_cut_and_REMOVED_after_it_holds_the_tail_lane_by_the_seeded_verdict(tmp_path):
    """The text is in no record the tail lane reads, so nothing can screen it again there: only the verdict the lane
    was seeded with says that a key was in it. Seeded without the policy it said "clean", and the tail lane sent."""
    h = home(tmp_path, "b")
    src = _tail_file(h, KEY_STEP, then=None)
    server = Server()
    report = run(h, src, server, **TAIL768)
    assert (report.status(), server.writes, report.emitted) == ("held", [], 0)
    assert {tuple(x["classes"]) for x in report.secret_holds} == {("vendor_key",), ("plan_step_unseen",)}, (
        "the head lane holds for the key it reads, the tail lane for the step it never saw")
    assert no_marks(written(h, server, report))


def test_768_control_a_clean_step_removed_after_the_cut_does_not_hold_the_tail_lane(tmp_path):
    h = home(tmp_path, "b")
    src = _tail_file(h, CLEAN_STEP, then=None)
    server = Server()
    seen = _until_drained(h, src, server, **TAIL768)
    assert seen[-1] == "drained" and "a clean turn after the completion" in texts(server) and "too_large" in omitted(server)


def test_768_control_the_same_layout_with_a_clean_step_goes_out_through_the_tail_lane(tmp_path):
    h = home(tmp_path, "b")
    src = _tail_file(h, CLEAN_STEP)
    server = Server()
    seen = _until_drained(h, src, server, **TAIL768)
    assert seen[-1] == "drained" and "a clean turn after the completion" in texts(server) and "too_large" in omitted(server)


def test_768_a_screen_that_cannot_run_while_the_tail_lane_is_seeded_holds_and_enrolls_nothing(tmp_path, monkeypatch):
    h = home(tmp_path, "b")
    src = _tail_file(h, KEY_STEP)
    server = Server()
    real, calls = sp.classify, []

    def first_call_fails(texts_, *a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise sp.ScreenUnavailable("detectors_missing")
        return real(texts_, *a, **k)
    monkeypatch.setattr(sp, "classify", first_call_fails)
    stopped = run(h, src, server, **TAIL768)
    assert (stopped.status(), server.writes, stopped.emitted) == ("held", [], 0)
    assert sp.UNAVAILABLE in [x["code"] for x in stopped.secret_holds], stopped.as_json()
    again = cu.run_pass(cfg(h, src, **TAIL768), server, now=NOW + timedelta(seconds=1))
    assert (again.status(), server.writes) == ("held", []) and {tuple(x["classes"]) for x in again.secret_holds} == {("vendor_key",)}, (
        "the next pass seeds the lane again, now with the screen")
