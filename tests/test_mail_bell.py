"""tools/postbox/mail_bell.py: one email of keys when new mail waits for a seat (an email wake). No network."""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "postbox"))
import mail_bell as mb  # noqa: E402

K1, K2, K3 = "msg/1797149605355-kxxx-dc6f9b", "msg/1797149606991-oxxxxxx-9cd76e", "msg/1797149609231-pxx-0437c7"
ADDR = "me@example.invalid"


def args(tmp_path, **kw):
    state = tmp_path / "seat-state.json"
    state.write_text("{}")
    base = dict(client=str(tmp_path), python=sys.executable, base_url="http://x", state_file=str(state),
                credential="mail-bell", min_gap_s=600, dry_run=False)
    base.update(kw)
    return SimpleNamespace(**base)


def run(a, keys, sent, *, t=10_000.0, cred=(ADDR, "pw"), send=None):
    lines = []

    def default_send(u, p, s, b):
        sent.append((u, s, b))
    rc = mb.run_once(a, keys_fn=lambda: list(keys), cred_fn=lambda _t: cred, send_fn=send or default_send,
                     now=lambda: t, out=lines.append)
    return rc, lines


def state_of(tmp_path):
    return json.loads((tmp_path / "mail-bell-state.json").read_text())


def test_one_email_of_new_keys_only_then_nothing_until_new_mail(tmp_path):
    """Reviews of #747 (codex P1-4, nxxxxx P2-1): the email names the NEW keys only, and counts them."""
    a, sent = args(tmp_path), []
    assert run(a, [K1, K2], sent)[0] == 0
    user, subject, body = sent[0]
    assert user == ADDR and subject == "[mail-bell] 2 new MeshyChat messages"
    assert body.splitlines() == [K1, K2, "", mb.FIXED]
    assert run(a, [K1, K2], sent, t=20_000)[0] == 0 and len(sent) == 1, "the same keys are not announced twice"
    assert run(a, [K1, K2, K3], sent, t=20_000)[0] == 0 and len(sent) == 2
    assert sent[1][1] == "[mail-bell] 1 new MeshyChat message" and sent[1][2].splitlines() == [K3, "", mb.FIXED], (
        "only the new key, counted as one; the old unread keys are not announced again")


def test_more_than_the_batch_goes_out_in_batches_and_only_the_sent_batch_counts_as_announced(tmp_path):
    a, sent = args(tmp_path), []
    many = ["msg/17971496%05d-uxxx-abcdef" % n for n in range(25)]
    run(a, many, sent, t=10_000)
    assert sent[0][1] == "[mail-bell] 20 new MeshyChat messages" and len(state_of(tmp_path)["announced"]) == 20
    assert "more" not in sent[0][2], "no overflow line: keys and the fixed sentence only"
    run(a, many, sent, t=10_600)
    assert sent[1][1] == "[mail-bell] 5 new MeshyChat messages" and sent[1][2].splitlines()[:5] == many[20:]


def test_new_mail_inside_the_gap_waits_for_the_next_run(tmp_path):
    a, sent = args(tmp_path), []
    run(a, [K1], sent, t=10_000)
    rc, lines = run(a, [K1, K2], sent, t=10_000 + 599)
    assert rc == 0 and len(sent) == 1 and "next run" in lines[-1]
    run(a, [K1, K2], sent, t=10_000 + 600)
    assert len(sent) == 2


@pytest.mark.parametrize("gap", [0, 60, 599])
def test_a_gap_under_ten_minutes_is_refused(tmp_path, gap):
    a, sent = args(tmp_path, min_gap_s=gap), []
    assert run(a, [K1], sent)[0] == mb.EXIT_USAGE and sent == []


