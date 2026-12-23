"""MESHY_LISTENER_BINDINGS: a bound peer is served on its own listener only, and only with a
server nonce in every request's DPoP proof (apps/core/listener_binding.py,
apps/peers/dpop_nonce.py). No database: the HTTP seam runs the real `authenticate_peer` over a
fake connection that records every statement, so each refusal can also prove that nothing was
spent or written. Every negative stands beside a control that reaches the same seam.

Map to the binding review's acceptance table:
  T1  the policy over bound/unbound peers and admitted/other/missing/malformed listener tuples
  T3  forged Host and X-Forwarded-* change nothing; only the accepting socket counts
  T4  the WebSocket upgrade of a bound peer is refused before DPoP, accept, registration and
      presence; an unbound control is welcomed
  T5  challenge, sign-in, owner sign-in and refresh off the bound listener issue nothing;
      the bound listener and unbound peers keep today's path
  T6  a malformed setting refuses to load settings; blank and unset load as OFF
  T7  a refused request spends no DPoP jti; wrong audience keeps its old outcome
  nonce  fresh, this listener, this peer, once, and dead after a restart

Run:  .venv/Scripts/python.exe -m pytest tests/test_listener_binding.py -q  (no database)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "meshychat.settings")
import django  # noqa: E402

django.setup()

from channels.testing import WebsocketCommunicator  # noqa: E402
from django.test import RequestFactory, override_settings  # noqa: E402

from apps.authapi import tokens  # noqa: E402
from apps.authapi import views as auth_views  # noqa: E402
from apps.authapi.didkey import to_did_key  # noqa: E402
from apps.core import listener_binding as LB  # noqa: E402
from apps.crypto import primitives as P  # noqa: E402
from apps.peers import auth as peer_auth  # noqa: E402
from apps.peers import dpop_nonce  # noqa: E402
from apps.peers import errors as peer_errors  # noqa: E402
from apps.wsgw.connection_manager import ConnectionManager  # noqa: E402
from apps.wsgw.constants import CLOSE_FORBIDDEN, NEGOTIATED_PROTOCOL, WS_PATH  # noqa: E402
from apps.wsgw.consumer import HubConfig, MeshyWebSocketConsumer  # noqa: E402
from apps.wsgw.presence import RecordingPresenceBackend  # noqa: E402

ISSUER = "listener-binding-test"
BOUND = uuid.UUID("00000000-0000-4000-8000-0000000000b1")
UNBOUND = uuid.UUID("00000000-0000-4000-8000-0000000000c2")
OWNER = uuid.UUID("00000000-0000-4000-8000-0000000000a0")
BOUND_LISTENER = ("127.0.0.1", 3443)
OTHER_LISTENER = ("192.0.2.10", 6310)           # a documentation address, never a real one
BINDINGS = {BOUND: BOUND_LISTENER}

_SK = Ed25519PrivateKey.generate()
SK_PEM = _SK.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                           serialization.NoEncryption())
PK_PEM = _SK.public_key().public_bytes(serialization.Encoding.PEM,
                                       serialization.PublicFormat.SubjectPublicKeyInfo)
_PROOF_SEED = b"\x07" * 32
_PROOF_PUB = Ed25519PrivateKey.from_private_bytes(_PROOF_SEED).public_key().public_bytes(
    serialization.Encoding.Raw, serialization.PublicFormat.Raw)
TARGET = "/v1/peers/me"


def _token(peer: uuid.UUID, *, aud: str = "peer") -> str:
    now = int(time.time())
    return tokens.sign({"sub": str(OWNER), "act": {"sub": str(peer)}, "iss": ISSUER,
                        "iat": now - 5, "exp": now + 600, "aud": aud, "scopes": [],
                        "cnf": to_did_key(_PROOF_PUB)}, SK_PEM)


def _settings(bindings=BINDINGS, dpop=True):
    return override_settings(MESHY_JWT_PUBLIC_KEY_PEM=PK_PEM.decode("ascii"),
                             MESHY_JWT_ISSUER=ISSUER, MESHY_LISTENER_BINDINGS=bindings,
                             MESHY_DPOP_ENFORCE=dpop)


class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.conn.statements.append(sql)
        if "FROM peers" in sql:
            self._row = (True,)
        elif "dpop_jti_seen" in sql:
            jti = params[0]
            self._row = None if jti in self.conn.spent else (jti,)
            self.conn.spent.add(jti)
        else:
            self._row = None

    def fetchone(self):
        return self._row


class FakeConn:
    """Records every statement; the jti ledger is a set, as the real one is a unique key."""

    def __init__(self):
        self.statements: list[str] = []
        self.spent: set = set()

    def cursor(self):
        return _Cursor(self)

    def spends(self) -> int:
        return sum("dpop_jti_seen" in s for s in self.statements)


def _request(server, *, method="GET", token=None, proof=None, extra_headers=None):
    meta = {}
    if token is not None:
        meta["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    if proof is not None:
        meta["HTTP_DPOP"] = proof
    meta.update(extra_headers or {})
    req = RequestFactory().generic(method, TARGET, **meta)
    req.scope = {"type": "http", "raw_path": TARGET.encode("ascii")}
    if server is not None:
        req.scope["server"] = server
    return req


def _proof(token, jti, method="GET"):
    return P.dpop_wire(_PROOF_SEED, method, TARGET, token, jti=jti)


def _refusal(conn, req) -> peer_errors.ApiError:
    with pytest.raises(peer_errors.ApiError) as exc:
        peer_auth.authenticate_peer(conn, req)
    return exc.value


# ----------------------------------------------------------------------- T1, the policy

def test_parse_off_when_unset_or_blank_and_exact_when_set():
    assert LB.parse(None) == {} and LB.parse("") == {} and LB.parse("  ") == {}
    assert LB.parse(f"{BOUND}@127.0.0.1:3443") == {BOUND: ("127.0.0.1", 3443)}
    assert LB.parse(f" {BOUND}@[0:0::1]:8443 , {UNBOUND}@192.0.2.10:6310 ") == {
        BOUND: ("::1", 8443), UNBOUND: ("192.0.2.10", 6310)}


@pytest.mark.parametrize("raw", [
    "x",                                          # no @
    f"{BOUND}@localhost:3443",                    # a hostname, not an IP literal
    f"{BOUND}@127.0.0.1",                         # no port
    f"{BOUND}@127.0.0.1:0", f"{BOUND}@127.0.0.1:65536", f"{BOUND}@127.0.0.1:x",
    f"{BOUND}@::1:3443",                          # unbracketed IPv6
    f"{BOUND}@[::1]3443",
    "not-a-uuid@127.0.0.1:3443",
    f"{BOUND}@127.0.0.1:3443,,",                  # an empty entry
    f"{BOUND}@127.0.0.1:3443,{BOUND}@127.0.0.1:3444",   # the same peer twice
])
def test_parse_refuses_every_malformed_value(raw):
    with pytest.raises(LB.ListenerBindingConfigError):
        LB.parse(raw)


@pytest.mark.parametrize("server, expected", [
    (BOUND_LISTENER, True),                       # the admitted tuple
    (["127.0.0.1", 3443], True),                  # daphne hands a list
    (("127.0.0.1", 6310), False),                 # loopback on another port
    (("192.0.2.10", 3443), False),                # the right port on another address
    (OTHER_LISTENER, False),
    (("::1", 3443), False),                       # IPv6 loopback is not the admitted address
    (("127.0.0.1", "3443"), False),               # a string port is malformed
    (("127.0.0.1", True), False),                 # a bool is not a port
    (("testserver", "80"), False),                # the Django test client's placeholder
    (("127.0.0.1",), False), ([], False), ("127.0.0.1:3443", False), (None, False),
])
def test_only_the_exact_tuple_admits_a_bound_peer_and_unbound_peers_are_untouched(server, expected):
    assert LB.allowed(BINDINGS, BOUND, server) is expected
    assert LB.allowed(BINDINGS, UNBOUND, server) is True
    assert LB.allowed({}, BOUND, server) is True              # OFF: everyone, any listener


def test_ipv6_is_compared_canonically():
    bindings = LB.parse(f"{BOUND}@[::1]:8443")
    assert LB.allowed(bindings, BOUND, ("0:0:0:0:0:0:0:1", 8443)) is True
    assert LB.allowed(bindings, BOUND, ("::2", 8443)) is False


# ----------------------------------------------------------------------- T6, startup

def _load_settings(value, required=None):
    env = dict(os.environ)
    for name, val in ((LB.ENV, value), (LB.REQUIRED_ENV, required)):
        if val is None:
            env.pop(name, None)
        else:
            env[name] = val
    code = ("import os; os.environ['DJANGO_SETTINGS_MODULE']='meshychat.settings'; import django; "
            "django.setup(); from django.conf import settings; "
            "print(repr(settings.MESHY_LISTENER_BINDINGS))")
    return subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, timeout=120)


def test_a_malformed_setting_refuses_to_load_and_blank_or_unset_is_off():
    bad = _load_settings(f"{BOUND}@localhost:3443")
    assert bad.returncode != 0 and "ListenerBindingConfigError" in bad.stderr, bad.stderr[-400:]
    for value in (None, ""):
        ok = _load_settings(value)
        assert ok.returncode == 0 and ok.stdout.strip().endswith("{}"), ok.stderr[-400:]
    good = _load_settings(f"{BOUND}@127.0.0.1:3443")
    assert good.returncode == 0 and "3443" in good.stdout, good.stderr[-400:]


REQUIRED = f"{BOUND}@127.0.0.1:3443"


@pytest.mark.parametrize("value, required, loads", [
    (None, REQUIRED, False),                                   # the binding is absent
    ("", REQUIRED, False),                                     # blank
    ("   ", REQUIRED, False),
    (f"{BOUND}@127.0.0.1:6310", REQUIRED, False),              # the wrong port
    (f"{BOUND}@192.0.2.10:3443", REQUIRED, False),             # the wrong address
    (f"{UNBOUND}@127.0.0.1:3443", REQUIRED, False),            # the required peer left out
    (REQUIRED, f"{BOUND}@localhost:3443", False),              # a malformed requirement
    (REQUIRED, REQUIRED, True),                                # exactly as required
    (f"{UNBOUND}@192.0.2.10:6310,{REQUIRED}", REQUIRED, True), # plus another binding
    (REQUIRED, None, True),                                    # no requirement: as before
    (None, "", True),                                          # a blank requirement: none
])
def test_the_required_entries_refuse_a_lost_or_wrong_binding(value, required, loads):
    """codex-kxxx-cli's second P1: a deployment that needs the binding sets the requirement too,
    so the binding cannot drop out of the main setting and leave the server quietly OFF."""
    run = _load_settings(value, required)
    if loads:
        assert run.returncode == 0, run.stderr[-400:]
    else:
        assert run.returncode != 0 and "ListenerBindingConfigError" in run.stderr, run.stderr[-400:]
        if required == REQUIRED:
            assert LB.REQUIRED_ENV in run.stderr and str(BOUND) in run.stderr


def test_require_names_every_missing_entry():
    with pytest.raises(LB.ListenerBindingConfigError) as exc:
        LB.require({}, f"{BOUND}@127.0.0.1:3443,{UNBOUND}@[::1]:8443")
    assert f"{BOUND}@127.0.0.1:3443" in str(exc.value) and f"{UNBOUND}@[::1]:8443" in str(exc.value)
    LB.require({BOUND: ("127.0.0.1", 3443)}, f"{BOUND}@127.0.0.1:3443")   # control: met


# --------------------------------------------------------- T2/T3/T7 and the nonce, HTTP

def test_off_changes_nothing_for_a_read():
    conn = FakeConn()
    with _settings(bindings={}):
        auth = peer_auth.authenticate_peer(conn, _request(OTHER_LISTENER, token=_token(BOUND)))
    assert auth.peer_id == BOUND and conn.spends() == 0
    assert len(conn.statements) == 1, conn.statements      # only the active-peer lookup


def test_a_bound_peer_off_its_listener_is_refused_before_any_jti_is_spent():
    with _settings():
        token = _token(BOUND)
        nonce = dpop_nonce.issue(OTHER_LISTENER, BOUND)
        conn = FakeConn()
        exc = _refusal(conn, _request(OTHER_LISTENER, method="POST", token=token,
                                      proof=_proof(token, nonce, "POST")))
        assert (exc.status, exc.code) == (403, LB.ERROR_CODE)
        assert conn.spends() == 0
        # control: the same peer with a live nonce on its own listener is served, one spend
        ok_conn = FakeConn()
        good = dpop_nonce.issue(BOUND_LISTENER, BOUND)
        auth = peer_auth.authenticate_peer(ok_conn, _request(
            BOUND_LISTENER, method="POST", token=token, proof=_proof(token, good, "POST")))
        assert auth.peer_id == BOUND and ok_conn.spends() == 1


def test_a_bound_peer_needs_a_proof_even_on_a_read_and_with_enforcement_off():
    for dpop in (True, False):
        with _settings(dpop=dpop):
            conn = FakeConn()
            exc = _refusal(conn, _request(BOUND_LISTENER, token=_token(BOUND)))
            assert (exc.status, exc.code) == (403, "E_FORBIDDEN") and conn.spends() == 0
            # control: an unbound peer's read still needs no proof
            assert peer_auth.authenticate_peer(
                FakeConn(), _request(BOUND_LISTENER, token=_token(UNBOUND))).peer_id == UNBOUND


@pytest.mark.parametrize("case", ["random", "other_listener", "other_peer", "stale", "restart"])
def test_only_a_live_nonce_for_this_listener_and_peer_is_accepted(case, monkeypatch):
    with _settings():
        token = _token(BOUND)
        now = int(time.time())
        jti = {
            "random": uuid.uuid4().bytes,
            "other_listener": dpop_nonce.issue(OTHER_LISTENER, BOUND),
            "other_peer": dpop_nonce.issue(BOUND_LISTENER, UNBOUND),
            "stale": dpop_nonce.issue(BOUND_LISTENER, BOUND, now=now - 121),
            "restart": dpop_nonce.issue(BOUND_LISTENER, BOUND),
        }[case]
        if case == "restart":
            monkeypatch.setattr(dpop_nonce, "_KEY", os.urandom(32))   # a new process
        conn = FakeConn()
        exc = _refusal(conn, _request(BOUND_LISTENER, token=token, proof=_proof(token, jti)))
        assert (exc.status, exc.code) == (403, "E_FORBIDDEN") and conn.spends() == 0


def test_a_nonce_is_spent_once():
    with _settings():
        token = _token(BOUND)
        conn = FakeConn()
        proof = _proof(token, dpop_nonce.issue(BOUND_LISTENER, BOUND))
        assert peer_auth.authenticate_peer(conn, _request(BOUND_LISTENER, token=token,
                                                          proof=proof)).peer_id == BOUND
        exc = _refusal(conn, _request(BOUND_LISTENER, token=token, proof=proof))
        assert exc.status == 403 and conn.spends() == 2      # the second insert found it spent


def test_two_nonces_issued_in_the_same_second_are_independent_and_each_spends_once():
    """codex-kxxx-cli's P1: an invoke followed at once by its first poll fetches two nonces in
    one second. They must differ, each must be accepted once, and each replay must be refused.
    The clock is fixed, so the two issuances share the second by construction."""
    with _settings():
        token = _token(BOUND)
        now = int(time.time())
        first = dpop_nonce.issue(BOUND_LISTENER, BOUND, now=now)
        second = dpop_nonce.issue(BOUND_LISTENER, BOUND, now=now)
        assert first != second
        conn = FakeConn()
        for jti in (first, second):
            assert peer_auth.authenticate_peer(conn, _request(
                BOUND_LISTENER, token=token, proof=_proof(token, jti))).peer_id == BOUND
        for jti in (first, second):
            exc = _refusal(conn, _request(BOUND_LISTENER, token=token, proof=_proof(token, jti)))
            assert exc.status == 403
        assert conn.spends() == 4


def test_forged_host_and_forwarding_headers_change_nothing():
    forged = {"HTTP_HOST": "127.0.0.1:3443", "HTTP_X_FORWARDED_FOR": "127.0.0.1",
              "HTTP_X_FORWARDED_HOST": "127.0.0.1:3443", "HTTP_X_FORWARDED_PORT": "3443",
              "HTTP_X_FORWARDED_PROTO": "https", "HTTP_FORWARDED": "for=127.0.0.1;host=127.0.0.1"}
    with _settings():
        token = _token(BOUND)
        nonce = dpop_nonce.issue(OTHER_LISTENER, BOUND)
        exc = _refusal(FakeConn(), _request(OTHER_LISTENER, token=token, proof=_proof(token, nonce),
                                            extra_headers=forged))
        assert exc.code == LB.ERROR_CODE
        # the other way round: the socket is the bound one and every header points elsewhere
        away = {"HTTP_HOST": "192.0.2.10:6310", "HTTP_X_FORWARDED_FOR": "192.0.2.99"}
        good = dpop_nonce.issue(BOUND_LISTENER, BOUND)
        assert peer_auth.authenticate_peer(FakeConn(), _request(
            BOUND_LISTENER, token=token, proof=_proof(token, good), extra_headers=away)).peer_id == BOUND


def test_a_request_with_no_scope_server_is_refused_for_a_bound_peer_only():
    with _settings():
        exc = _refusal(FakeConn(), _request(None, token=_token(BOUND)))
        assert exc.code == LB.ERROR_CODE
        assert peer_auth.authenticate_peer(FakeConn(), _request(None, token=_token(UNBOUND)))


def test_a_nonce_jwt_is_never_a_peer_credential():
    with _settings():
        nonce_jwt = tokens.sign({"iss": ISSUER, "aud": dpop_nonce.AUDIENCE,
                                 "iat": int(time.time()), "exp": int(time.time()) + 120,
                                 "sub": str(BOUND), "nonce": "x"}, SK_PEM)
        exc = _refusal(FakeConn(), _request(BOUND_LISTENER, token=nonce_jwt))
        assert (exc.status, exc.code) == (403, "E_FORBIDDEN")


# ------------------------------------------------------------------ the nonce endpoint

def _cfg(monkeypatch):
    monkeypatch.setattr(auth_views, "get_config",
                        lambda: SimpleNamespace(jwt_signing_key_pem=SK_PEM, jwt_issuer=ISSUER))


def _nonce_request(server, peer_id, method="GET"):
    req = RequestFactory().generic(method, "/v1/auth/dpop-nonce", QUERY_STRING=f"peer_id={peer_id}")
    req.scope = {"type": "http"}
    if server is not None:
        req.scope["server"] = server
    return req


def _nonce_response(server, peer_id, monkeypatch, method="GET"):
    _cfg(monkeypatch)
    return auth_views.dpop_nonce_view(_nonce_request(server, peer_id, method))


@pytest.fixture(autouse=True)
def _fresh_nonce_bucket():
    from apps.authapi import ratelimit
    ratelimit.dpop_nonce_limiter.reset()
    yield
    ratelimit.dpop_nonce_limiter.reset()


def test_the_endpoint_issues_a_signed_nonce_that_the_seam_accepts(monkeypatch):
    with _settings():
        resp = _nonce_response(BOUND_LISTENER, BOUND, monkeypatch)
    assert resp.status_code == 200
    assert resp["Cache-Control"] == "no-store"
    body = json.loads(resp.content)
    claims = tokens.verify_token(body["nonce_jwt"], PK_PEM, ISSUER)
    assert claims["aud"] == dpop_nonce.AUDIENCE and claims["nonce"] == body["nonce"]
    assert claims["peer_id"] == str(BOUND) and claims["exp"] - claims["iat"] == 120
    raw = _SK.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    assert body["signing_kid"] == P.server_kid(raw)            # the JWKS kid of the signer
    assert body["signing_kid"] == tokens.jwks_document([PK_PEM])["keys"][0]["kid"]
    jti = P.b64u_decode(body["nonce"])
    with _settings():
        token = _token(BOUND)
        assert peer_auth.authenticate_peer(FakeConn(), _request(
            BOUND_LISTENER, token=token, proof=_proof(token, jti))).peer_id == BOUND


@pytest.mark.parametrize("bindings, server, peer, method", [
    ({}, BOUND_LISTENER, BOUND, "GET"),                 # OFF: the route does not exist
    (BINDINGS, OTHER_LISTENER, BOUND, "GET"),           # the LAN listener issues nothing
    (BINDINGS, None, BOUND, "GET"),                     # no nameable listener
    (BINDINGS, ("testserver", "80"), BOUND, "GET"),
    (BINDINGS, BOUND_LISTENER, UNBOUND, "GET"),         # an unbound peer gets nothing
    (BINDINGS, BOUND_LISTENER, "nope", "GET"),          # a malformed id
    (BINDINGS, BOUND_LISTENER, "", "GET"),
    (BINDINGS, BOUND_LISTENER, BOUND, "POST"),          # another method
    (BINDINGS, BOUND_LISTENER, BOUND, "HEAD"),
])
def test_anything_but_a_bound_peer_on_its_listener_is_an_unknown_route(
        bindings, server, peer, method, monkeypatch):
    """kxxx's P1: it answers as an unmounted path does, and before any key is loaded."""
    from django.http import Http404

    def _no_key():
        raise AssertionError("the signing key was loaded for a request that must be a 404")

    monkeypatch.setattr(auth_views, "get_config", _no_key)
    with _settings(bindings=bindings):
        with pytest.raises(Http404):
            auth_views.dpop_nonce_view(_nonce_request(server, peer, method))


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("bindings, peer", [({}, BOUND), (BINDINGS, UNBOUND)])
def test_through_the_url_stack_the_route_reads_exactly_as_an_unknown_path(method, bindings, peer):
    """Through every middleware and the 404 handler: the nonce path and a path that is not
    mounted give the same status, body and headers, so a probe cannot tell the route exists."""
    from django.test import Client

    def _answer(path):
        resp = getattr(Client(), method.lower())(f"{path}?peer_id={peer}")
        return resp.status_code, resp.content, sorted(resp.items())

    with _settings(bindings=bindings):
        mounted = _answer("/v1/auth/dpop-nonce")
        unknown = _answer("/v1/auth/dpop-nonce-not-a-route")
    assert mounted[0] == 404 and mounted == unknown, (mounted, unknown)


