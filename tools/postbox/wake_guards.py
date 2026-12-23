"""Wake guards for the Claude channel (C4; spec c4-wake-guards SPEC-v1, kxxx, 8 Dec 2026): fewer wake-ups of a seat
without losing or hiding mail. Each guard is OFF unless its setting is in the identity's config.json entry, like
#199's hold_cc_without_ack, and a malformed setting is one [PROBLEM] notice with the guard left off (a malformed
operator_peer_ids leaves BOTH guards off: it behaves like the guard settings left out).

  wake_cooldown_s   G2: after a push, ordinary mail waits until the cooldown ends and then goes as ONE batch. Never
                    held: anything settle_bypass wakes at once for (an edit, a listener or supervisor problem, a seat
                    directive, an urgent message outside quiet hours, a recovered message), and a message addressed
                    "to" this seat that asks for a reply (requires_ack true), whose spool line carries no requires_ack
                    at all (absent frame data keeps today's wake rule), or that comes from an operator voice (below).
                    DEFERRAL CAP: no message waits longer than wake_max_defer_s (default 180) after it ARRIVED, so a
                    busy thread cannot starve an ask. The cap is counted over FRESH mail only: a line released from
                    an earlier hold is old by design and never ends the wait of the mail beside it.
  wake_hop_limit    G4: wakes caused by one sender inside a rolling hour. Past the limit, that sender's further
                    ordinary mail is HELD through the bank's existing hold (#199): it wakes nobody and is delivered,
                    with the "held:" line, at the seat's next real wake. ONLY mail whose requires_ack is an explicit
                    false is held, "to" or cc: a line that asks for a reply, or carries no flag, always wakes (r2:
                    a cc copy that asked was held). A change of the hop limit or of the exempt peers releases what
                    the old rule held (the held line's reason names the rule it was held under). Keyed by the
                    server-assigned from_peer_id, because the spool's routing has no thread field
                    (delivery_bank.routing). The count resets only with time (the window rolls), by hand (create
                    <log>.channel.guards.reset, or delete the state file; either also releases what the limit
                    held, and only the marker is safe against a save in flight), or when a message from a peer id listed in
                    operator_peer_ids is delivered (server-assigned, never message text, which a peer writes).
  operator voices   An operator_relay frame carries no directive flag in the spool, so the guards cannot tell the
                    operator's relayed words from a voice's ordinary mail. Mail from a voice is therefore never held
                    by the hop limit, and mail addressed "to" this seat from a voice never waits for the cooldown.
                    The voices are PINNED_OPERATOR_PEER_IDS (the peer ids of tools/meshy_node/node.py
                    OPERATOR_VOICES) plus whatever operator_peer_ids lists: the setting can add to the pinned set
                    and can never take a voice out of it (r1: an opt-in list let a hop limit hold a relay until it
                    expired). Only a LISTED peer resets the counts.
  G7                a pass that holds or defers records {reason, keys, at} in the state file until the next wake,
                    and status_row() turns the state into one line per identity.

State lives beside the spool, in <log>.channel.guards.json: one file per identity, so one seat's cooldown or count never
touches another's. It only ever DELAYS a notice: nothing is committed while a pass is held, the spool keeps the mail,
and a corrupt, oversized or unreadable state file means no guard state (deliver as today), never a false hold.

TIME. Waits are counted in time elapsed within one boot: the state keeps an anchor (wall clock, monotonic clock) and
the guards judge by "anchor wall time + monotonic time since". A wall clock that steps back therefore cannot lengthen a
cooldown, a deferral or a sender's hour. With a cooldown set, the deferral cap is counted that way from the first pass
that sees the mail, BEFORE the channel's settle window or the cooldown may hold it, so the settle window cannot stretch
the cap either (r2). Each waiting message keeps its own record, by its identity (r4), and the batch is due when the
first of them is: a message that joins or leaves the batch cannot move another message's deadline. When the two clocks disagree by more than CLOCK_TOLERANCE_S (a large step, a suspend, a reboot,
which restarts the monotonic clock) the saved times cannot be trusted: nothing is held on them, mail that was already
waiting goes at once past both windows, and the history starts again.

SIZE. The history is one row per push, [time, sender index...], at most MAX_PUSHES rows of at most MAX_PUSH_PEERS
senders out of at most MAX_PEERS names, so the file stays under STATE_MAX_BYTES by construction, whatever the hop
limit; the writer checks the size before it replaces the file and drops the oldest rows first if it ever had to.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import stat
import tempfile
import time
import uuid

COOLDOWN_MAX_S = 3600
DEFER_DEFAULT_S = 180
DEFER_MAX_S = 900
HOP_WINDOW_S = 3600
HOP_LIMIT_MAX = 1000
HOP_REASON = "hop_limit"            # the bank keeps "hop_limit:<state generation>.<rule>" as the hold's reason
STATE_VERSION = 5
STATE_SUFFIX = ".channel.guards.json"
RESET_SUFFIX = ".channel.guards.reset"      # the reset by hand: create this file beside the state file
STATE_MAX_BYTES = 256 * 1024        # a bigger file is not ours: read as unreadable, never parsed whole
MAX_PUSHES = 3600                   # the channel makes one pass a second at most
MAX_PUSH_PEERS = 12                 # delivery_bank.MAX_EVENTS: a push carries no more messages than that
MAX_PEERS = 256
PEER_MAX_CHARS = 64
REASON_KEYS = 20
KEY_MAX_CHARS = 128
MAX_WAITS = 12                      # one record per waiting message; a batch carries at most that many
WAIT_ID_MAX = 160
EPOCH_MAX = 10 ** 11                # an int, so a number of any size is compared without float maths
CLOCK_TOLERANCE_S = 5.0
REPLACE_TRIES = 5                   # Windows: os.replace fails while another process has the target open

#: The operator voices, by server-assigned peer id: a copy of the keys of tools/meshy_node/node.py OPERATOR_VOICES.
#: A copy because an installed postbox folder holds tools/postbox only; tests/test_wake_guards.py fails when the two
#: sets differ.
PINNED_OPERATOR_PEER_IDS = frozenset((
    "0447bf92-25fb-5230-b531-5a0d9c00d8c7",
    "610170d5-09fb-5385-9ea4-fc3df696b431",
    "a2b5be8f-aa4f-5634-8b28-97de57204a14",
    "d0ebe226-1a66-5089-9cf3-affdcaab9e53",
))


def now():
    """The wall clock (a seam for tests). The spool's rx_at is this box's own wall time."""
    return time.time()


def mono():
    """The monotonic clock (a seam for tests): system-wide within a boot, so it survives a channel restart."""
    return time.monotonic()


def _time_ok(value):
    """A number that can be a time or an age: an int or a finite float from 0 to EPOCH_MAX. The range is checked on
    the int itself, so a 400-digit integer is refused instead of raising OverflowError in float maths (r1)."""
    if type(value) is int:
        return 0 <= value <= EPOCH_MAX
    return type(value) is float and math.isfinite(value) and 0 <= value <= EPOCH_MAX


def _seconds(value, top):
    """The value as float seconds when it is a number above 0 and up to top, else None. Booleans are refused
    (type(True) is not int, unlike isinstance), and an int is range-checked before it becomes a float."""
    if type(value) is int:
        return float(value) if 0 < value <= top else None
    if type(value) is float and math.isfinite(value) and 0 < value <= top:
        return value
    return None


def _ms(t):
    """t on the millisecond grid, never later than t: a time stored this way is never in the future of its clock."""
    q = round(t, 3)
    return q if q <= t else round(q - 0.001, 3)


def _short(value):
    try:
        return repr(value)[:80]
    except Exception:  # noqa: BLE001 - a value too deep or too big to print is still only a bad setting
        return "<%s>" % type(value).__name__


def canon_peer(value):
    """A peer id the way the server writes it (a lowercase UUID with hyphens) when it is a UUID in any spelling, the
    string itself when it is not one, and None for anything that is not a short non-empty string."""
    if not isinstance(value, str) or not value or len(value) > PEER_MAX_CHARS:
        return None
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return value


def _operator_ids(value):
    """The listed operator peer ids in canonical form, or None when the setting is not a list of UUIDs."""
    if not isinstance(value, list) or len(value) > MAX_PEERS:
        return None
    out = []
    for p in value:
        if not isinstance(p, str) or not p or len(p) > PEER_MAX_CHARS:
            return None
        try:
            out.append(str(uuid.UUID(p)))
        except (ValueError, AttributeError, TypeError):
            return None
    return tuple(out)


def _say(report, text):
    if report is None:
        return
    try:
        report(text)
    except Exception:  # noqa: BLE001 - the report is bookkeeping; a failed write must never stop delivery
        pass


class Settings:
    """The guards this identity turned on. All zero/empty when nothing is set."""

    def __init__(self, cooldown_s=0, max_defer_s=DEFER_DEFAULT_S, hop_limit=0, operator_peer_ids=()):
        self.cooldown_s, self.max_defer_s = cooldown_s, max_defer_s
        self.hop_limit = hop_limit
        self.reset_peers = frozenset(operator_peer_ids)                     # a delivery from one clears every count
        self.exempt_peers = PINNED_OPERATOR_PEER_IDS | self.reset_peers     # never held; "to" mail never deferred

    @property
    def active(self):
        return bool(self.cooldown_s or self.hop_limit)


def settings(ident, report=None):
    """Read the guard settings once. Each malformed value is reported through report and turns ITS guard off: a typo
    neither holds mail nor passes unseen. A malformed operator_peer_ids turns BOTH guards off: the peers it meant to
    exempt cannot be told from the rest, and guarding without them would hold or defer their mail on a typo."""
    name = ident.get("name")
    cooldown, defer, hop, ops = 0, float(DEFER_DEFAULT_S), 0, ()
    if "wake_cooldown_s" in ident:
        v = ident["wake_cooldown_s"]
        s = _seconds(v, COOLDOWN_MAX_S)
        if s is not None:
            cooldown = s
        else:
            _say(report, "%s: wake_cooldown_s=%s is not a number of seconds above 0 and up to %d; no cooldown"
                 % (name, _short(v), COOLDOWN_MAX_S))
    if "wake_max_defer_s" in ident:
        v = ident["wake_max_defer_s"]
        s = _seconds(v, DEFER_MAX_S)
        if s is not None:
            defer = s
        else:
            cooldown = 0
            _say(report, "%s: wake_max_defer_s=%s is not a number of seconds above 0 and up to %d; no cooldown"
                 % (name, _short(v), DEFER_MAX_S))
    if "wake_hop_limit" in ident:
        v = ident["wake_hop_limit"]
        if type(v) is int and 1 <= v <= HOP_LIMIT_MAX:
            hop = v
        else:
            _say(report, "%s: wake_hop_limit=%s is not a whole number from 1 to %d; no hop limit"
                 % (name, _short(v), HOP_LIMIT_MAX))
    if "operator_peer_ids" in ident:
        v = ident["operator_peer_ids"]
        ids = _operator_ids(v)
        if ids is not None:
            ops = ids
        elif cooldown or hop:
            cooldown, hop = 0, 0
            _say(report, "%s: operator_peer_ids=%s is not a list of peer ids (UUIDs); no cooldown and no hop limit "
                         "until it is fixed" % (name, _short(v)))
        else:
            # No wake guard is on, so there is nothing to turn off: the list is simply not used (pxx).
            _say(report, "%s: operator_peer_ids=%s is not a list of peer ids (UUIDs); it is ignored, since no wake "
                         "guard is on" % (name, _short(v)))
    return Settings(cooldown, defer, hop, ops)


def state_path(ident):
    return ident["log"] + STATE_SUFFIX


def _fresh():
    return {"v": STATE_VERSION, "gen": None, "anchor": None, "last_push_at": None, "peers": [], "pushes": [],
            "defer": None, "last_reason": None, "held": []}


def _reason(value):
    if not isinstance(value, dict) or value.get("reason") not in ("cooldown", HOP_REASON):
        return None
    keys = value.get("keys")
    if not isinstance(keys, list) or len(keys) > REASON_KEYS or not _time_ok(value.get("at")) \
            or not all(isinstance(k, str) and len(k) <= KEY_MAX_CHARS for k in keys):
        return None
    return {"reason": value["reason"], "keys": list(keys), "at": value["at"]}


def _checked(data):
    """The state a saved file holds, or None when it is not one this version wrote. type() and not ==: True == 1 in
    Python, so "v": true must not pass for a version number (a reviewer c869d2 P2)."""
    if not isinstance(data, dict) or type(data.get("v")) is not int or data["v"] != STATE_VERSION:
        return None
    gen, anchor, last = data.get("gen"), data.get("anchor"), data.get("last_push_at")
    held = data.get("held", [])
    if not isinstance(held, list) or len(held) > MAX_WAITS \
            or not all(isinstance(h, str) and 0 < len(h) <= WAIT_ID_MAX for h in held):
        return None
    peers, pushes, defer = data.get("peers"), data.get("pushes"), data.get("defer")
    if not isinstance(gen, str) or not 0 < len(gen) <= 32:
        return None
    if not isinstance(anchor, list) or len(anchor) != 2 or not all(_time_ok(x) for x in anchor):
        return None
    if last is not None and not _time_ok(last):
        return None
    if not isinstance(peers, list) or len(peers) > MAX_PEERS \
            or not all(isinstance(p, str) and 0 < len(p) <= PEER_MAX_CHARS for p in peers):
        return None
    if not isinstance(pushes, list) or len(pushes) > MAX_PUSHES:
        return None
    for row in pushes:
        if not isinstance(row, list) or not 1 <= len(row) <= 1 + MAX_PUSH_PEERS or not _time_ok(row[0]) \
                or not all(type(i) is int and 0 <= i < len(peers) for i in row[1:]):
            return None
    if defer is not None:
        if not isinstance(defer, list) or not 0 < len(defer) <= MAX_WAITS:
            return None
        for rec in defer:
            if not isinstance(rec, list) or len(rec) != 3 or not isinstance(rec[0], str) \
                    or not 0 < len(rec[0]) <= WAIT_ID_MAX or not _time_ok(rec[1]) or not _time_ok(rec[2]):
                return None
    return {"v": STATE_VERSION, "gen": gen, "anchor": list(anchor), "last_push_at": last, "peers": list(peers),
            "pushes": [list(row) for row in pushes],
            "defer": None if defer is None else [list(rec) for rec in defer],
            "last_reason": _reason(data.get("last_reason")), "held": list(held)}


def load_state(path):
    """(state, ok). A missing file is a fresh state (ok); an unreadable or malformed one is a fresh state with ok
    False, so the status row can say unknown and no guard holds on the strength of a broken file. NOTHING a file can
    hold raises here: deep nesting (RecursionError), a number too big for a float, a wrong type anywhere (r1)."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return _fresh(), True
    except OSError:
        return _fresh(), False
    try:
        fd, info = _open_regular(path)
        with os.fdopen(fd, "rb") as f:
            if info.st_size > STATE_MAX_BYTES:
                return _fresh(), False
            raw = f.read(STATE_MAX_BYTES + 1)
        if len(raw) > STATE_MAX_BYTES:
            return _fresh(), False
        state = _checked(json.loads(raw.decode("utf-8")))
    except Exception:  # noqa: BLE001 - whatever the file holds, it is unreadable, never a reason to stop delivery
        return _fresh(), False
    return (state, True) if state is not None else (_fresh(), False)