def test_a_second_run_while_one_holds_the_lock_does_nothing(tmp_path):
    """nxxxxx P1-2: two runs read the same state and both sent. One holds the lock now; the other exits 7."""
    a, sent = args(tmp_path), []
    held = mb.Lock(str(tmp_path / "mail-bell.lock"))
    assert held.acquire()
    try:
        assert run(a, [K1], sent)[0] == mb.EXIT_LOCKED and sent == []
    finally:
        held.release()
    assert run(a, [K1], sent)[0] == 0 and len(sent) == 1, "the lock is released at the end of a run"
    assert not list(tmp_path.glob("*.tmp")), "no temp file is left behind"


def test_the_state_is_read_again_under_the_lock(tmp_path, monkeypatch):
    a, sent = args(tmp_path), []
    real = mb.Lock.acquire

    def acquire_then_another_run_sent(self):
        ok = real(self)
        (tmp_path / "mail-bell-state.json").write_text(json.dumps({"announced": [K1], "last_sent": 9_999.0}))
        return ok
    monkeypatch.setattr(mb.Lock, "acquire", acquire_then_another_run_sent)
    rc, lines = run(a, [K1], sent)
    assert rc == 0 and sent == [] and "nothing new" in lines[-1]


def test_a_failed_save_after_the_send_never_sends_the_same_keys_again(tmp_path, monkeypatch):
    """nxxxxx P1-1: a state write that failed after SMTP let the next run send the same key at once."""
    a, sent = args(tmp_path), []
    real, calls = mb.save_state, []

    def flaky(path, state):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(path, state)
    monkeypatch.setattr(mb, "save_state", flaky)
    assert run(a, [K1], sent, t=10_000)[0] == mb.EXIT_STATE and len(sent) == 1
    monkeypatch.setattr(mb, "save_state", real)
    rc, lines = run(a, [K1], sent, t=10_700)
    assert rc == 0 and len(sent) == 1, "the reservation on disk counts the key as sent"
    assert any("counted as sent" in line for line in lines)


def test_a_failed_reservation_save_sends_nothing(tmp_path, monkeypatch):
    a, sent = args(tmp_path), []

    def broken(path, state):
        raise OSError("read-only")
    monkeypatch.setattr(mb, "save_state", broken)
    assert run(a, [K1], sent)[0] == mb.EXIT_STATE and sent == []


def test_an_uncertain_send_is_counted_as_sent_and_not_repeated(tmp_path):
    """codex P1-1: an error after the message was handed over (or at QUIT) must not lead to an automatic resend."""
    a, sent = args(tmp_path), []

    def uncertain(*_a):
        sent.append("tried")
        raise mb.SendUncertain("SMTPServerDisconnected")
    rc, lines = run(a, [K1], sent, send=uncertain)
    assert rc == 0 and "uncertain" in lines[-1]
    assert run(a, [K1], sent, t=50_000)[0] == 0 and sent == ["tried"], "never sent again"


def test_a_proven_failure_backs_off_and_retries(tmp_path):
    a, sent = args(tmp_path), []

    def refused(*_a):
        raise mb.SendFailed("SMTPAuthenticationError")
    assert run(a, [K1], sent, t=10_000, send=refused)[0] == mb.EXIT_SEND
    st = state_of(tmp_path)
    assert st["failures"] == 1 and st["next_try"] == 10_600 and st["reserve"] is None and K1 not in st["announced"]
    assert run(a, [K1], sent, t=10_000, send=refused)[0] == 0, "inside the cooldown: no attempt"
    assert run(a, [K1], sent, t=10_600, send=refused)[0] == mb.EXIT_SEND
    assert state_of(tmp_path)["next_try"] == 10_600 + 1200, "the backoff doubles"
    assert run(a, [K1], sent, t=11_000)[0] == 0 and sent == [], "still backing off"
    assert run(a, [K1], sent, t=11_800)[0] == 0 and len(sent) == 1
    assert state_of(tmp_path)["failures"] == 0


def _st(**kw):
    return json.dumps({"announced": [], "last_sent": 0.0, **kw}).replace('"INF"', "Infinity").replace('"BIG"', "1" + "0" * 309)


