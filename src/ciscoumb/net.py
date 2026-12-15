"""IP address parsing shared by the configuration and the source-IP check.

Both sides must normalize addresses the same way, or a configured address
would never match the address a request comes from.
"""

from __future__ import annotations

import ipaddress

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def parse_ip(value: str | None) -> IPAddress | None:
    """Parse an IP, dropping an IPv6 zone and unwrapping IPv4-mapped IPv6 (::ffff:a.b.c.d)."""
    if not value:
        return None
    try:
        ip = ipaddress.ip_address(value.strip().split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip
