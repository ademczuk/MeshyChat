"""tools/meshy_node/monitor.py: three refused upgrades are named clock_skew when this machine's clock is off the server's.

HQB, Sun 13 Dec 2026: after a reboot its clock was an hour slow, the server refused every upgrade with "DPoP proof
invalid: timestamp skew 3600s exceeds 120s", and every listener ended as credential_refused, which sent everyone
looking for a broken credential. A refused upgrade is a bare 403 and the server sends no Date header, so the monitor
bounds its offset from the server: the sign-in POST's wall-clock bracket against the iat the server wrote into the token
it minted there. Review of #748 round 1: the estimate must not lean one way when sign-in is slow (P1), and only an
upgrade refusal may be blamed on the clock (P2). No network, no database.
"""
import base64
import json

import pytest

from tools.meshy_node import monitor, node

IAT = 1_797_200_000
LIMIT = monitor.DPOP_SKEW_LIMIT_S


def _jwt(claims) -> str:
    def b64(obj):
        raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return f"{b64({'alg': 'EdDSA'})}.{b64(claims)}.c2ln"


def _timing(w0, w1, mono_step=None):
    """A bracket from w0 to w1 on the wall clock; the monotonic clock moves the same unless mono_step is given."""
    return {"wall0": w0, "wall1": w1, "mono0": 100.0, "mono1": 100.0 + (w1 - w0 if mono_step is None else mono_step)}


def test_the_interval_covers_the_bracket_and_the_whole_second_of_iat():
    assert monitor.jwt_clock_skew_interval(_jwt({"iat": IAT}), _timing(IAT - 3600.0, IAT - 3598.0)) == (-3601.0, -3598.0)
    assert monitor.jwt_clock_skew_interval(_jwt({"iat": IAT + 0.5}), _timing(IAT + 0.5, IAT + 0.5)) == (0.0, 0.0)


@pytest.mark.parametrize("jwt, timing", [
    (_jwt({"iat": IAT}), None), (_jwt({"iat": IAT}), {}), (_jwt({"iat": IAT}), {"wall0": IAT, "wall1": IAT}),
    (_jwt({"iat": IAT}), _timing(IAT, IAT - 1.0)), (_jwt({"iat": IAT}), _timing(IAT, float("nan"))),
    (None, _timing(IAT, IAT)), ("not-a-jwt", _timing(IAT, IAT)), ("a.!!!.c", _timing(IAT, IAT)),
    (_jwt(b"[1, 2]"), _timing(IAT, IAT)), (_jwt({"exp": IAT}), _timing(IAT, IAT)),
    (_jwt({"iat": "1797200000"}), _timing(IAT, IAT)), (_jwt({"iat": True}), _timing(IAT, IAT)),
    (_jwt(b'{"iat": 1' + b"0" * 400 + b"}"), _timing(IAT, IAT)),
], ids=["no-timing", "empty", "no-mono", "backwards", "nan", "no-jwt", "one-part", "bad-b64", "not-object", "no-iat",
        "iat-text", "iat-bool", "iat-too-big"])
def test_an_unreadable_token_or_bracket_is_none(jwt, timing):
    assert monitor.jwt_clock_skew_interval(jwt, timing) is None


def test_a_wall_clock_step_inside_the_bracket_makes_the_offset_unknown():
    """The wall clock jumped an hour while the monotonic clock moved 0.2 s: the bracket says nothing."""
    assert monitor.jwt_clock_skew_interval(_jwt({"iat": IAT}), _timing(IAT, IAT + 3600.0, mono_step=0.2)) is None
    assert monitor.jwt_clock_skew_interval(_jwt({"iat": IAT}), _timing(IAT, IAT + 0.9, mono_step=0.0)) is not None


def _mon(refusals, timing, claims=None, upgrades=None, clocks=None):
    """A monitor with `refusals` behind it, all of them upgrade refusals unless `upgrades` says otherwise, and clocks
    that have run on unbroken for 30 s since the sign-in bracket unless `clocks` is given."""
    m = object.__new__(monitor.Monitor)
    m.refusals, m.state, m.signin_timing = refusals, {"jwt": _jwt(claims or {"iat": IAT})}, timing
    m.upgrade_refusals = refusals if upgrades is None else upgrades
    if clocks is None and isinstance(timing, dict) and "wall1" in timing:
        clocks = (timing["wall1"] + 30.0, timing["mono1"] + 30.0)
    m._clocks = lambda: clocks or (0.0, 0.0)
    return m


def _terminal(m, kind="upgrade_http_403"):
    with pytest.raises(monitor._Terminal) as got:
        m._refused(kind)
    assert got.value.code == 1
    return got.value


@pytest.mark.parametrize("w0, w1", [(IAT - 3600.0, IAT - 3599.0), (IAT + 124.0, IAT + 124.0),
                                    (IAT - 122.5, IAT - 122.5)], ids=["hour-slow", "past-plus", "past-minus"])
