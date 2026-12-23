"""hold-omit-v1: the upload policy of a seat whose transcripts are screened before they leave it (Bxxxxx, 18 Dec 2026,
relayed in oxxxxxx; the acceptance list is codex-oxxxxxx-cli c60ae1, forwarded in oxxxxxx).

Every other seat stores its dialogue as written (Bxxxxx, 24 Oct and 18 Dec 2026): with no policy NOTHING here runs.

With the policy, each item's whole text is given to the loader's detectors (transcript_cards.DETECTORS, the one shared
definition the server's screen uses too) before it is cut, shortened or deduplicated:

  HOLD   a near-certain key: the item is written as omitted, and its whole BATCH is held: not frozen, not sent, the
         read position not moved, one alert without content. A held batch goes on only after an operator's "omit"
         for that batch (the item is omitted by then) and a second screen of every record that would be frozen.
         There is no "send as written".
  OMIT   a credential-shaped value of a looser class: the item is written as omitted (reason secret, counted in the
         manifest) and the batch goes on.
  A detector class that is on neither list HOLDS: a class added later is treated as a key until someone sorts it.
  A screen that cannot run (no detectors, ANY class of the expected inventory missing, an error, a result that is not
  a match, over its time) HOLDS, and an "omit" does not lift that hold: the batch goes on only after the screen has
  run on it (9baf0f).
  A batch a key has held STAYS held until its "omit", whatever a later pass finds in it: the turn that held it may
  have aged past the seat's bound by then and be gone from the batch (the Builder's closure read 3bcbd6).
"""
from __future__ import annotations

import re
import time

try:
    import transcript_cards as tc
except ImportError:                                            # imported as a package module
    from . import transcript_cards as tc

POLICY = "hold-omit-v1"
#: A private key is the loader's pem_block (which also takes a certificate or a key block: held too).
HOLD_CLASSES = frozenset({"pem_block", "vendor_key", "jwt", "bearer_header", "aws_secret_label"})
#: mac_address and hardware_hash: added by the seat's own ruling (codex-oxxxxxx-cli 9baf0f, 18 Dec 2026). Every other
#: class of the loader (opaque_token, quoted_code, otp_or_pin, pairing_code, auth_scheme_value, ...) HOLDS.
OMIT_CLASSES = frozenset({"url_credentials", "named_secret", "password_assignment", "pass_assignment",
                          "password_phrase_wide", "password_block_value", "password_next_line",
                          "mac_address", "hardware_hash"})
#: Every other class of the loader as it stood when this policy was written. They HOLD, as a class added later does;
#: they are NAMED here so that a screen from which one of them is missing is no screen at all (closure read 3bcbd6:
#: with only the two lists above required, a loader without opaque_token passed a clean batch).
DEFAULT_HOLD_CLASSES = frozenset({"pat_assignment", "opaque_token", "pairing_code", "cli_secret_flag", "auth_scheme_value",
                                  "secret_word_hex", "hook_url", "slash_prefixed_token", "service_variable", "otp_or_pin",
                                  "auth_assignment", "lan_capability_url", "quoted_code"})
#: The inventory a screen must have, whole, before it may answer.
EXPECTED_CLASSES = HOLD_CLASSES | OMIT_CLASSES | DEFAULT_HOLD_CLASSES
#: Seats that must not upload anything without their policy: a missing or other --secret-policy holds the whole pass.
REQUIRED = {"codex-oxxxxxx-cli": POLICY}
#: One item's screen, all detectors: past this the screen "could not run" (checked between detectors).
SCREEN_BUDGET_S = 20.0

SECRET = "E_CONTEXT_SECRET"
UNAVAILABLE = "E_CONTEXT_SCREEN_UNAVAILABLE"
LOCAL_POLICY = "E_CONTEXT_LOCAL_POLICY"
#: A frozen item whose turn has aged past the seat's bound before it could be sent: held, never sent.
AGED = "E_CONTEXT_TURN_AGED"
#: A record that was frozen under no policy (or another) and that this policy's screen refuses: frozen bytes cannot be
#: turned into an omission, so no omit releases it. Its own code, so that its alert does not ask for one.
FROZEN = "E_CONTEXT_SECRET_FROZEN"
#: A source of a policy seat that runs with tool output on (--f3) but was enrolled without it: it would resume
#: text-only, and a key in its tool output would then hold nothing and alert nobody. It is not read (issue #768 (c)).
TEXT_ONLY = "E_CONTEXT_TEXT_ONLY_SOURCE"
_CLASS = re.compile(r"[a-z][a-z0-9_]{0,39}")