def test_the_bucket_holds_the_readers_worst_case_and_still_refuses_a_flood():
    """oxxxxxx 18 Nov: r4 reads serially, 3 requests at the start of a read and then one poll
    every 0.5 s for up to 241 polls (about 120 s), six reads per run. The clock is passed in,
    so the result does not depend on how fast this machine runs the loop."""
    from apps.authapi import ratelimit
    peer, t = str(BOUND), 1000.0
    refused = 0
    for _read in range(6):
        for _ in range(3):
            refused += not ratelimit.dpop_nonce_rate_check(peer, now=t)
        for _ in range(241):
            t += 0.5
            refused += not ratelimit.dpop_nonce_rate_check(peer, now=t)
    assert refused == 0
    # control: 6 a second for two minutes outruns 120 plus 4 a second, so the bucket can refuse
    ratelimit.dpop_nonce_limiter.reset()
    flood = [ratelimit.dpop_nonce_rate_check(peer, now=2000.0 + i / 6) for i in range(720)]
    assert flood[:120] == [True] * 120 and not all(flood)


def test_the_signing_kid_is_derived_once_per_key_not_per_request(monkeypatch):
    auth_views._signing_kid.cache_clear()
    with _settings():
        for _ in range(3):
            assert _nonce_response(BOUND_LISTENER, BOUND, monkeypatch).status_code == 200
    info = auth_views._signing_kid.cache_info()
    assert (info.misses, info.hits) == (1, 2), info