def test_a_range_wholly_past_the_window_on_an_upgrade_is_clock_skew(w0, w1):
    t = _terminal(_mon(monitor.CREDENTIAL_REFUSALS_TERMINAL - 1, _timing(w0, w1)))
    assert t.type == "clock_skew" and "suggests" in t.detail and "w32tm /resync" in t.detail
    assert "then the listener connects" not in t.detail, "no promise that a resync fixes it (P2)"


def test_a_slow_sign_in_does_not_push_an_offset_inside_the_window_over_it():
    """Codex 08b03a P1: actual +119 s with 2 s between issuing and the end of the exchange read as +121 and said
    clock_skew. The bracket now spans it: (118, 121], across the limit, so indeterminate and not blamed on the clock."""
    t = _terminal(_mon(monitor.CREDENTIAL_REFUSALS_TERMINAL - 1, _timing(IAT + 119.0, IAT + 121.0)))
    assert t.type == "credential_refused" and "indeterminate" in t.detail


def test_a_slow_sign_in_does_not_hide_an_offset_past_the_window_either():
    """Codex 08b03a P1, the other side: actual -121 s read as -119 and said nothing. The range (-122, -119] reaches past
    -120, so the detail says the skew is indeterminate instead of a plain credential refusal."""
    t = _terminal(_mon(monitor.CREDENTIAL_REFUSALS_TERMINAL - 1, _timing(IAT - 121.0, IAT - 119.0)))
    assert t.type == "credential_refused" and "indeterminate" in t.detail and "-124" in t.detail, t.detail


@pytest.mark.parametrize("w0, w1", [(IAT + 121.0, IAT + 121.0), (IAT - 120.0, IAT - 120.0)], ids=["plus-edge", "minus-edge"])
def test_a_range_touching_the_limit_is_not_clock_skew(w0, w1):
    t = _terminal(_mon(monitor.CREDENTIAL_REFUSALS_TERMINAL - 1, _timing(w0, w1)))
    assert t.type == "credential_refused" and "indeterminate" in t.detail


@pytest.mark.parametrize("w0, w1", [(IAT + 3.0, IAT + 3.2), (IAT - 117.0, IAT - 117.0)], ids=["small", "inside"])
def test_a_range_inside_the_window_is_a_plain_credential_refusal(w0, w1):
    t = _terminal(_mon(monitor.CREDENTIAL_REFUSALS_TERMINAL - 1, _timing(w0, w1)))
    assert t.type == "credential_refused" and "indeterminate" not in t.detail and "clock" not in t.detail


def test_only_an_upgrade_refusal_is_blamed_on_the_clock():
    """Codex 08b03a P2: three catch-up 401s with no upgrade at all said clock_skew."""
    t = _terminal(_mon(monitor.CREDENTIAL_REFUSALS_TERMINAL - 1, _timing(IAT - 3600.0, IAT - 3599.0)), kind="http_401")
    assert t.type == "credential_refused" and "clock" not in t.detail


def test_earlier_refusals_stay_transient_even_with_a_skewed_clock():
    with pytest.raises(monitor._Transient):
        _mon(0, _timing(IAT - 3600.0, IAT - 3599.0))._refused("upgrade_http_403")


def test_the_bracket_is_the_sign_in_post_alone(monkeypatch, tmp_path):
    """The challenge is before it and writing the state file after it (Codex 08b03a P1: exclude local persistence)."""
    seen = []
    timing = {"stale": 1}

    def http_json(method, base, path, body=None, **kw):
        seen.append((path, sorted(timing)))
        if path == "/v1/auth/challenge":
            return 200, {"nonce": "n"}
        return 200, {"jwt": _jwt({"iat": IAT}), "jwt_expires_at": None}

    def write_private(path, state):
        seen.append(("write", sorted(timing)))
    monkeypatch.setattr(node, "http_json", http_json)
    monkeypatch.setattr(node, "_write_private", write_private)
    monkeypatch.setattr(node, "require_peer", lambda path, state: None)
    monkeypatch.setattr(node, "_seed", lambda state: bytes(32))
    node.signin(tmp_path / "s.json", {"base_url": "http://x", "peer_id": "00000000-0000-4000-8000-000000000001"}, timing=timing)
    assert seen == [("/v1/auth/challenge", ["stale"]), ("/v1/auth/sign-in", ["mono0", "wall0"]),
                    ("write", ["mono0", "mono1", "wall0", "wall1"])]


def test_a_sign_in_in_the_monitor_keeps_its_bracket(monkeypatch, tmp_path):
    jwt = _jwt({"iat": IAT})

    def signin(path, state, *, timing):
        timing.update(_timing(IAT - 3600.0, IAT - 3599.5))
    monkeypatch.setattr(monitor.node, "load_state", lambda path, base: {"jwt": jwt})
    monkeypatch.setattr(monitor.node, "require_peer", lambda path, state: None)
    monkeypatch.setattr(monitor.node, "signin", signin)
    m = object.__new__(monitor.Monitor)
    m.path, m.base_url, m.force_refresh, m.signin_timing = str(tmp_path / "s.json"), "http://x", None, {}
    m._status = lambda *a, **k: None
    m._refresh("expiring")
    assert monitor.jwt_clock_skew_interval(m.state["jwt"], m.signin_timing) == (-3601.0, -3599.5)


HOUR_SLOW = (IAT - 3600.0, IAT - 3599.0)


def _transient(m, kind):
    with pytest.raises(monitor._Transient):
        m._refused(kind)


def test_two_catch_up_refusals_then_one_upgrade_refusal_is_not_clock_skew():
    """Codex 2e890f on round 2 (the original P2, partly open): the shared counter turned two catch-up 401s plus the
    FIRST upgrade 403 into clock_skew at count three. Upgrade refusals are now counted apart, consecutively."""
    m = _mon(0, _timing(*HOUR_SLOW))
    _transient(m, "http_401")
    _transient(m, "http_401")
    t = _terminal(m, "upgrade_http_403")
    assert t.type == "credential_refused" and "clock" not in t.detail and m.upgrade_refusals == 1


def test_a_catch_up_refusal_between_upgrade_refusals_starts_the_upgrade_count_again():
    m = _mon(0, _timing(*HOUR_SLOW))
    _transient(m, "upgrade_http_403")
    _transient(m, "http_401")
    assert m.upgrade_refusals == 0
    assert _terminal(m, "upgrade_http_403").type == "credential_refused"


def test_three_upgrade_refusals_in_a_row_still_name_the_clock():
    m = _mon(0, _timing(*HOUR_SLOW))
    _transient(m, "upgrade_http_403")
    _transient(m, "upgrade_http_403")
    assert _terminal(m, "upgrade_http_403").type == "clock_skew"


def test_a_clock_corrected_after_sign_in_is_indeterminate():
    """Codex 2e890f, new P1: sign-in at an hour off, the clock then corrected (HQB on 13 Dec: NTP after boot), three
    refusals for some other reason, and the saved bracket still said clock_skew. Wall minus monotonic has moved by an
    hour since sign-in, so the offset measured then says nothing about now."""
    timing = _timing(*HOUR_SLOW)
    corrected = (timing["wall1"] + 3600.0 + 20.0, timing["mono1"] + 20.0)
    t = _terminal(_mon(monitor.CREDENTIAL_REFUSALS_TERMINAL - 1, timing, clocks=corrected))
    assert t.type == "credential_refused" and "corrected after sign-in" in t.detail and "indeterminate" in t.detail


@pytest.mark.parametrize("drift, stepped", [(0.0, False), (1.0, False), (-1.0, False), (1.5, True), (-3600.0, True)])
def test_clock_stepped_since_compares_wall_minus_monotonic(drift, stepped):
    timing = _timing(IAT, IAT + 0.5)
    assert monitor.clock_stepped_since(timing, timing["wall1"] + 40.0 + drift, timing["mono1"] + 40.0) is stepped


@pytest.mark.parametrize("timing", [None, {}, {"wall1": "x", "mono1": 1.0}, {"wall1": float("nan"), "mono1": 1.0}])
def test_an_unreadable_bracket_counts_as_stepped(timing):
    assert monitor.clock_stepped_since(timing, 10.0, 5.0) is True


@pytest.mark.parametrize("w0, w1", [(IAT + 121.5, IAT + 121.5), (IAT - 120.5, IAT - 120.5), (IAT - 119.0, IAT - 119.0)],
                         ids=["plus-within-tolerance", "minus-within-tolerance", "inside-within-tolerance"])
def test_a_range_within_the_step_tolerance_of_the_limit_is_indeterminate(w0, w1):
    """Review of #748: a step inside the sign-in bracket and a drift since sign-in are each let through up to
    CLOCK_STEP_TOLERANCE_S, so the offset may sit that much further either way. (120.5, 121.5) was named clock_skew and
    (-120, -119) a plain refusal; widened by SKEW_WIDEN_S both reach across the window and are indeterminate."""
    assert monitor.SKEW_WIDEN_S == 2 * monitor.CLOCK_STEP_TOLERANCE_S
    t = _terminal(_mon(monitor.CREDENTIAL_REFUSALS_TERMINAL - 1, _timing(w0, w1)))
    assert t.type == "credential_refused" and "indeterminate" in t.detail, t.detail


def test_a_drift_since_sign_in_inside_the_tolerance_widens_the_range_too():
    """The clock moved 0.9 s since sign-in, under the step tolerance, so it is not a correction: the range is used,
    widened. (122.5, 123.5) widened is (120.5, 125.5): still wholly past the window, so the clock is named."""
    timing = _timing(IAT + 123.5, IAT + 123.5)
    drifted = (timing["wall1"] + 30.9, timing["mono1"] + 30.0)
    t = _terminal(_mon(monitor.CREDENTIAL_REFUSALS_TERMINAL - 1, timing, clocks=drifted))
    assert t.type == "clock_skew" and "+120 to +126" in t.detail, t.detail