class ScreenUnavailable(Exception):
    """The screen could not give an answer. `reason` is a fixed word, never text from the item."""

    def __init__(self, reason):
        self.reason = reason
        self.code = UNAVAILABLE
        super().__init__(UNAVAILABLE + ": " + reason)


def valid(name) -> bool:
    return name == POLICY


def required_for(seat):
    """The policy `seat` must run with, or None."""
    return REQUIRED.get(seat)


def _detectors(detectors):
    found = tc.DETECTORS if detectors is None else detectors
    try:
        pairs = [(name, rx) for name, rx in found]
    except (TypeError, ValueError):
        raise ScreenUnavailable("detectors_missing") from None
    names = {name for name, _rx in pairs if isinstance(name, str)}
    if not pairs or not EXPECTED_CLASSES <= names:
        raise ScreenUnavailable("detectors_missing")
    if any(not isinstance(name, str) or not _CLASS.fullmatch(name) or not callable(getattr(rx, "search", None))
           for name, rx in pairs):
        raise ScreenUnavailable("detectors_missing")
    return pairs


_ESCAPE = re.compile(r'\\(["\\/nrtbf]|u[0-9a-fA-F]{4})')
_ESCAPED = {'"': '"', "\\": "\\", "/": "/", "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
#: JSON inside a JSON string inside a tool result: each layer escapes the quotes of the one below.
UNESCAPE_LAYERS = 3


def _unescaped(text):
    """The text, then the text with one more layer of JSON string escapes undone, while that changes it, up to
    UNESCAPE_LAYERS layers. A tool result that prints JSON inside a JSON string (a secrets-manager read) has its quotes
    as backslash-quote, and the classes that need a quote or a separator beside the name then miss the raw text (the
    independent read of 91fdfa8b, P1-1: a password and an AWS secret value were written into an item)."""
    out = [text]
    for _ in range(UNESCAPE_LAYERS):
        nxt = _ESCAPE.sub(lambda m: _ESCAPED.get(m.group(1)) or chr(int(m.group(1)[1:], 16)), out[-1])
        if nxt == out[-1]:
            break
        out.append(nxt)
    return out


def classify(texts, *, detectors=None, clock=time.monotonic, budget_s=None):
    """(hold, omit): the detector classes that fire on any of `texts`, as two sorted tuples. Raises ScreenUnavailable
    when the screen cannot answer; it never returns a partial answer."""
    pairs = _detectors(detectors)
    budget = SCREEN_BUDGET_S if budget_s is None else budget_s
    texts = [t for t in texts if t]
    if any(not isinstance(t, str) for t in texts):
        raise ScreenUnavailable("invalid_input")
    texts = [u for t in texts for u in _unescaped(t)]         # both screens call this, so they read the same forms
    start, hold, omit = clock(), set(), set()
    for name, rx in pairs:
        for text in texts:
            try:
                got = rx.search(text)
            except Exception:                                  # noqa: BLE001 - any detector failure is "cannot screen"
                raise ScreenUnavailable("detector_error") from None
            if got is None:
                continue
            if isinstance(got, bool) or not callable(getattr(got, "span", None)):
                raise ScreenUnavailable("invalid_result")      # a match object or None: anything else is no answer
            (omit if name in OMIT_CLASSES else hold).add(name)
            break
        if clock() - start > budget:
            raise ScreenUnavailable("timeout")
    return tuple(sorted(hold)), tuple(sorted(omit))


__all__ = ["AGED", "DEFAULT_HOLD_CLASSES", "EXPECTED_CLASSES", "FROZEN", "HOLD_CLASSES", "LOCAL_POLICY", "OMIT_CLASSES", "POLICY",
           "REQUIRED", "SCREEN_BUDGET_S", "SECRET", "ScreenUnavailable", "TEXT_ONLY", "UNAVAILABLE", "classify", "required_for", "valid"]