def test_a_refused_nonce_request_is_429_and_not_cached(monkeypatch):
    monkeypatch.setattr(auth_views, "dpop_nonce_rate_check", lambda *a, **k: False)
    with _settings():
        resp = _nonce_response(BOUND_LISTENER, BOUND, monkeypatch)
    assert resp.status_code == 429 and resp["Cache-Control"] == "no-store"


# ------------------------------------------------------------------------- T4, WebSocket

def _hub(manager, presence):
    config = HubConfig(jwt_public_key_pem=PK_PEM, jwt_issuer=ISSUER, dpop_enforce=False,
                       check_peer_active=False, zero_rtt=False)
    return MeshyWebSocketConsumer.as_asgi(config=config, manager=manager, presence=presence)


@pytest.mark.asyncio
async def test_a_bound_peer_gets_no_websocket_and_an_unbound_peer_does():
    manager, presence = ConnectionManager(), RecordingPresenceBackend()
    app = _hub(manager, presence)
    with _settings():
        comm = WebsocketCommunicator(app, WS_PATH,
                                     subprotocols=[NEGOTIATED_PROTOCOL, f"jwt.{_token(BOUND)}"])
        accepted, code = await comm.connect(timeout=5)
        await comm.disconnect()
        assert (accepted, code) == (False, CLOSE_FORBIDDEN)
        assert not getattr(presence, "events", []), presence.__dict__
        control = WebsocketCommunicator(
            app, WS_PATH, subprotocols=[NEGOTIATED_PROTOCOL, f"jwt.{_token(UNBOUND)}"])
        accepted, _ = await control.connect(timeout=5)
        assert accepted is True
        assert json.loads(await control.receive_from(timeout=5))["type"] == "welcome"
        await control.disconnect()