def _is_link(st):
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)      # FILE_ATTRIBUTE_REPARSE_POINT (Windows)


_READ_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def _open_regular(path):
    """(fd, its fstat) of the regular file at the path, opened for reading without blocking; OSError for anything
    else. The ONE opener of the state file, for the read and for the signature alike (r4): the path is refused when
    it is a link or reparse point or not a regular file, the opened descriptor is judged again, and the path is
    checked for a link once more after the open, as the bank's open_regular_read does, so a platform without
    O_NOFOLLOW gets the same answer and a FIFO or a link swapped in neither blocks the loop nor is read."""
    st = os.lstat(path)
    if _is_link(st) or not stat.S_ISREG(st.st_mode):
        raise OSError("not a regular file: %s" % path)
    fd = os.open(path, _READ_FLAGS)
    try:
        info = os.fstat(fd)
        if _is_link(info) or not stat.S_ISREG(info.st_mode) or os.path.islink(path):
            raise OSError("not a regular file: %s" % path)
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def _gone(path):
    """True only when the path is KNOWN to be absent. A parent folder that cannot be searched, or any other error,
    is not an absence: the file may be there, so it is read as unknown, never as a reset by deletion (r7)."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def signature(path):
    """What tells one saved state file from another AND shows it can be read right now, or None when nothing
    readable is there. Taken from an OPENED descriptor, never from the path's metadata alone: a file whose read
    permission was taken away keeps its inode, mtime and size, but it no longer opens (Codex r3: a cached state kept
    a hop rule alive after the file became unreadable). The owner, mode and, on POSIX, the change time are part of
    it, so a permission change is a change."""
    try:
        fd, st = _open_regular(path)
    except OSError:
        return None
    os.close(fd)
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_mode, st.st_uid, st.st_gid,
            st.st_ctime_ns if os.name == "posix" else 0)


def _encode(state):
    return json.dumps(state, separators=(",", ":")).encode("utf-8")


def _fit(state):
    """The bytes to write, never more than the reader accepts (r1: a writer that outgrew STATE_MAX_BYTES made the
    next read discard every count). The row bounds keep a state under the limit by construction; if one ever were
    over, the oldest half of the push rows goes first, which can only let mail through, then the reason."""
    raw = _encode(state)
    while len(raw) > STATE_MAX_BYTES:
        pushes = state.get("pushes") if isinstance(state, dict) else None
        if isinstance(pushes, list) and len(pushes) > 1:
            state = dict(state, pushes=pushes[len(pushes) // 2:])
        elif isinstance(state, dict) and state.get("last_reason") is not None:
            state = dict(state, last_reason=None)
        else:
            raise ValueError("the guard state does not fit %d bytes" % STATE_MAX_BYTES)
        raw = _encode(state)
    return raw


def save_state(path, state, sleep=time.sleep):
    """Atomic replace, so a crash mid-write leaves the old file or the new one, never half of one: written, flushed
    and fsynced to a temp file in the same folder, then replaced. A link or reparse point at the path is refused (the
    write would land wherever it points). On Windows the replace is retried a few times, since it fails while another
    process has the target open (a reviewer c869d2 P2). The size limit is enforced BEFORE the replace (_fit)."""
    raw = _fit(state)
    try:
        st = os.lstat(path)
        if _is_link(st) or not stat.S_ISREG(st.st_mode):
            raise OSError("refusing to replace a non-regular guard state file: %s" % path)
    except FileNotFoundError:
        pass
    folder = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".guards-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == REPLACE_TRIES - 1:
                    raise
                sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _deferred(state):
    """The wait ids a saved state says were really DEFERRED (held by a window) or carry a reset mark: what a new
    session takes as waiting. Not every wait record: one written for a batch that was due, and pushed, was not a
    deferral (pxx C3), and a reset must not promote it."""
    return set(state.get("held") or []) | {rec[0] for rec in (state.get("defer") or []) if rec[2] >= DEFER_MAX_S}


def _there(path):
    """True when something is at the path (lstat finds it), readable or not."""
    try:
        os.lstat(path)
    except OSError:
        return False
    return True


def _key_wid(key, ver):
    """A keyed message's wait identity. The first character says which kind of identity this is, so the three kinds
    never meet: "k" a key as it is, "h" a long key cut short with a digest of the WHOLE key (two long keys with one
    beginning stay two, r5), "@" a keyless line (its arrival time, in _pending). Without the tag a long key's short
    form could equal another message's literal key, and the two shared one wait (Codex r6)."""
    if len(key) > KEY_MAX_CHARS:
        key = "h" + key[:KEY_MAX_CHARS - 41] + hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:40]
    else:
        key = "k" + key
    return "%s#%s" % (key, ver if type(ver) is int and 0 <= ver < 10 ** 9 else "")


