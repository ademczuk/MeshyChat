"""Server DPoP nonces for peers bound to one listener (apps/core/listener_binding.py).

A bound peer's every request, reads included, must carry a DPoP proof whose 16-byte jti is a
nonce this process issued, on the listener that accepted the request, for that peer, no more
than DPOP_WINDOW_SECS ago. Unbound peers never see this module.

THE NONCE is 16 bytes: 4 bytes of issue time (big-endian seconds), 4 fresh random bytes, and
8 bytes of HMAC-SHA256 over a domain, that time, the random bytes, the accepting listener's
canonical address and port, and the peer id. It is not stored: the MAC is the record. The random
field makes every issuance independent, so two nonces fetched in the same second (an invoke and
its first poll) differ and each spends once; two collide only on a 32-bit random match, and then
the second is refused as a replay, which fails closed. A forgery has to guess the 64-bit MAC, and
a forged nonce is still useless without the peer's DPoP key, since the proof that carries it is
signed by that key. SINGLE USE comes from the proof: the nonce IS the proof's
jti, and apps/peers/auth.py spends the jti with one atomic INSERT ... ON CONFLICT DO NOTHING
RETURNING, so nonce and proof id are spent together or not at all.

THE MAC KEY is random per process, made once at import. A restart therefore kills every nonce
issued before it, including any a local process fetched while the old server was up. The cost:
a nonce is valid only on the process that issued it, which is the single daphne process that
serves both endpoints.

THE NONCE ENDPOINT (`GET /v1/auth/dpop-nonce?peer_id=<uuid>`) needs no credential, on purpose:
a reader fetches it BEFORE it sends any credential. A nonce grants nothing on its own. It is
also wrapped in a JWT signed with the server's token key (audience AUDIENCE), so a reader can
check that the nonce came from the server it pinned. No peer route and no WebSocket accepts that
audience: both require "peer".
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import struct
import time
import uuid

from apps.core import listener_binding
from apps.wsgw.constants import DPOP_WINDOW_SECS

AUDIENCE = "meshy-dpop-nonce"
NONCE_BYTES = 16
_TIME_BYTES = 4
_RANDOM_BYTES = 4
_MAC_BYTES = NONCE_BYTES - _TIME_BYTES - _RANDOM_BYTES
_MAC_DOMAIN = b"meshy/dpop-nonce/v2\x00"

#: Random per process (see the module docstring). Tests replace it to simulate a restart.
_KEY = secrets.token_bytes(32)


def _mac(issued_at: int, fresh: bytes, server: tuple[str, int], peer_id: uuid.UUID) -> bytes:
    host, port = server
    msg = (_MAC_DOMAIN + struct.pack(">I", issued_at) + fresh
           + host.encode("ascii") + b"|" + struct.pack(">H", port) + b"|" + peer_id.bytes)
    return hmac.new(_KEY, msg, hashlib.sha256).digest()[:_MAC_BYTES]


def issue(server, peer_id, *, now: int | None = None) -> bytes | None:
    """A fresh nonce for `peer_id` on the listener `server` (the ASGI scope tuple), or None when
    the listener is not an IP and port this module can name. Every call draws new random bytes."""
    canonical = listener_binding.canonical_server(server)
    if canonical is None:
        return None
    issued_at = int(time.time()) if now is None else now
    fresh = secrets.token_bytes(_RANDOM_BYTES)
    return (struct.pack(">I", issued_at) + fresh
            + _mac(issued_at, fresh, canonical, uuid.UUID(str(peer_id))))


def valid(nonce: bytes, server, peer_id, *, now: int | None = None) -> bool:
    """Whether `nonce` was issued by this process, for `peer_id`, on the listener `server`,
    no more than DPOP_WINDOW_SECS ago. It does NOT check single use: that is the jti spend."""
    if not isinstance(nonce, (bytes, bytearray)) or len(nonce) != NONCE_BYTES:
        return False
    canonical = listener_binding.canonical_server(server)
    if canonical is None:
        return False
    nonce = bytes(nonce)
    issued_at = struct.unpack(">I", nonce[:_TIME_BYTES])[0]
    current = int(time.time()) if now is None else now
    if not 0 <= current - issued_at <= DPOP_WINDOW_SECS:
        return False
    try:
        peer = uuid.UUID(str(peer_id))
    except ValueError:
        return False
    fresh = nonce[_TIME_BYTES:_TIME_BYTES + _RANDOM_BYTES]
    return hmac.compare_digest(nonce[_TIME_BYTES + _RANDOM_BYTES:],
                               _mac(issued_at, fresh, canonical, peer))
