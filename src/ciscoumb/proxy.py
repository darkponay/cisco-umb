"""The real client IP when the service sits behind Apache.

Apache's mod_proxy appends the address it received the request from to
X-Forwarded-For; the shipped Apache config also removes any X-Forwarded-For the
client sent, so the header holds exactly one address. Only the LAST address is
used, and only when the request comes from Apache:
- on a Unix socket (web.listen_socket), every connection comes from Apache;
- on TCP, only from an address in web.trusted_proxies.
Earlier addresses are never used: a client could have written them.
"""

from __future__ import annotations

from ciscoumb.net import IPAddress, parse_ip


def client_ip(
    peer: str | None, forwarded_for: str | None, trusted: frozenset[IPAddress], *, via_socket: bool = False
) -> str | None:
    """The address to check against the phone's registration, or None if there is none to trust."""
    if not via_socket:
        peer_ip = parse_ip(peer)
        if peer_ip is None:
            return None
        if peer_ip not in trusted:
            return str(peer_ip)  # direct connection: the TCP peer is the client
    if not forwarded_for:
        return None  # from the proxy itself, not from a phone
    last = parse_ip(forwarded_for.split(",")[-1])
    return str(last) if last is not None else None
