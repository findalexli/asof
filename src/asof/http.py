"""Shared async HTTP client with per-host rate limiting, concurrency caps and backoff.

Archives (Internet Archive in particular) block clients that hammer them, so every
outbound request goes through a HostPolicy: a token bucket (requests/sec), a semaphore
(max in-flight), and a shared pause that all callers honour after a 429/503.
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
import random
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from .metrics import HTTP_REQUESTS

log = logging.getLogger(__name__)


@dataclass
class HostPolicy:
    rps: float
    concurrency: int
    _sem: asyncio.Semaphore = field(init=False)
    _lock: asyncio.Lock = field(init=False)
    _next_slot: float = field(default=0.0, init=False)
    _paused_until: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self._sem = asyncio.Semaphore(self.concurrency)
        self._lock = asyncio.Lock()

    async def acquire_slot(self) -> None:
        async with self._lock:
            now = time.monotonic()
            start = max(now, self._next_slot, self._paused_until)
            self._next_slot = start + 1.0 / self.rps
        delay = start - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)

    def pause(self, seconds: float) -> None:
        self._paused_until = max(self._paused_until, time.monotonic() + seconds)


class HttpError(Exception):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class Http:
    def __init__(
        self,
        user_agent: str,
        timeout: float,
        policies: dict[str, HostPolicy] | None = None,
        default_rps: float = 2.0,
        default_concurrency: int = 4,
        retry_budget_s: float | None = None,
    ):
        # retry_budget_s: never start a retry wait that would end later than this many seconds after the
        # first attempt (API callers answer within seconds; batch jobs pass None and wait out outages).
        self.retry_budget_s = retry_budget_s
        self.client = httpx.AsyncClient(
            http2=True,
            timeout=httpx.Timeout(timeout, connect=15.0),
            headers={"User-Agent": user_agent},
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
            follow_redirects=False,
        )
        self.policies = policies or {}
        self.default_rps = default_rps
        self.default_concurrency = default_concurrency
        self._per_host: dict[str, HostPolicy] = {}

    def policy_for(self, url: str) -> HostPolicy:
        host = urlsplit(url).hostname or ""
        for suffix, pol in self.policies.items():
            if host == suffix or host.endswith("." + suffix):
                return pol
        pol = self._per_host.get(host)
        if pol is None:  # unconfigured hosts get their own polite limiter
            if len(self._per_host) > 50_000:
                self._per_host.clear()
            pol = self._per_host[host] = HostPolicy(self.default_rps, self.default_concurrency)
        return pol

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict | None = None,
        retries: int = 4,
        ok_statuses: tuple[int, ...] = (),
        max_bytes: int | None = None,
    ) -> httpx.Response:
        """Issue a request; retries on network errors, 429 and 5xx with exponential backoff.

        Statuses in ok_statuses (and every status < 400) are returned to the caller as-is.
        """
        pol = self.policy_for(url)
        host = urlsplit(url).hostname or "?"
        last_exc: Exception | None = None
        deadline = time.monotonic() + self.retry_budget_s if self.retry_budget_s else None

        def out_of_budget(wait: float) -> bool:
            return deadline is not None and time.monotonic() + wait > deadline

        for attempt in range(retries + 1):
            async with pol._sem:
                await pol.acquire_slot()
                try:
                    req = self.client.build_request(method, url, headers=headers, params=params)
                    resp = await self.client.send(req, stream=True)
                    try:
                        chunks = []
                        total = 0
                        async for chunk in resp.aiter_raw():
                            chunks.append(chunk)
                            total += len(chunk)
                            if max_bytes and total > max_bytes:
                                break
                        resp._content = _decode(resp, b"".join(chunks))
                    finally:
                        await resp.aclose()
                except (httpx.TransportError, httpx.DecodingError) as e:
                    HTTP_REQUESTS.labels(host=host, status="neterr").inc()
                    last_exc = e
                    wait = min(30, 2**attempt + random.random())
                    if out_of_budget(wait):
                        break
                    await asyncio.sleep(wait)
                    continue
            HTTP_REQUESTS.labels(host=host, status=str(resp.status_code)).inc()
            if resp.status_code < 400 or resp.status_code in ok_statuses:
                return resp
            if resp.status_code in (429, 502, 503, 504, 520, 522, 524):
                wait = _retry_after(resp) or min(60, 2 ** (attempt + 1) + random.random())
                if resp.status_code == 429:
                    pol.pause(wait)
                    log.warning("429 from %s; pausing host for %.1fs", host, wait)
                last_exc = HttpError(f"{resp.status_code} from {url}", resp.status_code)
                if out_of_budget(wait):
                    break
                await asyncio.sleep(wait)
                continue
            raise HttpError(f"{resp.status_code} from {url}", resp.status_code)
        raise HttpError(f"giving up on {url}: {last_exc}", getattr(last_exc, "status", None))

    async def get(self, url: str, **kw) -> httpx.Response:
        return await self.request("GET", url, **kw)

    async def aclose(self) -> None:
        await self.client.aclose()


def _decode(resp: httpx.Response, raw: bytes) -> bytes:
    enc = resp.headers.get("content-encoding", "").lower()
    if not enc or enc == "identity":
        return raw
    try:
        decoder = httpx._decoders.SUPPORTED_DECODERS[enc]()  # type: ignore[attr-defined]
        return decoder.decode(raw) + decoder.flush()
    except Exception:
        return raw


def _retry_after(resp: httpx.Response) -> float | None:
    v = resp.headers.get("retry-after")
    if not v:
        return None
    try:
        return min(300.0, float(v))
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(v)
            return max(0.0, min(300.0, dt.timestamp() - time.time()))
        except Exception:
            return None