def create_state(path, state):
    """Write the state only if NO file is at the path, in one step: FileExistsError when one is. The content is
    written and fsynced to a temp file first and then hard-linked into place, which fails when the path exists; where
    the file system has no hard links it is written with an exclusive create instead (a crash mid-write then leaves an
    unreadable file, which is read as unknown: delivered, never held)."""
    raw = _fit(state)
    folder = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".guards-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise
        except OSError:
            out = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            try:
                with os.fdopen(out, "wb") as f:
                    f.write(raw)
                    f.flush()
                    os.fsync(f.fileno())
            except BaseException:
                try:
                    os.unlink(path)         # the file this call created, half written: never left behind (Claude r10)
                except OSError:
                    pass
                raise
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def guard_time(state, wall, m):
    """(at, steady): the time the guards judge by. With an anchor it is the anchor's wall time plus the monotonic time
    since, so only elapsed time moves it; steady is False when that and the wall clock disagree by more than
    CLOCK_TOLERANCE_S (a step, a suspend, a reboot), and then nothing saved may hold mail. Without an anchor (a fresh
    state) it is the wall clock."""
    anchor = state["anchor"]
    if anchor is None:
        return wall, True
    at = anchor[0] + (m - anchor[1])
    if not abs(wall - at) <= CLOCK_TOLERANCE_S:
        return wall, False
    return at, True


def _in_window(t, at):
    return 0 <= at - t < HOP_WINDOW_S


def counts(state, at):
    """{peer id: wakes it caused inside the rolling hour that ends at the given guard time}."""
    out, peers = {}, state["peers"]
    for row in state["pushes"]:
        if _in_window(row[0], at):
            for i in row[1:]:
                out[peers[i]] = out.get(peers[i], 0) + 1
    return out


def _compact(peers, pushes):
    """Drop the names no row refers to any more, and renumber."""
    used = sorted({i for row in pushes for i in row[1:]})
    index = {old: new for new, old in enumerate(used)}
    return [peers[i] for i in used], [[row[0]] + [index[i] for i in row[1:]] for row in pushes]