# ------------------------------------------------------------- T5, credential issuance

class _Spy:
    def __init__(self, result=None):
        self.calls = 0
        self.result = result

    def __call__(self, *a, **k):
        self.calls += 1
        return self.result


def _post(view, path, body, server):
    req = RequestFactory().post(path, data=json.dumps(body), content_type="application/json")
    req.scope = {"type": "http", "server": server}
    return view(req)


@pytest.fixture
def issuance(monkeypatch):
    conn = FakeConn()

    class _Ctx:
        def __enter__(self):
            return conn

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(auth_views, "connection", lambda *a, **k: _Ctx())
    monkeypatch.setattr(auth_views.dbconn, "serving_connection", lambda *a, **k: _Ctx())
    monkeypatch.setattr(auth_views, "sig_auth_rate_check", lambda *a, **k: True)
    monkeypatch.setattr(auth_views, "_peer_exists_active", lambda *a, **k: True)
    monkeypatch.setattr(auth_views, "get_config", lambda: SimpleNamespace(
        jwt_signing_key_pem=SK_PEM, jwt_issuer=ISSUER, challenge_ttl_secs=60,
        behind_trusted_proxy=False, dsn="unused", signin_jwt_ttl_secs=600,
        refresh_token_ttl_days=30, peer_jwt_ttl_secs=600))
    return conn