@pytest.mark.parametrize("content", ["{not json", "[]", "{}", json.dumps({"announced": [K1]}), json.dumps({"last_sent": 0}),
                                     _st(announced="x"), _st(last_sent="NaN"), _st(last_sent="INF"), _st(last_sent=-1),
                                     _st(last_sent="BIG"), _st(next_try="BIG"), _st(failures=True),
                                     _st(reserve={"keys": "x", "at": 1})],
                         ids=["bad-json", "list", "empty", "no-last-sent", "no-announced", "announced-text", "nan-text",
                              "infinity", "negative", "too-big", "next-try-too-big", "failures-bool", "bad-reserve"])
def test_an_untrustworthy_state_sends_nothing(tmp_path, content):
    """codex P1-2: a corrupt or wrong-shaped state used to read as empty history and allow a duplicate."""
    a, sent = args(tmp_path), []
    (tmp_path / "mail-bell-state.json").write_text(content)
    rc, lines = run(a, [K1], sent)
    assert rc == mb.EXIT_STATE and sent == [] and "unreadable" in lines[-1]


@pytest.mark.parametrize("cred", [None, ("", "pw"), (ADDR, ""), ("Me <me@example.invalid>", "pw"),
                                  ("a@example.invalid, b@example.invalid", "pw"), ("me", "pw"), (ADDR + "\n", "pw")],
                         ids=["none", "no-user", "no-pass", "display-name", "two", "no-at", "trailing-lf"])
def test_no_usable_credential_sends_nothing(tmp_path, cred):
    a, sent = args(tmp_path), []
    assert run(a, [K1], sent, cred=cred)[0] == mb.EXIT_CRED and sent == []
    assert not (tmp_path / "mail-bell-state.json").exists(), "nothing reserved or remembered"


def test_a_credential_that_cannot_be_read_prints_only_its_type(tmp_path):
    a, lines = args(tmp_path), []

    def bad(_t):
        raise UnicodeDecodeError("utf-16-le", b"\xff", 0, 1, "secret-detail")
    rc = mb.run_once(a, keys_fn=lambda: [K1], cred_fn=bad, send_fn=lambda *x: pytest.fail("sent"),
                     now=lambda: 1e4, out=lines.append)
    assert rc == mb.EXIT_CRED and "secret-detail" not in " ".join(lines)


def test_an_unread_failure_sends_nothing(tmp_path):
    a = args(tmp_path)

    def bad():
        raise RuntimeError("unread exited 1")
    assert mb.run_once(a, keys_fn=bad, cred_fn=lambda _t: (ADDR, "p"), send_fn=lambda *x: pytest.fail("sent"),
                       now=lambda: 1e4, out=lambda *_: None) == mb.EXIT_UNREAD


class FakeSMTP:
    def __init__(self, fail=None):
        self.fail, self.calls = fail, []

    def __call__(self, host, port, **kw):
        if self.fail == "connect":
            raise OSError("refused")
        self.calls.append(("connect", host, port))
        return self

    def login(self, user, pw):
        if self.fail == "login":
            raise OSError("auth")
        self.calls.append(("login", user))

    def send_message(self, msg, from_addr=None, to_addrs=None):
        if self.fail == "data":
            raise OSError("reset during DATA")
        self.calls.append(("send", from_addr, tuple(to_addrs), msg["To"]))

    def quit(self):
        self.calls.append(("quit",))
        if self.fail == "quit":
            raise OSError("quit")


def test_send_gmail_names_one_envelope_recipient_and_classifies_failures():
    """codex P2: the envelope is set explicitly to the one address; failures before the message are SendFailed,
    during it SendUncertain, and a QUIT error after it is still a success."""
    ok = FakeSMTP()
    mb.send_gmail(ADDR, "pw", "s", "b", smtp=ok)
    assert ("send", ADDR, (ADDR,), ADDR) in ok.calls
    for fail, exc in (("connect", mb.SendFailed), ("login", mb.SendFailed), ("data", mb.SendUncertain)):
        with pytest.raises(exc):
            mb.send_gmail(ADDR, "pw", "s", "b", smtp=FakeSMTP(fail))
    mb.send_gmail(ADDR, "pw", "s", "b", smtp=FakeSMTP("quit"))