class Guards:
    """One identity's guards inside the channel loop. Built once at channel start."""

    def __init__(self, ident, report=None, bypass=None, rx_epoch=None):
        self.ident = ident
        self.cfg = settings(ident, report)
        self.report = report
        self._said = set()              # the problems already reported, each once
        self.path = state_path(ident)
        self.reset_path = ident["log"] + RESET_SUFFIX
        self._loaded = None             # the signature of the state file the current pass loaded (None: none there)
        self.bypass = bypass
        self.rx_epoch = rx_epoch
        self.hop_held_keys = []         # the keys the last hop_hold predicate said the limit holds
        self._noted = None              # the hop-held key set last recorded, so a quiet pass reads nothing twice
        self._reset_failed = False      # a reset by hand failed in this pass: not tried again before the next one
        self._waiting = set()           # the wait ids the last counting pass DEFERRED (in memory)
        self._counted = False           # this process has counted a wait: _waiting is known, not guessed
        self._ready = set()             # wait ids a reset found waiting: due at once, until a push or a quiet pass
        self._present = False           # the state file was seen readable: its later absence is a deletion
        self._pass = 0                  # the channel pass this is (begin_pass counts them)
        self._recover = None            # the pass in which a reset replaced or deleted a file nobody could read;
        #                                 the next batch collected is marked due (cleared by a quiet pass)
        self._pushed = set()            # wait ids pushed since the last quiet pass: never marked again
        self._bad = False               # the last read of the state file found it unreadable (a write clears it)
        self._written = None            # the waits this process last wrote (a deletion's reset starts from them)
        self._last_cut = False          # the last counting pass saw a batch the bank cut short
        self._unsaved = False           # a reset's marks could not be saved: tried again at every counting pass
        self._before = None             # _waiting before this pass's wake_now counted (None: it did not count)
        self._cache = None              # (file signature, state) of the last GOOD read: an idle pass opens, not reads
        # The hop rule as configured: part of a hop hold's reason, so a line held under another limit or another
        # set of exempt peers is released when the rule changes (r2: a sender made exempt after its mail was held).
        self._rule = hashlib.sha256(json.dumps([self.cfg.hop_limit, sorted(self.cfg.exempt_peers)]).encode("utf-8")
                                    ).hexdigest()[:8]

    @property
    def active(self):
        return self.cfg.active

    def _load(self):
        """(state, ok) for this pass. The file is read again only when its signature changed, and only a GOOD read
        is remembered (r3: a failed read that was cached stuck until the next save, which then wiped a valid
        history). This process is the file's one writer; a file replaced, deleted or made unreadable by hand has
        another signature or none. A reset asked for by hand (the marker file) is carried out here, first. Each
        caller gets its own top-level dict, and the signature it loaded is kept for _save."""
        if self._marker():
            if self._reset_failed:
                return _fresh(), True           # once a pass (r5: a stuck marker cost up to four saves per pass)
            return self._reset(), True
        sig = self._loaded = signature(self.path)
        if sig is not None or _there(self.path):
            # Present when it is there, readable or not: a session whose first sight of the file was an access
            # error must still see its deletion as a reset (pxx 2, a reviewer 2845ed P2-3).
            self._present = True
        elif self._present and _gone(self.path):
            # The file this run had seen is gone: a reset by hand, by deletion. What was waiting stays due (below).
            # Presence is kept apart from the readable signature, so a pass that could not reach the file (an access
            # error: unknown, not absent) does not erase it, and a later real deletion is still recognised (Codex r8).
            self._present = False
            if self._bad:
                self._recover = self._pass      # deleting an unreadable file is the marker's case (Claude r9 P3)
            old = self._cache[1] if self._cache is not None else self._written
            self._cache = None
            state = self._begin_again(old)
            if state["defer"]:
                try:
                    save_state(self.path, state)
                    self._present, self._bad = True, False   # written: present until a deletion is CONFIRMED
                    self._loaded = signature(self.path)
                except Exception:  # noqa: BLE001 - the marks stay in memory (_ready) and are saved at a later pass
                    self._unsaved = True
                    return _fresh(), True
                return state, True
        if sig is not None and self._cache is not None and self._cache[0] == sig:
            return dict(self._cache[1]), True
        state, ok = load_state(self.path)
        self._bad = not ok
        self._cache = (sig, state) if sig is not None and ok else None
        return dict(state), ok

    def _once(self, kind, text):
        if kind not in self._said:
            self._said.add(kind)
            _say(self.report, "%s: %s" % (self.ident.get("name"), text))

    def _marker(self):
        """Whether a reset by hand is asked for: a REGULAR file at the marker's path. Anything else there (a folder,
        a link) is not a marker: it is ignored and said once (r4: a folder there made every reset's unlink fail,
        which switched every later save off with nothing to say why)."""
        try:
            st = os.lstat(self.reset_path)
        except OSError:
            return False
        if _is_link(st) or not stat.S_ISREG(st.st_mode):
            self._once("marker", "the wake-guard reset marker %s is not a regular file; it is ignored"
                       % os.path.basename(self.reset_path))
            return False
        return True

    def begin_pass(self):
        """Once at the start of every channel pass, idle ones too: carry out a reset by hand. A cooldown-only seat
        with an empty spool loads no state on a pass, so the marker could sit there for as long as no mail came
        (r4), against the README's "on its next pass"."""
        self._reset_failed = False
        self._before = None
        self._pass += 1
        if self._marker() or (self._present and _gone(self.path)):
            # A reset by hand, by the marker or by deleting the state file, is carried out HERE, before anything
            # in the pass can answer without loading the state (a future stamp, exempt mail, a seat with no hop
            # limit): otherwise a deletion went unnoticed and no ready mark was saved (a reviewer 570cb8).
            self._load()

    def _begin_again(self, old):
        """The state a reset by hand starts again with: a new generation, a new anchor, no pushes, no counts. The
        messages that were WAITING for the cap when the reset came (the wait records of the old state, and what the
        last pass of this process counted) keep one thing: a mark that they are due. It is a wait record that says
        "has waited the longest any cap allows", so it is saved with the new history, survives a push that fails
        and a channel restart, and goes when the message is pushed or the spool is quiet, like any wait record.

        Why: a reset throws away the only count of a wait that does not depend on the wall clock. Counted again
        from the arrival stamp, a wait whose wall clock had stepped back grew by the step (pxx: cap 30 s, a
        4 s step, the marker at 20 s, delivered at 34 s). A flag for "this pass" was not enough: when that pass's
        push failed, the retry counted from the stamp again (Codex r7: cap 45 s, steps of 4, 10 and 30 s gave 49,
        55 and 75 s). And a flag delivered mail that had only just arrived past the settle window; the mark is per
        message, so mail that was not waiting waits as usual."""
        # The messages this process saw DEFERRED; only a process that has not counted a wait yet (a new session)
        # takes them from the saved records instead. A message that was being pushed, not deferred, is not one: a
        # failed batch that bypassed both windows is not promoted to "due" by a reset (Codex r8 P3).
        ids = set(self._waiting)
        if old is not None and not self._counted:
            ids |= _deferred(old)
        # What is waiting now comes first; older marks only fill what room is left (a second reset could push a
        # live message out with stale marks sorted ahead of it: a reviewer 570cb8 P3).
        marks = (sorted(ids) + sorted(self._ready - ids))[:MAX_WAITS]
        self._ready = set(marks)
        self._noted = None                      # the next quiet pass looks again and clears what is left
        wall = now()
        state = _fresh()
        state["gen"], state["anchor"] = secrets.token_hex(4), [wall, mono()]
        state["defer"] = ([[wid, _ms(wall), float(DEFER_MAX_S)] for wid in marks]
                          + self._carried(old, wall, MAX_WAITS - len(marks))) or None
        return state

    def _carried(self, old, wall, room):
        """The other waits of the replaced state, each with the time it has waited so far, re-based to the new
        anchor: a reset keeps every count it can, so it never lengthens a wait, also for a message that was in flight
        but never deferred (first seen in a pass that was already due; its push failed). When the old clocks no
        longer agree, a wait cannot be re-based, and it is marked due instead (Claude r10 P2)."""
        if room <= 0 or old is None or not old.get("anchor") or not old.get("defer"):
            return []
        old_at = old["anchor"][0] + (mono() - old["anchor"][1])
        steady = abs(wall - old_at) <= CLOCK_TOLERANCE_S
        out = []
        for rec in old["defer"]:
            if len(out) >= room:
                break
            if rec[0] in self._ready or rec[0] in self._pushed or rec[2] >= DEFER_MAX_S:
                continue
            if steady:
                out.append([rec[0], _ms(wall), _ms(min(float(DEFER_MAX_S), rec[2] + max(0.0, old_at - rec[1])))])
            else:
                self._ready.add(rec[0])
                out.append([rec[0], _ms(wall), float(DEFER_MAX_S)])
        return out

    def _mark_recovered(self, events, received, released, cut=False):
        """A reset replaced or deleted, in THIS pass, a state file nobody could read: what it had counted is
        unknown, so the messages this pass collected (what had arrived by the reset) are marked due as reset marks:
        saved with the history, kept through a failed push and a new session, gone at a push or a quiet pass. Mail
        that comes later is not in this batch and waits as usual. Ids, never a wall-clock time: a stepped clock moved
        mail across a saved reset time in both directions (pxx 1, a reviewer 2845ed P2-2). Marks owed but
        not yet saved are retried like any (Codex r10 :655, pxx 3)."""
        if self._recover is None:
            return
        # Kept until a pass has collected a WHOLE batch: a reset pass whose collection failed (or that returned
        # before it) leaves it to the next pass (pxx), and so does a cut batch, since mail that arrived before
        # the reset is queued behind it (a reviewer ca3e32 P3, Claude r11 P3). A quiet pass clears it (note_held).
        if not cut:
            self._recover = None
        seen = self._pending(events, received, released) if all(isinstance(d, dict) for d in events) else None
        ids = {wid for wid, _t in seen} if seen is not None else self._wids(events)
        if ids:
            self._ready |= ids
            self._unsaved = True

    def _save_marks(self):
        """Save the reset marks that a reset by deletion could not save (a full disk, a busy replace), once a pass
        until it works: in memory they do not outlive the session, and a new session would count the wait again
        from the stamp (pxx: the save failed once, the push failed, a restart delivered at 34 s on a 30 s
        cap). Called after the batch is collected, so only marks of messages still in it are written (Codex r9 P3).
        The file is CREATED only if none is there, in one step (Codex r9 P2: an existence check and then a replace
        could overwrite a valid state restored in between). A file that is there already is not touched: the next
        counting pass that loads it writes the marks into it as marks (wake_now), and only then is the flag cleared."""
        if not self._ready:
            self._unsaved = False
            return
        wall = now()
        state = _fresh()
        state["gen"], state["anchor"] = secrets.token_hex(4), [wall, mono()]
        marks = sorted(self._ready)[:MAX_WAITS]
        state["defer"] = [[wid, _ms(wall), float(DEFER_MAX_S)] for wid in marks]
        try:
            create_state(self.path, state)
        except FileExistsError:
            self._reconcile_marks()             # a file is there: the marks go INTO it, never over it
            return
        except Exception:  # noqa: BLE001 - tried again at the next counting pass
            return
        self._cache = None
        self._present, self._bad = True, False
        self._loaded = signature(self.path)
        self._unsaved = False

    def _reconcile_marks(self):
        """Write the owed marks into the state file that is there (restored by hand, say): its history is kept, and
        each marked message's record becomes a mark. An unreadable file is left alone (it is read as unknown, so
        nothing is held on it), and so is one replaced again meanwhile (_save checks): tried again next pass."""
        state, ok = self._load()
        if not ok:
            return
        wall = now()
        at, steady = guard_time(state, wall, mono())
        t = _ms(at if steady else wall)
        marks = sorted(self._ready)[:MAX_WAITS]
        # A record of a message already pushed is dropped: its mark would describe mail that has gone (Codex r10 P3).
        rest = [rec for rec in (state["defer"] or []) if rec[0] not in self._ready and rec[0] not in self._pushed]
        state["defer"] = ([[wid, t, float(DEFER_MAX_S)] for wid in marks] + rest)[:MAX_WAITS] or None
        if state["anchor"] is None:
            state["gen"], state["anchor"] = state["gen"] or secrets.token_hex(4), [wall, mono()]
        try:
            if self._save(state):
                self._unsaved = False
        except Exception:  # noqa: BLE001 - tried again at the next counting pass
            pass

    def _reset(self):
        """The reset by hand: <log>.channel.guards.reset exists. A new history under a new generation is saved FIRST
        and the marker removed after, so a crash in between only resets once more. When the new state cannot be
        saved, or the marker cannot be removed, the answer is a state with no generation: nothing is held on it,
        and the marker is tried again on the next pass. What was waiting stays due either way (_begin_again)."""
        self._cache = None
        old, ok = load_state(self.path)
        if not ok:
            self._recover = self._pass      # what waits was counted by a file nobody can read: its batch is due
        state = self._begin_again(old if ok else None)
        wrote = False
        try:
            save_state(self.path, state)
            wrote = True
            os.unlink(self.reset_path)
        except Exception as exc:  # noqa: BLE001 - a reset that cannot be completed holds nothing meanwhile
            if wrote:
                self._present = True
            self._reset_failed = True
            self._once("reset", "the wake-guard reset could not be completed (%s); until it is, the hop limit holds "
                                "nothing and the cooldown defers nothing, and it is tried again once a pass"
                       % type(exc).__name__)
            self._loaded = signature(self.path)
            return _fresh()
        self._present, self._bad = True, False  # written (Codex r9 P2: a denied signature read is not an absence)
        self._loaded = signature(self.path)
        return state

    def _save(self, state):
        """True when the state was written. It is NOT written, and the answer is False, when a reset by hand is
        pending (the marker) or the file is no longer the one this pass loaded (deleted or replaced since): what
        this pass worked out belongs to a history that was reset, and writing it would put the old generation back
        (Codex r3: a save in flight undid the reset and the mail stayed held). The marker is the reset that cannot
        be lost: one created in the instant between this check and the replace is still there afterwards, and the
        next load carries it out."""
        self._cache = None
        if self._marker() or signature(self.path) != self._loaded:
            return False
        save_state(self.path, state)
        self._present, self._bad = True, False  # a good file is there now (Codex r10, a reviewer 2845ed P3)
        self._loaded = signature(self.path)
        self._written = {"anchor": state["anchor"], "defer": state["defer"], "held": state["held"]}
        return True

    @staticmethod
    def _waits(state, wall, at, pending):
        """(records, waited): one record per waiting message, [identity, guard time when its wait was first seen,
        its age then], and how long the longest-waiting of them has waited by now. A message already recorded KEEPS
        its record, unless its stamp says it has waited longer still (a deadline only ever moves earlier); a new one
        gets a record now; a message no longer in the batch loses its record and nothing else changes. So a later arrival can only bring the batch's deadline forward, and when it leaves again (fetched
        by a signed read) the others are due exactly when they were (r4: one shared record, taken over by a later
        arrival and written again when that arrival left, moved the first message's deadline by a second; r3: keyed
        by the oldest arrival time, it was restarted outright)."""
        saved = {rec[0]: rec for rec in (state["defer"] or [])}
        best = {}
        for wid, t in pending:
            rec = [wid, _ms(at), max(0.0, _ms(wall - t))]         # by its stamp, as of now
            waited = rec[2]
            old = saved.get(wid)
            if old is not None and old[2] + (at - old[1]) >= waited:
                rec, waited = old, old[2] + (at - old[1])           # its own record wins unless the stamp says longer
            if wid not in best or waited > best[wid][0]:
                best[wid] = (waited, rec)
        longest = sorted(best.values(), key=lambda x: -x[0])[:MAX_WAITS]
        return sorted(list(rec) for _w, rec in longest), longest[0][0]

    def _exempt(self, d, ask):
        """A line no guard may hold or defer: what settle_bypass wakes at once for, and mail addressed to this seat
        that asks for a reply, whose frame carried no requires_ack (ask(d) is None: absent data keeps today's wake
        rule, like held_by_default), or that comes from an operator voice."""
        if self.bypass([d], self.ident):
            return True
        if d.get("role") != "to":
            return False
        if canon_peer(d.get("from_peer_id")) in self.cfg.exempt_peers:
            return True
        flag = ask(d)
        return flag is True or flag is None

    def _pending(self, events, received, released):
        """[(identity, arrival time)] of every event that was not released from a hold, or None when an arrival time
        cannot be read. The identity is the message's key and version (a keyless line: its arrival time)."""
        if not isinstance(received, (list, tuple)) or len(received) != len(events):
            return None
        out = []
        for d, r in zip(events, received):
            if released is not None and released(d):
                continue
            t = self.rx_epoch(r)
            if t is None or not 0 <= t <= EPOCH_MAX:
                return None                 # unreadable, or a time no state file could hold (before 1970)
            key = d.get("key")
            wid = _key_wid(key, d.get("version")) if isinstance(key, str) and key else "@%.3f" % t
            out.append((wid, t))
        return out

    def wake_now(self, events, received, ask, released=None, cut=False):
        """True when NOTHING may defer this batch, neither the channel's settle window nor the cooldown: something in
        it is exempt, or (with a cooldown set) a fresh message has already waited wake_max_defer_s since it arrived.
        Asked before either window, so the exemptions and the earliest deadline come first (Codex r1 P2).

        The wait is counted HERE, in elapsed time, from the first pass that sees the batch: the record of when it
        began (defer) is saved before either window may hold the mail, so a wall clock stepped back during a settle
        wait cannot stretch the cap (Codex r2 P2). When the saved clocks cannot be reconciled and a wait is already
        in progress, or the state is unreadable, or the start cannot be saved, the answer is True: deliver. With
        nothing waiting yet, an unreconciled state is simply started again. cut: the bank cut the batch short, so
        mail is still queued behind it, and nothing is forgotten for being absent from it (Codex r10 :804)."""
        if not events:
            return False
        self._last_cut = bool(cut)
        self._mark_recovered(events, received, released, cut)
        if self._unsaved:
            # Marks a reset could not save are saved again here, after the batch was collected and before anything
            # may answer without loading (exempt mail), and only for messages still in it (Codex r9 P3); also when
            # an arrival time cannot be read (an edit or a problem line: a reviewer ca3e32 P2-2), then pruned by
            # key only if the batch is whole.
            seen = self._pending(events, received, released) if all(isinstance(d, dict) for d in events) else None
            if not cut:
                self._ready &= {wid for wid, _t in seen} if seen is not None else (self._ready & self._wids(events))
            self._save_marks()
        if not all(isinstance(d, dict) for d in events) or any(self._exempt(d, ask) for d in events):
            return True
        if not self.cfg.cooldown_s:
            return False
        pending = self._pending(events, received, released)
        if pending is None:
            return True
        if not pending:
            return False
        wall, m = now(), mono()
        state, ok = self._load()
        self._mark_recovered(events, received, released, cut)   # a reset this load carried out (a marker just made)
        if not ok:
            return True                         # unreadable: nothing to count by
        if not self._counted:
            # A new session: what the saved state says was DEFERRED (held) or marked, so a reset in this session
            # still marks it, even when its first pass here is already due (a reviewer 258cf5 P2-2, Codex r9 P2);
            # not a record written while its batch was being pushed (pxx C3).
            self._waiting = _deferred(state)
        self._counted = True
        ids = {wid for wid, _t in pending}
        if not cut:
            self._ready &= ids                  # a mark goes with its message once it has left (fetched) (Codex r8)
            self._waiting &= ids                # (not on a cut batch: what is missing may be queued behind it)
        self._before = set(self._waiting)       # deferred before this pass (note_attempt goes back to it)
        # Answered only AFTER every waiting message has its record saved below: a batch that is due for one of its
        # messages still records when the others began to wait, so they keep their count if the push fails and
        # the due one leaves (a reviewer 570cb8 P3).
        due = any(t > wall for _wid, t in pending) or bool(self._ready)   # a future stamp; or reset-marked
        at, steady = guard_time(state, wall, m)
        if not steady:
            if any(rec[0] in ids for rec in (state["defer"] or [])):
                return True                     # a wait of THIS batch is in progress (Codex r8 P3: not any wait)
            if cut:
                # The waits behind a cut batch cannot be re-based across the step: they are marked due, not dropped
                # with the history that starts again (antigravity r12 P2-2).
                self._ready |= {rec[0] for rec in (state["defer"] or []) if rec[0] not in ids}
            state, at = _fresh(), wall
        if state["anchor"] is None:
            state["gen"] = state["gen"] or secrets.token_hex(4)
            state["anchor"] = [wall, m]
        defer, waited = self._waits(state, wall, at, pending)
        if cut:
            # A cut batch is not all the mail: what is queued behind it keeps its saved record, and a mark held only
            # in memory is written as a mark, so a failed push and a restart do not lose it (a reviewer ca3e32
            # P2-1, Codex r11 :923, Claude r11 P2; the candidate is Claude's, from the r12 pack).
            have = {rec[0] for rec in defer}
            kept = [list(rec) for rec in (state["defer"] or []) if rec[0] not in have]
            have |= {rec[0] for rec in kept}
            kept += [[wid, _ms(at), float(DEFER_MAX_S)] for wid in sorted(self._ready - have)]
            # When the list is trimmed to MAX_WAITS, the marks go first: the batch's own ordinary records belong to
            # mail being pushed at once, and a full cut (12 messages, the bank's usual cut) dropped every mark of the
            # mail behind it (pxx).
            # The kept records go first, marks and carried ordinary waits alike, then the batch's own (Claude
            # FIX_keptfirst, oxxxxxx: a carried ordinary wait must survive a full cut as well). The batch's own
            # marks and its own records of mail DEFER_MAX_S or more old go AFTER the kept ones too: that mail is being
            # pushed at once, and taking them first let a full cut of such lines drop the mark of the mail behind it
            # (#728, the last review round of #726).
            marked = [rec for rec in kept if rec[0] in self._ready or rec[2] >= DEFER_MAX_S]
            # Among the batch's own records its marks go first too, so a reset-marked message inside the batch is the
            # last thing a trim drops (oxxxxxx P3; its probe held such a message to stamp+45 s).
            own = [rec for rec in defer if rec[0] in self._ready or rec[2] >= DEFER_MAX_S]
            defer = sorted((marked + [rec for rec in kept if rec not in marked] + own
                            + [rec for rec in defer if rec not in own])[:MAX_WAITS])
        if self._ready:
            # A reset mark is saved as a mark, never as an ordinary wait counted from the stamp: a record written
            # here is all a new session will see (pxx).
            defer = [rec if rec[0] not in self._ready or rec[2] >= DEFER_MAX_S
                     else [rec[0], _ms(at), float(DEFER_MAX_S)] for rec in defer]
        answer = due or not 0 <= waited < self.cfg.max_defer_s
        # A message deferred before stays marked while it is in the batch, even when it is now due: its push may
        # fail, and a reset in the retry sleep must still find it (pxx). Never-deferred mail is not added. Not
        # due: the batch is deferred unless the channel pushes it anyway (a cut batch: note_attempt undoes this).
        if not answer:
            self._waiting = {rec[0] for rec in defer}
        held = sorted(self._waiting)[:MAX_WAITS]
        if defer != state["defer"] or held != state["held"]:
            state["defer"], state["held"] = defer, held
            self._noted = None              # what a quiet pass recorded is out of date now
            try:
                saved = self._save(state)
            except Exception:  # noqa: BLE001
                saved = False
            if not saved:
                return True                 # no saved start, no wait
            if self._unsaved and self._ready <= {rec[0] for rec in defer}:
                self._unsaved = False       # the marks are saved now
        return answer

    def hop_hold(self, base_hold=None):
        """The bank's hold predicate with G4 added: base_hold (#199's cc hold) OR this sender is past the limit.
        Read once per collect: the count only moves when a push is recorded. PURE: Bank.collect may call it and then
        release what it held in the same pass, so it writes nothing (a reviewer c869d2 P1-3).

        For a hop hold it returns the REASON, "hop_limit:<state generation>.<rule>", which the bank keeps on the held line,
        and it carries the attribute rules: the reasons that may keep a line held right now (None is the unnamed
        #199 hold). The bank releases a held line whose reason is not among them, so turning the cc hold off,
        deleting the state file, or a state the clocks no longer vouch for lets the mail it held out at once (Codex
        r1 P2). It never raises: whatever goes wrong inside, the line is not held."""
        self.hop_held_keys = []
        if not self.cfg.hop_limit:
            return base_hold
        reason, seen = None, {}
        try:
            state, ok = self._load()
            at, steady = guard_time(state, now(), mono())
            if ok and steady and state["gen"] is not None:
                reason, seen = "%s:%s.%s" % (HOP_REASON, state["gen"], self._rule), counts(state, at)
        except Exception:  # noqa: BLE001 - no usable state is no hop hold
            reason, seen = None, {}
        limit, held_keys = self.cfg.hop_limit, self.hop_held_keys

        def hold(d):
            try:
                if base_hold is not None:
                    based = base_hold(d)
                    if based:
                        return based
                if reason is None or not isinstance(d, dict) or d.get("event") != "message" \
                        or d.get("role") not in ("to", "cc"):
                    return False
                peer = canon_peer(d.get("from_peer_id"))
                flag = d.get("requires_ack")
                if peer is None or peer in self.cfg.exempt_peers or flag is not False:
                    return False                 # only an explicit "asks nothing" is held, to or cc: a line that
                    #                              asks, or has no flag, keeps today's wake rule (r1 P3, r2 P2)
                if self._exempt(d, lambda _d: flag):
                    return False
                if seen.get(peer, 0) >= limit:
                    if isinstance(d.get("key"), str):
                        held_keys.append(d["key"])
                    return reason
                return False
            except Exception:  # noqa: BLE001 - a line the predicate cannot judge is delivered
                return False
        hold.rules = frozenset(([None] if base_hold is not None else []) + ([reason] if reason else []))
        return hold

    def note_held(self, held):
        """G7, on a QUIET pass (the bank collected nothing to push): record the keys the hop limit is holding, read
        from the bank's own committed held lines, not from what the predicate said, so a quiet commit whose later
        bookkeeping failed is still recorded on the next pass (Codex r1 P3). And clear what no longer applies: a
        cooldown reason or wait records left by a batch that has since gone (fetched by a signed read, so no push
        ever cleared them) describe nothing on a quiet pass (r5: the stale cooldown reason stayed). Reads and writes
        only when something changed since it last looked."""
        keys = ()
        if self.cfg.hop_limit:
            keys = tuple(
                h["routing"]["key"] for h in held or []
                if isinstance(h, dict) and isinstance(h.get("routing"), dict) and isinstance(h.get("reason"), str)
                and h["reason"].startswith(HOP_REASON) and isinstance(h["routing"].get("key"), str))[-REASON_KEYS:]
        if keys == self._noted:
            self._waiting, self._ready, self._pushed = set(), set(), set()   # a quiet pass: nothing waits any more
            self._unsaved, self._recover = False, None   # nor is a mark owed (a reviewer 258cf5 P3)
            return
        state, ok = self._load()
        self._waiting, self._ready, self._pushed = set(), set(), set()       # (after the load: it may reset)
        self._unsaved, self._recover = False, None
        if not ok:
            return                              # judged again on the next pass
        if state["gen"] is not None:
            prev, want = state["last_reason"], [k[:KEY_MAX_CHARS] for k in keys]
            same = (prev is None and not want) or bool(
                prev and want and prev["reason"] == HOP_REASON and prev["keys"] == want)
            if not same or state["defer"] or state["held"]:
                if not same:                    # an unchanged hold keeps the time it was first noted (r6)
                    state["last_reason"] = {"reason": HOP_REASON, "keys": want, "at": _ms(now())} if want else None
                state["defer"], state["held"] = None, []
                if not self._save(state):
                    return                      # a reset came in between: judged again on the next pass
        self._noted = keys

    def cooldown_hold(self, events, received, ask, cut=False, released=None):
        """True: keep waiting (push nothing, commit nothing). Same shape as postbox_os.settle_hold, plus the cap.
        ask(d) is the line's requires_ack (True, False, or None when its frame carried none); released(d) is True
        for an event the bank released from a hold. The wait is counted from the moment it began, in elapsed time
        (the state's wait records, one per message: how old it was when its wait was first seen, and the guard
        time then), so a wall clock that steps back cannot lengthen it; a wait whose start cannot be saved is not a
        wait."""
        if not self.cfg.cooldown_s or not events or cut:
            return False
        if not all(isinstance(d, dict) for d in events) or any(self._exempt(d, ask) for d in events):
            return False
        pending = self._pending(events, received, released)
        if not pending:
            return False            # None: an arrival time is missing. []: only lines released from a hold.
        state, ok = self._load()
        wall = now()
        at, steady = guard_time(state, wall, mono())
        last = state["last_push_at"]
        if not ok or not steady or last is None or state["anchor"] is None:
            return False
        if not 0 <= at - last < self.cfg.cooldown_s or any(t > wall for _wid, t in pending):
            return False
        defer, waited = self._waits(state, wall, at, pending)
        if not 0 <= waited < self.cfg.max_defer_s:
            self._waiting &= {rec[0] for rec in defer}     # what was deferred stays marked (pxx)
            return False                                   # the deferral cap: the oldest message has waited enough
        self._waiting = {rec[0] for rec in defer}          # deferred by the cooldown
        keys = [k[:KEY_MAX_CHARS] for k in (d.get("key") for d in events) if isinstance(k, str)][-REASON_KEYS:]
        prev = state["last_reason"]
        held = sorted(self._waiting)[:MAX_WAITS]
        if state["defer"] != defer or state["held"] != held \
                or not (prev and prev["reason"] == "cooldown" and prev["keys"] == keys):
            state["defer"], state["held"] = defer, held
            state["last_reason"] = {"reason": "cooldown", "keys": keys, "at": _ms(wall)}
            self._noted = None              # a quiet pass must look again: this replaced what it recorded (r5)
            try:
                saved = self._save(state)
            except Exception:  # noqa: BLE001
                saved = False
            if not saved:
                return False                # see the docstring: no saved start, no wait
        return True

    def note_attempt(self):
        """The channel is about to push this pass's batch: whatever wake_now counted in this pass was NOT deferred
        after all (a batch the bank cut short goes at once whatever the windows say). Only what was deferred in an
        earlier pass stays marked, so a failed push of a batch that never waited is not promoted to "due" by a
        reset (Codex r9 P3: the 13th of a failed 12-of-13 batch went at 30 s, ahead of a 60 s settle)."""
        if self._before is not None and self._waiting != self._before:
            self._waiting = set(self._before)
            self._save_held()               # and the saved list says so before the push (pxx 4, Codex r10)

    def _save_held(self):
        """Write the deferred list (held) as this process knows it now; a reset or a failure here leaves it to the
        next save, and a list that says less than the truth only lets a reset mark less."""
        try:
            state, ok = self._load()
            held = sorted(self._waiting)[:MAX_WAITS]
            if ok and state["gen"] is not None and state["held"] != held:
                state["held"] = held
                self._save(state)
        except Exception:  # noqa: BLE001 - bookkeeping only
            pass

    def _wids(self, events):
        """The wait identities of the KEYED messages among the events (a keyless line has none without its arrival
        time)."""
        return {_key_wid(d.get("key"), d.get("version")) for d in events or []
                if isinstance(d, dict) and isinstance(d.get("key"), str) and d.get("key")}

    def record_push(self, events, wakes=None):
        """After a push returned (G6: the cursor commits after this, so a failed push records nothing). Only the
        senders of events that WOKE the seat count toward the hop limit: wakes(d) is False for a copy that rode
        along (a released #199 cc copy, a released hop-held line), so piggybacking mail neither charges its sender
        nor extends an earlier hold past the hour (a reviewer c869d2 P1-2). Without wakes every message counts.
        A message from a LISTED operator peer clears every count however it arrived, woke or rode along (Codex r1
        P2). The wake ends whatever was noted or deferred: last_reason and defer are cleared."""
        if not self.active:
            return
        self._noted = None                          # the reason is cleared below: what is still held is noted again
        pushed = self._wids(events)
        self._pushed = pushed if len(self._pushed) > 4 * MAX_PUSHES else self._pushed | pushed
        state, ok = self._load()
        # The push went: what it carried neither waits nor is marked (cleared after the load, which may carry out a
        # reset). A mark of a message the push did NOT carry stays, and is saved with the new history: the ones this
        # process holds AND the ones the file holds, which a new session that answered without loading never read
        # (Codex r10 :804: an exempt push in a new session overwrote a saved mark).
        saved = {rec[0] for rec in (state["defer"] or []) if rec[2] >= DEFER_MAX_S} if ok else set()
        self._waiting = set()
        self._ready = (self._ready | saved) - self._pushed
        # A reset this push's load carried out over an unreadable file owes nothing: the batch it found is the one
        # just pushed, and mail after it waits as usual (a reviewer ca3e32 P2-3, Claude r11 P3). What a reset owed
        # to the mail queued behind a cut batch stays owed until a whole batch is collected.
        if not self._last_cut:
            self._recover = None                # (a cut push's own reset still owes the mail behind: Claude r12 P3)
        # Behind a cut batch the other waits keep their records (re-based below), so a partial push does not cost
        # them the time they have waited (Codex r11 P2 2).
        behind = [list(rec) for rec in (state["defer"] or []) if ok and self._last_cut
                  and rec[0] not in self._pushed and rec[0] not in self._ready and rec[2] < DEFER_MAX_S]
        wall, m = now(), mono()
        at, steady = guard_time(state, wall, m)
        if not ok or not steady or state["gen"] is None:
            state, at = _fresh(), wall              # nothing saved can be trusted: the history starts here
            state["gen"] = secrets.token_hex(4)
        shift = wall - at                           # the saved times move into the new anchor's frame, ages unchanged
        peers = list(state["peers"])
        pushes = [[row[0] if shift == 0 else round(row[0] + shift, 3)] + row[1:]
                  for row in state["pushes"] if _in_window(row[0], at)]
        charged, resets = set(), False
        for d in events:
            if not isinstance(d, dict) or d.get("event") != "message":
                continue
            peer = canon_peer(d.get("from_peer_id"))
            if peer is None:
                continue
            if peer in self.cfg.reset_peers:
                resets = True
            elif peer not in self.cfg.exempt_peers and (wakes is None or wakes(d)):
                charged.add(peer)
        if resets:
            peers, pushes, charged = [], [[row[0]] for row in pushes], set()
        # The names no row inside the hour refers to go BEFORE the limit is checked: the saved table still holds
        # the senders of rows that have since left the window, and counted against MAX_PEERS they kept a new sender
        # from being counted at all after a quiet hour (pxx: 256 senders, 3,601 s of silence, then a new one).
        peers, pushes = _compact(peers, pushes)
        row = [_ms(wall)]
        if self.cfg.hop_limit:
            for peer in sorted(charged)[:MAX_PUSH_PEERS]:
                if peer not in peers:
                    if len(peers) >= MAX_PEERS:
                        continue                    # more senders than the state names: not counted, so never held
                    peers.append(peer)
                row.append(peers.index(peer))
        peers, pushes = _compact(peers, (pushes + [row])[-MAX_PUSHES:])
        if not steady:
            self._ready |= {rec[0] for rec in behind}   # not re-based across a step: marked due (antigravity r12 P2-2)
        marks = sorted(self._ready)[:MAX_WAITS]
        rebased = [[rec[0], _ms(wall), _ms(min(float(DEFER_MAX_S), rec[2] + max(0.0, at - rec[1])))]
                   for rec in behind] if steady else []
        state.update(anchor=[wall, m], last_push_at=_ms(wall), peers=peers, pushes=pushes,
                     defer=([[wid, _ms(wall), float(DEFER_MAX_S)] for wid in marks] + rebased)[:MAX_WAITS] or None,
                     last_reason=None, held=[])
        # The retry flag goes only once the marks are written (Codex r9 P3: a successful push cleared it even when
        # this bookkeeping write failed).
        if self._save(state) and not self._ready - set(marks):
            self._unsaved = False