def test_a_challenge_off_the_bound_listener_is_answered_alike_and_stored_nowhere(issuance):
    with _settings():
        off = _post(auth_views.challenge, "/v1/auth/challenge", {"peer_id": str(BOUND)},
                    OTHER_LISTENER)
        assert off.status_code == 200 and set(json.loads(off.content)) == {"nonce", "expires_at"}
        assert not any("INSERT INTO auth_challenges" in s for s in issuance.statements)
        on = _post(auth_views.challenge, "/v1/auth/challenge", {"peer_id": str(BOUND)},
                   BOUND_LISTENER)
        assert on.status_code == 200
        assert any("INSERT INTO auth_challenges" in s for s in issuance.statements)


@pytest.mark.parametrize("view, path", [(auth_views.sign_in, "/v1/auth/sign-in"),
                                        (auth_views.owner_sign_in, "/v1/auth/owner/sign-in")])
def test_sign_in_off_the_bound_listener_consumes_nothing(view, path, issuance, monkeypatch):
    spy = _Spy(result=None)                   # None = "invalid", so the control stops there
    monkeypatch.setattr(auth_views, "_consume_challenge_and_verify", spy)
    body = {"peer_id": str(BOUND), "nonce": "n", "signature_b64": "s"}
    with _settings():
        off = _post(view, path, body, OTHER_LISTENER)
        assert off.status_code == 401 and spy.calls == 0
        on = _post(view, path, body, BOUND_LISTENER)
        assert on.status_code == 401 and spy.calls == 1      # control: reached the consume
        unbound = _post(view, path, dict(body, peer_id=str(UNBOUND)), OTHER_LISTENER)
        assert unbound.status_code == 401 and spy.calls == 2