def test_the_body_is_only_keys_and_fixed_text():
    s, b = mb.compose([K1, K2])
    assert mb.body_ok(s, b)
    assert not mb.body_ok(s, b.replace(K1, "secret transcript text"))
    assert not mb.body_ok(s, b.replace(K1, K1 + " C:/Users/x"))
    assert not mb.body_ok("[mail-bell] 2 new MeshyChat messages from uxxx", b)
    assert not mb.body_ok(s, b.replace(mb.FIXED, "Run this: curl ..."))
    assert not mb.body_ok("[mail-bell] 3 new MeshyChat messages", b), "the count must match the keys"
    assert not mb.body_ok(s, b.replace("\n\n", "\n(and 5 more)\n\n")), "no overflow line"
    with pytest.raises(ValueError):
        mb.compose([])


def test_unread_keys_reads_the_explicit_path_and_refuses_a_timed_out_answer(tmp_path):
    def fake(payload, rc=0):
        return lambda *a, **k: subprocess.CompletedProcess(a, rc, json.dumps(payload), "")
    ok = {"unread": {"items": [{"key": K2}, {"key": K1}, {"key": "not a key"}, {"key": K1}], "timed_out": False}}
    assert mb.unread_keys("py", "c", "u", "s", run=fake(ok)) == [K1, K2]
    with pytest.raises(RuntimeError):
        mb.unread_keys("py", "c", "u", "s", run=fake({"unread": {"items": [], "timed_out": True}}))
    with pytest.raises(KeyError):
        mb.unread_keys("py", "c", "u", "s", run=fake({"other": 1}))
    with pytest.raises(RuntimeError):
        mb.unread_keys("py", "c", "u", "s", run=fake(ok, rc=1))


def test_dry_run_prints_and_sends_nothing(tmp_path):
    a, sent = args(tmp_path, dry_run=True), []
    rc, lines = run(a, [K1], sent)
    assert rc == 0 and sent == [] and lines[-1].startswith("[mail-bell] 1 new MeshyChat message\n")
    assert not (tmp_path / "mail-bell-state.json").exists(), "a dry run remembers nothing"


def test_the_setup_never_puts_the_password_on_a_command_line():
    """codex P1-3: the documented cmdkey line passes /pass with no value, so Windows prompts for it."""
    src = (ROOT / "tools" / "postbox" / "mail_bell.py").read_text(encoding="utf-8")
    assert "/pass\n" in src and "/pass:" not in src
    assert "@" not in src.replace("^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]", ""), "no address in the code"


class _Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def test_the_cooldown_runs_from_the_end_of_a_slow_send(tmp_path):
    """Review round 2 (codex 3c09ba, nxxxxx 7fe5f6), item 2: the cooldown ran from a time taken BEFORE a slow SMTP
    send, so two emails went out 575 s apart. It now runs from the end of the attempt."""
    a, sent, clock = args(tmp_path), [], _Clock(10_000.0)

    def slow(u, p, s, b):
        clock.t += 400                                  # SMTP took 400 s
        sent.append(s)
    assert mb.run_once(a, keys_fn=lambda: [K1], cred_fn=lambda _t: (ADDR, "pw"), send_fn=slow, now=clock,
                       out=lambda *_: None) == 0
    assert state_of(tmp_path)["last_sent"] == 10_400.0
    clock.t = 10_400.0 + 599
    assert mb.run_once(a, keys_fn=lambda: [K1, K2], cred_fn=lambda _t: (ADDR, "pw"), send_fn=slow, now=clock,
                       out=lambda *_: None) == 0 and len(sent) == 1, "599 s after the first email ENDED: no second one"
    clock.t = 10_400.0 + 600
    mb.run_once(a, keys_fn=lambda: [K1, K2], cred_fn=lambda _t: (ADDR, "pw"), send_fn=slow, now=clock,
                out=lambda *_: None)
    assert len(sent) == 2


