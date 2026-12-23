"""`MESHY_LISTENER_BINDINGS`: peers whose credential is accepted on one listener only.

WHY. A peer listed here is served only when its request was accepted by the listener named for
it, for example a loopback listener that only a private tunnel forwards to. Its credential is
then useless on every other listener, the LAN one included.

THE SETTING. A comma-separated list of `<peer uuid>@<ip>:<port>`, an IPv6 address in brackets
(`<uuid>@[::1]:8443`). Unset or blank means OFF: no peer is bound, and nothing anywhere behaves
differently from a server without this module. Anything else must parse completely, or
meshychat/settings.py refuses to load. Refused: a hostname instead of an IP literal, a port
outside 1 to 65535, a malformed uuid, an empty entry and the same peer named twice.

WHERE THE LISTENER COMES FROM. Only the ASGI scope's `server` field: the address and port of
the socket that ACCEPTED the connection, which the server (daphne) reads from the socket itself.
No header is read for this decision: not Host, not X-Forwarded-*, not the client address, not
the scheme. A request with no scope, a missing or malformed `server` (a unix socket, an fd
endpoint, the WSGI test client) is refused for a bound peer and changes nothing for others.

WHAT THIS MODULE IS NOT. It cannot tell WHICH local process opened a loopback connection: every
process on the host that can reach the bound listener is admitted with the bound credential.
The trust boundary is the host.

The parser imports nothing of the project, because meshychat/settings.py calls it while it
loads (the same reason as apps/core/capability_flag.py).
"""
from __future__ import annotations

import ipaddress
import uuid

ENV = "MESHY_LISTENER_BINDINGS"
#: Entries a deployment says MUST be bound (`require` below). Same syntax as ENV.
REQUIRED_ENV = "MESHY_LISTENER_BINDINGS_REQUIRED"

#: The error code every refusal carries, on HTTP and in the auth API alike.
ERROR_CODE = "E_LISTENER_BINDING"
ERROR_MESSAGE = "this peer's credential is accepted only on its bound listener"


class ListenerBindingConfigError(ValueError):
    """MESHY_LISTENER_BINDINGS is set but does not parse. Raised while settings.py loads."""


def _parse_endpoint(raw: str, entry: str, env: str = ENV) -> tuple[str, int]:
    if raw.startswith("["):
        host, sep, rest = raw[1:].partition("]")
        if not sep or not rest.startswith(":"):
            raise ListenerBindingConfigError(f"{env}: bad bracketed address in {entry!r}")
        port_text = rest[1:]
    else:
        host, sep, port_text = raw.rpartition(":")
        if not sep or ":" in host:
            raise ListenerBindingConfigError(
                f"{env}: {entry!r} needs <ip>:<port>, with an IPv6 address in brackets")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ListenerBindingConfigError(
            f"{env}: {host!r} in {entry!r} is not an IP address (hostnames are refused)") from None
    if not port_text.isdigit():
        raise ListenerBindingConfigError(f"{env}: bad port in {entry!r}")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ListenerBindingConfigError(f"{env}: port {port} out of range in {entry!r}")
    return address.compressed, port


def parse(raw: str | None, *, env: str = ENV) -> dict[uuid.UUID, tuple[str, int]]:
    """The whole setting, or a ListenerBindingConfigError naming the first fault. Unset or
    blank returns an empty mapping, which is OFF."""
    if raw is None or not raw.strip():
        return {}
    bindings: dict[uuid.UUID, tuple[str, int]] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            raise ListenerBindingConfigError(f"{env}: empty entry")
        peer_text, sep, endpoint = entry.partition("@")
        if not sep:
            raise ListenerBindingConfigError(f"{env}: {entry!r} needs <peer uuid>@<ip>:<port>")
        try:
            peer = uuid.UUID(peer_text.strip())
        except ValueError:
            raise ListenerBindingConfigError(f"{env}: {peer_text!r} is not a uuid") from None
        if peer in bindings:
            raise ListenerBindingConfigError(f"{env}: peer {peer} is named twice")
        bindings[peer] = _parse_endpoint(endpoint.strip(), entry, env)
    return bindings


def require(bindings: dict[uuid.UUID, tuple[str, int]], raw_required: str | None) -> None:
    """MESHY_LISTENER_BINDINGS_REQUIRED, checked while settings load. Unset or blank requires
    nothing. Set, it must parse exactly as ENV does, and every entry in it must appear in the
    parsed `bindings` with exactly that listener; otherwise a ListenerBindingConfigError names
    each missing entry and the server refuses to load.

    It catches the binding going missing while the requirement stays: ENV absent, blank, naming
    another listener, or leaving the required peer out. It does NOT catch both variables lost
    together, since the process then has nothing to compare with. Only the deployment's own
    read-back after a start sees that: the nonce route answers 200 for the bound peer on its
    listener only on a process that holds the binding, and 404 everywhere else."""
    required = parse(raw_required, env=REQUIRED_ENV)
    missing = []
    for peer, (host, port) in required.items():
        if bindings.get(peer) != (host, port):
            shown = f"[{host}]" if ":" in host else host
            missing.append(f"{peer}@{shown}:{port}")
    if missing:
        raise ListenerBindingConfigError(
            f"{REQUIRED_ENV}: not bound as required by {ENV}: {', '.join(missing)}")


def canonical_server(server) -> tuple[str, int] | None:
    """The ASGI scope's `server` as (canonical ip, port), or None when it is not exactly a
    two-item sequence of an IP literal and an integer port."""
    if not isinstance(server, (list, tuple)) or len(server) != 2:
        return None
    host, port = server
    if not isinstance(host, str) or isinstance(port, bool) or not isinstance(port, int):
        return None
    try:
        return ipaddress.ip_address(host).compressed, port
    except ValueError:
        return None


def is_bound(bindings, peer_id) -> bool:
    """Whether `peer_id` (a UUID or its text) is named in `bindings`."""
    if not bindings or peer_id is None:
        return False
    try:
        return uuid.UUID(str(peer_id)) in bindings
    except ValueError:
        return False


def allowed(bindings, peer_id, server) -> bool:
    """True when the request may proceed: the peer is unbound, or `server` is exactly the
    listener bound to it. An empty `bindings` is True for everyone without parsing `server`."""
    if not is_bound(bindings, peer_id):
        return True
    return canonical_server(server) == bindings[uuid.UUID(str(peer_id))]


def server_of(request):
    """The accepting listener of a Django request, from its ASGI scope only, or None."""
    scope = getattr(request, "scope", None)
    return scope.get("server") if isinstance(scope, dict) else None