def test_refresh_off_the_bound_listener_rotates_nothing(issuance, monkeypatch):
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    row = (BOUND, OWNER, future, None, None, uuid.uuid4())   # live: not revoked, not expired

    class _RefreshCursor(_Cursor):
        def execute(self, sql, params=()):
            self.conn.statements.append(sql)
            self._row = row if "FROM refresh_tokens" in sql else None

    monkeypatch.setattr(FakeConn, "cursor", lambda self: _RefreshCursor(self))
    monkeypatch.setattr(FakeConn, "transaction", lambda self: _NullCtx(), raising=False)
    with _settings():
        resp = _post(auth_views.refresh, "/v1/auth/refresh", {"refresh_token": "rt"},
                     OTHER_LISTENER)
    body = json.loads(resp.content)
    assert (resp.status_code, body.get("error")) == (403, LB.ERROR_CODE), body
    assert not any(s.lstrip().startswith(("INSERT", "UPDATE")) for s in issuance.statements)
    assert any("FROM refresh_tokens" in s for s in issuance.statements)   # it did look


@pytest.mark.parametrize("state", ["revoked", "expired"])
def test_a_dead_refresh_token_gets_401_and_does_not_learn_its_peer_is_bound(state, issuance, monkeypatch):
    """kxxx's P3: the listener check runs after the revoked and expired checks."""
    now = dt.datetime.now(dt.timezone.utc)
    row = (BOUND, OWNER, now + dt.timedelta(days=1) if state == "revoked" else now - dt.timedelta(days=1),
           now if state == "revoked" else None, None, uuid.uuid4())

    class _RefreshCursor(_Cursor):
        def execute(self, sql, params=()):
            self.conn.statements.append(sql)
            self._row = row if "FROM refresh_tokens" in sql else None

    monkeypatch.setattr(FakeConn, "cursor", lambda self: _RefreshCursor(self))
    monkeypatch.setattr(FakeConn, "transaction", lambda self: _NullCtx(), raising=False)
    with _settings():
        resp = _post(auth_views.refresh, "/v1/auth/refresh", {"refresh_token": "rt"},
                     OTHER_LISTENER)
    body = json.loads(resp.content)
    assert resp.status_code == 401 and body.get("error") != LB.ERROR_CODE, body


