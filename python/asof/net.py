"""Outbound HTTP: a rate limit per host, retries, and a guard against requests to private addresses."""

import asyncio
import ipaddress
import logging
import random
import socket
import time
from urllib.parse import urljoin, urlsplit

import httpx

log = logging.getLogger(__name__)
RETRY = {429, 502, 503, 504, 520, 522, 524}


class HttpError(Exception):
    pass


class BlockedURL(HttpError):
    pass


class Limiter:
    """At most `rps` request starts per second and `parallel` at a time; a 429 pauses every caller."""

    def __init__(self, rps: float, parallel: int = 8):
        self.gap = 1 / rps
        self.next = 0.0
        self.slots = asyncio.Semaphore(parallel)

    async def __aenter__(self):
        await self.slots.acquire()
        start = max(time.monotonic(), self.next)
        self.next = start + self.gap
        try:
            await asyncio.sleep(start - time.monotonic())
        except asyncio.CancelledError:
            self.slots.release()
            raise

    async def __aexit__(self, *_):
        self.slots.release()

    def pause(self, seconds: float):
        self.next = max(self.next, time.monotonic() + seconds)


class Http:
    def __init__(
        self, user_agent: str, rps: dict[str, float], retry_seconds: float = 15, ipv4_only: bool = False
    ):
        self.client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(http2=True, local_address="0.0.0.0" if ipv4_only else None),
            timeout=httpx.Timeout(30, connect=15),
            headers={"User-Agent": user_agent},
        )
        self.limits = {domain: Limiter(r) for domain, r in rps.items()}
        self.retry_seconds = retry_seconds

    def limiter(self, url: str) -> Limiter:
        host = urlsplit(url).hostname or ""
        for domain, limit in self.limits.items():
            if host == domain or host.endswith("." + domain):
                return limit
        return self.limits.setdefault(host, Limiter(2, 4))

    async def get(
        self, url: str, ok: tuple[int, ...] = (), max_bytes: int = 15_000_000, **kw
    ) -> httpx.Response:
        """GET without following redirects. Statuses of 400 and up raise HttpError unless listed in `ok`."""
        limit = self.limiter(url)
        deadline = time.monotonic() + self.retry_seconds
        for attempt in range(5):
            wait = 2**attempt + random.random()
            try:
                async with limit, self.client.stream("GET", url, **kw) as r:
                    body = bytearray()
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) > max_bytes:
                            raise HttpError(f"{url} is larger than {max_bytes >> 20} MB")
                    r._content = bytes(body)
                if r.status_code < 400 or r.status_code in ok:
                    return r
                error = HttpError(f"HTTP {r.status_code} from {url}")
                if r.status_code not in RETRY:
                    raise error
                if r.status_code == 429:
                    asked = r.headers.get("retry-after", "")
                    wait = float(asked) if asked.isdigit() else wait
                    limit.pause(wait)
            except httpx.HTTPError as e:
                error = HttpError(f"{type(e).__name__} from {url}")
            if time.monotonic() + wait > deadline:
                break
            await asyncio.sleep(wait)
        raise error

    async def get_public(self, url: str) -> httpx.Response:
        """GET a caller-supplied URL, checking every redirect hop against private addresses."""
        for _ in range(6):
            await check_public(url)
            r = await self.get(url)
            if not r.is_redirect:
                return r
            url = urljoin(url, r.headers["location"])
        raise HttpError("too many redirects")


async def check_public(url: str) -> None:
    """Refuse URLs that could reach this machine or its network. A DNS answer can still change between
    this check and the connection, so block private ranges at the firewall as well."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        raise BlockedURL(f"not a public web address: {url}")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        found = await asyncio.get_running_loop().getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise BlockedURL(f"cannot resolve {parts.hostname}") from e
    for *_, address in found:
        ip = ipaddress.ip_address(address[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            raise BlockedURL(f"{parts.hostname} is a private address")