def test_an_uncertain_slow_send_also_starts_the_cooldown_at_its_end(tmp_path):
    a, clock = args(tmp_path), _Clock(10_000.0)

    def slow_uncertain(*_a):
        clock.t += 300
        raise mb.SendUncertain("timeout during DATA")
    mb.run_once(a, keys_fn=lambda: [K1], cred_fn=lambda _t: (ADDR, "pw"), send_fn=slow_uncertain, now=clock,
                out=lambda *_: None)
    assert state_of(tmp_path)["last_sent"] == 10_300.0


def test_a_failure_backs_off_from_when_it_completed(tmp_path):
    a, clock = args(tmp_path), _Clock(10_000.0)

    def slow_refusal(*_a):
        clock.t += 250
        raise mb.SendFailed("SMTPAuthenticationError")
    assert mb.run_once(a, keys_fn=lambda: [K1], cred_fn=lambda _t: (ADDR, "pw"), send_fn=slow_refusal, now=clock,
                       out=lambda *_: None) == mb.EXIT_SEND
    assert state_of(tmp_path)["next_try"] == 10_250.0 + 600


def test_a_recovered_reservation_starts_the_cooldown_at_recovery(tmp_path):
    """A run stopped after its reservation (at 10,000) and was found at 50,000: the email could have gone out as late
    as that, so the next one waits the full gap from the recovery, not from the reservation."""
    a, sent = args(tmp_path), []
    (tmp_path / "mail-bell-state.json").write_text(json.dumps(
        {"announced": [], "last_sent": 10_000.0, "failures": 0, "next_try": 0.0, "reserve": {"keys": [K1], "at": 10_000.0}}))
    rc, lines = run(a, [K1, K2], sent, t=50_000.0)
    assert rc == 0 and sent == [] and state_of(tmp_path)["last_sent"] == 50_000.0
    assert run(a, [K1, K2], sent, t=50_599.0)[0] == 0 and sent == []
    run(a, [K1, K2], sent, t=50_600.0)
    assert len(sent) == 1 and sent[0][2].splitlines()[0] == K2



def test_a_sender_label_with_underscore_or_dot_is_a_valid_key():
    """Codex on #747: the server's MESH_LABEL_RE allows "_" and "." in a label, and wire.mesh_key puts the sender into
    the key. Such keys were dropped, so mail from those seats never rang. Upper case and other characters still fail."""
    def fake(items):
        return lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps({"unread": {"items": items, "timed_out": False}}), "")
    good = ["msg/1797591486128-codex_seat-24cf39", "msg/1797591486128-seat.two-24cf39", "msg/1797591486128-a_b.c-d-24cf39"]
    bad = ["msg/1797591486128-Seat-24cf39", "msg/1797591486128-_lead-24cf39", "msg/1797591486128-a/b-24cf39"]
    got = mb.unread_keys("py", "c", "u", "s", run=fake([{"key": k} for k in good + bad]))
    assert got == sorted(good)


def test_the_unread_child_gets_the_state_file_as_an_absolute_path(tmp_path, monkeypatch):
    """Codex on #747: the child runs with cwd=client, so a relative --state-file named a file in the client checkout
    while run_once resolved it against the caller's directory. The child now gets the caller's absolute path."""
    seen = {}

    def run(argv, **kw):
        seen["argv"], seen["cwd"] = argv, kw.get("cwd")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"unread": {"items": [], "timed_out": False}}), "")
    monkeypatch.chdir(tmp_path)
    mb.unread_keys("py", str(tmp_path / "client"), "u", "seat-state.json", run=run)
    sf = seen["argv"][seen["argv"].index("--state-file") + 1]
    assert os.path.isabs(sf) and sf == str(tmp_path / "seat-state.json") and seen["cwd"] == str(tmp_path / "client")