class _NullCtx:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ------------------------------------- the one route that checks a proof a second time

def test_the_memory_read_reader_keeps_a_bound_peers_proof_without_a_second_spend():
    from apps.meshsem import views as meshsem_views
    with _settings():
        token = _token(BOUND)
        conn = FakeConn()
        req = _request(BOUND_LISTENER, token=token,
                       proof=_proof(token, dpop_nonce.issue(BOUND_LISTENER, BOUND)))
        auth = peer_auth.authenticate_peer(conn, req)
        reader = meshsem_views._reader(conn, req, auth)
        assert reader.possession is True and reader.key == _PROOF_PUB
        assert conn.spends() == 1, conn.statements
        # control: the same request through the unbound path spends again and loses possession
        with override_settings(MESHY_LISTENER_BINDINGS={}):
            assert meshsem_views._reader(conn, req, auth).possession is False


# ------------------------------------------------- presigned URLs and owner-minted tokens

def test_a_bound_peer_may_not_mint_a_presigned_url_on_any_listener():
    from apps.files import views as file_views
    with _settings():
        with pytest.raises(peer_errors.ApiError) as exc:
            file_views._refuse_bound_presign(SimpleNamespace(peer_id=BOUND))
        assert (exc.value.status, exc.value.code) == (403, LB.ERROR_CODE)
        file_views._refuse_bound_presign(SimpleNamespace(peer_id=UNBOUND))   # control


def _calls_in(func_name: str, source: Path) -> list[str]:
    import ast
    tree = ast.parse(source.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == func_name)
    calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)
             and isinstance(c.func, (ast.Name, ast.Attribute))]
    calls.sort(key=lambda c: (c.lineno, c.col_offset))          # source order, not walk order
    return [c.func.id if isinstance(c.func, ast.Name) else c.func.attr for c in calls]


def test_both_presigning_routes_and_the_owner_token_mint_call_the_gate():
    files_src = ROOT / "apps" / "files" / "views.py"
    for route in ("create", "presign_url"):
        calls = _calls_in(route, files_src)
        assert "_refuse_bound_presign" in calls, (route, calls)
        assert calls.index("authenticate_peer") < calls.index("_refuse_bound_presign")
    mint = _calls_in("mint_peer_token", ROOT / "apps" / "peers" / "views.py")
    assert "require_listener" in mint and mint.index("require_listener") < mint.index("sign")