def reset_pending(ident):
    """Whether a reset by hand is waiting to be carried out: a regular file at the marker's path."""
    try:
        st = os.lstat(ident["log"] + RESET_SUFFIX)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not _is_link(st)


def status_row(ident, at=None):
    """One line for this identity (C6). An unreadable state file, or one the clocks no longer vouch for, is
    "unknown", never a false "listening". It says what the guards would do NOW: a reset by hand that is waiting
    counts as done, and a peer that is exempt today is not shown as held for wakes counted before it was (r5)."""
    cfg = settings(ident)
    state, ok = (_fresh(), True) if reset_pending(ident) else load_state(state_path(ident))
    steady = True
    if ok and at is None:
        at, steady = guard_time(state, now(), mono())
    name = ident.get("name")
    if not ok or not steady:
        return {"identity": name, "state": "unknown", "last_wake_at": None, "wakes_last_hour": None,
                "cooldown_until": None, "hop_held_peers": None, "last_reason": None}
    last = state["last_push_at"]
    cooling = bool(cfg.cooldown_s and last is not None and 0 <= at - last < cfg.cooldown_s)
    held_peers = sorted(p for p, n in counts(state, at).items()
                        if cfg.hop_limit and n >= cfg.hop_limit and p not in cfg.exempt_peers)
    row = {"identity": name,
           "state": "cooldown" if cooling else ("held" if held_peers else "listening"),
           "last_wake_at": last,
           "wakes_last_hour": sum(1 for r in state["pushes"] if _in_window(r[0], at)),
           "cooldown_until": (last + cfg.cooldown_s) if cooling else None,
           "hop_held_peers": held_peers,
           "last_reason": state["last_reason"]}
    return row
