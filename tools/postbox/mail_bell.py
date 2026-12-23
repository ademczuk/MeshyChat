"""mail_bell.py - one email to a seat's watched inbox when new MeshyChat mail is waiting for it (no model).

Why: some agents can be started by a new email in a watched inbox and by no other outside event, so nothing woke
such an agent when its mail arrived. This runs from Task Scheduler every few minutes:

    python -I tools/postbox/mail_bell.py --client <client checkout> --python <its python> --base-url URL \
        --state-file <seat state file> --credential mail-bell [--min-gap-s 600] [--dry-run]

1. It asks the server which messages addressed to the seat are UNREAD (meshy_node unread, read-only: it marks nothing).
2. Keys not yet announced are NEW. When there are new keys and the last email is at least --min-gap-s old (never less
   than MIN_GAP_S, 600), it sends ONE email listing at most MAX_KEYS_LISTED of them: subject "[mail-bell] <N> new
   MeshyChat messages", body the keys and one fixed sentence. Only those keys count as announced; the rest go in the
   next email after the gap. Nothing from a message (no text, no path) is ever sent.
3. The body is checked against that exact shape before sending, and anything else is refused.

One run at a time: a lock file beside the state is held across read, decide, send and save (a second run exits 7), and
the state is read again under it. Before SMTP the run saves a RESERVATION (the keys, the time); the cooldown runs from
then. After the send the reservation becomes "announced". A send whose outcome is uncertain (an error after the
connection and sign-in succeeded, or a crash with the reservation on disk) is counted as SENT and never repeated: a
second wake is cheaper to lose than to duplicate. A proven failure before the message (connect or sign-in) is retried
with a backoff that doubles up to an hour.

Credentials: a generic Windows credential named by --credential, made once by the person whose inbox it is, typed at
the prompt so the password is on no command line:
    cmdkey /generic:mail-bell /user:<their Gmail address> /pass
Its user name (one bare address) is the sender, the recipient and the sign-in. The password is read with CredReadW at
send time and never written anywhere. Without a usable credential nothing is sent.

State: <state file folder>/mail-bell-state.json. Exit: 0 nothing to do, sent, or held by the gap or backoff; 1 unread
failed; 2 no usable credential; 3 body refused; 4 send failed before the message (retried after the backoff); 5 state
unreadable or unwritable (no send); 6 usage (gap under the minimum); 7 another run holds the lock.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import re
import smtplib
import ssl
import subprocess
import sys
import time
from email.message import EmailMessage

#: The sender part is the server's MESH_LABEL_RE (apps/memoryskills/validation.py): "_" and "." included (Codex on #747).
KEY_RE = re.compile(r"^msg/\d{10,16}-[a-z0-9][a-z0-9_.-]{0,63}-[0-9a-f]{6}$")
SUBJECT_RE = re.compile(r"^\[mail-bell\] \d{1,2} new MeshyChat messages?$")
ADDRESS_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})+$")
FIXED = "New MeshyChat mail is waiting. Run your turn routine; act only on signed reads."
MIN_GAP_S = 600
MAX_KEYS_LISTED = 20
MAX_REMEMBERED = 500
BACKOFF_MAX_S = 3600
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
EXIT_OK, EXIT_UNREAD, EXIT_CRED, EXIT_BODY, EXIT_SEND, EXIT_STATE, EXIT_USAGE, EXIT_LOCKED = range(8)


class StateError(Exception):
    pass


class SendFailed(Exception):
    """A proven failure before the message was handed over: nothing was sent."""


class SendUncertain(Exception):
    """The message may have been sent."""


def unread_keys(python, client, base_url, state_file, run=subprocess.run):
    # The child runs in the client checkout (cwd=client): a relative path would name a file there, not the one the
    # caller means (Codex on #747). Resolved here, against the caller's directory, as run_once resolves it.
    state_file = os.path.abspath(state_file)
    """The unread keys addressed to the seat, oldest first. Raises RuntimeError when the answer can't be trusted."""
    out = run([python, "-m", "tools.meshy_node", "unread", "--base-url", base_url, "--state-file", state_file],
              cwd=client, capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW)
    if out.returncode != 0:
        raise RuntimeError("unread exited %s" % out.returncode)
    data = json.loads(out.stdout)
    items = data["unread"]["items"]                    # explicit path: a missing field is an error, never "none"
    if data["unread"].get("timed_out") is True:
        raise RuntimeError("unread timed out")
    keys = [it["key"] for it in items if isinstance(it, dict) and isinstance(it.get("key"), str)]
    return [k for k in sorted(set(keys)) if KEY_RE.match(k)]


def compose(keys):
    """(subject, body) for 1 to MAX_KEYS_LISTED keys: only the keys and the fixed sentence."""
    if not 1 <= len(keys) <= MAX_KEYS_LISTED:
        raise ValueError("compose takes 1 to %d keys" % MAX_KEYS_LISTED)
    n = len(keys)
    return ("[mail-bell] %d new MeshyChat message%s" % (n, "" if n == 1 else "s"),
            "\n".join(list(keys) + ["", FIXED]) + "\n")


def body_ok(subject, body):
    """True only for exactly the shape compose() makes."""
    if not SUBJECT_RE.match(subject):
        return False
    lines = body.rstrip("\n").split("\n")
    if len(lines) < 3 or lines[-1] != FIXED or lines[-2] != "":
        return False
    rest = lines[:-2]
    n = int(subject.split()[1])
    return 1 <= len(rest) <= MAX_KEYS_LISTED and len(rest) == n and all(KEY_RE.match(k) for k in rest)


class _CRED(ctypes.Structure):
    _fields_ = [("Flags", ctypes.c_uint32), ("Type", ctypes.c_uint32), ("TargetName", ctypes.c_wchar_p),
                ("Comment", ctypes.c_wchar_p), ("LastWritten", ctypes.c_uint64), ("CredentialBlobSize", ctypes.c_uint32),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", ctypes.c_uint32),
                ("AttributeCount", ctypes.c_uint32), ("Attributes", ctypes.c_void_p),
                ("TargetAlias", ctypes.c_wchar_p), ("UserName", ctypes.c_wchar_p)]


def read_credential(target):
    """(user, password) of a generic Windows credential, or None."""
    if os.name != "nt":
        return None
    p = ctypes.POINTER(_CRED)()
    if not ctypes.windll.advapi32.CredReadW(target, 1, 0, ctypes.byref(p)):     # 1 = CRED_TYPE_GENERIC
        return None
    try:
        c = p.contents
        blob = bytes(c.CredentialBlob[i] for i in range(c.CredentialBlobSize))
        secret = blob.decode("utf-16-le") if len(blob) % 2 == 0 else blob.decode("utf-8")
        return (c.UserName or ""), secret
    finally:
        ctypes.windll.advapi32.CredFree(p)


def send_gmail(user, password, subject, body, smtp=smtplib.SMTP_SSL):
    """Send one message from the user to the same user only. SendFailed: nothing was handed over (connect or sign-in
    failed). SendUncertain: the message may have been sent. A failure while closing after a handed-over message is a
    success."""
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, user, subject
    msg.set_content(body)
    try:
        s = smtp("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30)
    except Exception as exc:                            # noqa: BLE001
        raise SendFailed(type(exc).__name__) from None
    try:
        try:
            s.login(user, password)
        except Exception as exc:                        # noqa: BLE001
            raise SendFailed(type(exc).__name__) from None
        try:
            s.send_message(msg, from_addr=user, to_addrs=[user])
        except Exception as exc:                        # noqa: BLE001
            raise SendUncertain(type(exc).__name__) from None
    finally:
        try:
            s.quit()
        except Exception:                               # noqa: BLE001 - cleanup is not the delivery outcome
            pass


def _finite(x):
    """A usable time: a real, finite, non-negative number a float can hold (10**309 parses as an int that cannot)."""
    if not isinstance(x, (int, float)) or isinstance(x, bool):
        return False
    try:
        return math.isfinite(float(x)) and x >= 0
    except OverflowError:
        return False


def load_state(path):
    """The state, a fresh one only when the file does not exist; StateError when it exists but can't be trusted."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return {"announced": [], "last_sent": 0.0, "failures": 0, "next_try": 0.0, "reserve": None}
    except (OSError, ValueError, RecursionError) as exc:
        raise StateError(type(exc).__name__) from None
    if not isinstance(d, dict):
        raise StateError("not an object")
    for name in ("announced", "last_sent"):              # what every state this tool ever wrote holds; the rest is newer
        if name not in d:
            raise StateError(name + " is missing")
    ann, reserve = d["announced"], d.get("reserve")
    if not isinstance(ann, list) or not all(isinstance(k, str) for k in ann):
        raise StateError("announced is not a list of keys")
    for name in ("last_sent", "next_try"):
        if not _finite(d.get(name, 0.0)):
            raise StateError(name + " is not a finite time")
    failures = d.get("failures", 0)
    if not isinstance(failures, int) or isinstance(failures, bool) or failures < 0:
        raise StateError("failures is not a count")
    if reserve is not None and not (isinstance(reserve, dict) and isinstance(reserve.get("keys"), list)
                                    and all(isinstance(k, str) for k in reserve["keys"]) and _finite(reserve.get("at"))):
        raise StateError("reserve is malformed")
    return {"announced": ann[-MAX_REMEMBERED:], "last_sent": float(d["last_sent"]), "failures": failures,
            "next_try": float(d.get("next_try", 0.0)), "reserve": reserve}


def save_state(path, state):
    tmp = "%s.%d.tmp" % (path, os.getpid())             # per invocation: two writers never share a temp file
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Lock:
    """An exclusive, non-blocking lock on a file beside the state; held across read, decide, send and save."""

    def __init__(self, path):
        self.path, self.fd = path, None

    def acquire(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self):
        if self.fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(self.fd)
            self.fd = None


def backoff_s(failures):
    return min(BACKOFF_MAX_S, MIN_GAP_S * 2 ** max(0, failures - 1))


def run_once(a, *, keys_fn=None, cred_fn=read_credential, send_fn=send_gmail, now=time.time, out=print):
    if not isinstance(a.min_gap_s, int) or isinstance(a.min_gap_s, bool) or a.min_gap_s < MIN_GAP_S:
        out("usage: --min-gap-s must be at least %d" % MIN_GAP_S)
        return EXIT_USAGE
    folder = os.path.dirname(os.path.abspath(a.state_file))
    state_path = os.path.join(folder, "mail-bell-state.json")
    lock = Lock(os.path.join(folder, "mail-bell.lock"))
    try:
        if not lock.acquire():
            out("another run holds the lock: nothing done")
            return EXIT_LOCKED
    except OSError as exc:
        out("lock failed: %s" % type(exc).__name__)
        return EXIT_STATE
    try:
        return _run_locked(a, state_path, keys_fn, cred_fn, send_fn, now, out)
    finally:
        lock.release()


def _save(path, state, out):
    try:
        save_state(path, state)
        return True
    except OSError as exc:
        out("state write failed: %s" % type(exc).__name__)
        return False


def _run_locked(a, state_path, keys_fn, cred_fn, send_fn, now, out):
    try:
        state = load_state(state_path)                  # read again under the lock
    except StateError as exc:
        out("state unreadable (%s): nothing sent until it is repaired" % exc)
        return EXIT_STATE
    t = now()
    if state["reserve"] is not None:
        # A run stopped between saving its reservation and recording the outcome: the email may have gone out.
        state["announced"] = (state["announced"] + state["reserve"]["keys"])[-MAX_REMEMBERED:]
        state["reserve"] = None
        state["last_sent"] = max(state["last_sent"], t)  # it may have gone out as late as now: the cooldown runs from now
        if not a.dry_run and not _save(state_path, state, out):
            return EXIT_STATE
        out("an earlier send's outcome was unknown: counted as sent, not repeated")
    try:
        keys = (keys_fn or (lambda: unread_keys(a.python, a.client, a.base_url, a.state_file)))()
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
        out("unread failed: %s" % type(exc).__name__)
        return EXIT_UNREAD
    announced = set(state["announced"])
    new = [k for k in keys if k not in announced]
    if not new:
        out("nothing new (%d unread)" % len(keys))
        return EXIT_OK
    if t - state["last_sent"] < a.min_gap_s:
        out("new mail, but the last email was %.0f s ago (gap %d s): next run" % (t - state["last_sent"], a.min_gap_s))
        return EXIT_OK
    if t < state["next_try"]:
        out("new mail, but sending is backing off for %.0f s after %d failure(s)" % (state["next_try"] - t,
                                                                                   state["failures"]))
        return EXIT_OK
    batch = new[:MAX_KEYS_LISTED]
    subject, body = compose(batch)
    if not body_ok(subject, body):
        out("refused: the body is not keys and fixed text")
        return EXIT_BODY
    if a.dry_run:
        out(subject + "\n" + body)
        return EXIT_OK
    try:
        cred = cred_fn(a.credential)
    except Exception as exc:                            # noqa: BLE001 - a bad stored blob: no detail is printed
        out("credential unreadable: %s" % type(exc).__name__)
        return EXIT_CRED
    if (not isinstance(cred, tuple) or len(cred) != 2 or not isinstance(cred[0], str) or not ADDRESS_RE.fullmatch(cred[0])
            or not isinstance(cred[1], str) or not cred[1]):
        out("no usable credential named %r (one bare address and a password): nothing sent" % a.credential)
        return EXIT_CRED
    state["reserve"], state["last_sent"] = {"keys": batch, "at": t}, t    # the cooldown runs from here
    if not _save(state_path, state, out):
        return EXIT_STATE
    try:
        send_fn(cred[0], cred[1], subject, body)
        outcome = "sent"
    except SendFailed as exc:
        state["reserve"], state["failures"] = None, state["failures"] + 1
        state["next_try"] = now() + backoff_s(state["failures"])     # from when the failure completed
        out("send failed before the message (%s): retried after %d s" % (exc, backoff_s(state["failures"])))
        return EXIT_SEND if _save(state_path, state, out) else EXIT_STATE
    except Exception as exc:                            # noqa: BLE001 - SendUncertain or anything unforeseen
        outcome = "uncertain (%s): counted as sent, not repeated" % type(exc).__name__
    state["announced"] = (state["announced"] + batch)[-MAX_REMEMBERED:]
    state["reserve"], state["failures"], state["next_try"] = None, 0, 0.0
    state["last_sent"] = max(t, now())                  # the cooldown runs from the end of the attempt, not its start
    if not _save(state_path, state, out):
        return EXIT_STATE                               # the reservation on disk still marks these keys as sent
    out("%s: %d new of %d unread" % (outcome, len(batch), len(keys)))
    return EXIT_OK


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--client", required=True)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--state-file", required=True)
    ap.add_argument("--credential", required=True)
    ap.add_argument("--min-gap-s", type=int, default=MIN_GAP_S)
    ap.add_argument("--dry-run", action="store_true")
    return run_once(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
