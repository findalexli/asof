"""SSRF guard for live-web requests (live fetch, recorder).

Archive requests only go to fixed public hosts; live requests go wherever a caller points them,
so each hop is checked: http(s) only, and every resolved address must be globally routable
(no loopback, private, link-local incl. cloud metadata 169.254.169.254, CGNAT, multicast, reserved).
Residual risk: DNS rebinding between this check and the connect; deploy live fetch behind an
egress proxy/firewall for defence in depth.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit


class BlockedURL(ValueError):
    pass


async def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise BlockedURL(f"scheme not allowed: {parts.scheme!r}")
    host = parts.hostname
    if not host:
        raise BlockedURL("missing host")
    if parts.username or parts.password:
        raise BlockedURL("credentials in URL not allowed")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM
        )
    except socket.gaierror as e:
        raise BlockedURL(f"cannot resolve {host}: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise BlockedURL(f"{host} resolves to non-public address {ip}")
