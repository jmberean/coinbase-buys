"""
Network helpers.

Coinbase API keys with an IP whitelist only work from the whitelisted address.
Most home whitelists hold the IPv4 address, but on dual-stack networks Python
prefers IPv6, so requests arrive from an un-whitelisted address and fail with
401 Unauthorized. force_ipv4() makes every connection in this process (REST and
WebSocket) resolve to IPv4 only.
"""

import socket

_original_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family not in (0, socket.AF_UNSPEC, socket.AF_INET):
        raise socket.gaierror(socket.EAI_FAMILY, "IPv4-only mode: non-IPv4 family requested")
    return _original_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)


def force_ipv4() -> None:
    """Restrict DNS resolution (and therefore all connections) to IPv4. Idempotent."""
    socket.getaddrinfo = _ipv4_getaddrinfo


def restore_default_resolution() -> None:
    socket.getaddrinfo = _original_getaddrinfo
