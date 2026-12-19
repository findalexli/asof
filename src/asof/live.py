"""Live-web fetch (no cutoff). Delegates to a self-hosted Firecrawl when configured (JS rendering,
anti-bot handling), otherwise a plain HTTP GET + trafilatura."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .extract import extract
from .http import Http, HttpError
from .netguard import BlockedURL, check_url
from .timeutil import utcnow

if TYPE_CHECKING:
    from .config import Settings


class LiveFetcher:
    def __init__(self, s: Settings, http: Http):
        self.s = s
        self.http = http

    async def fetch(self, url: str, fmt: str):
        from .fetcher import FetchResult

        try:
            await check_url(url)
        except BlockedURL as e:
            return FetchResult(url, "error", error=f"blocked: {e}")
        if self.s.firecrawl_url:
            headers = {"Content-Type": "application/json"}
            if self.s.firecrawl_api_key:
                headers["Authorization"] = f"Bearer {self.s.firecrawl_api_key}"
            if self.s.firecrawl_host_header:  # Firecrawl Local only answers requests addressed to localhost
                headers["Host"] = self.s.firecrawl_host_header
            try:
                resp = await self.http.client.post(
                    self.s.firecrawl_url.rstrip("/") + "/v2/scrape",
                    json={"url": url, "formats": ["markdown"], "onlyMainContent": True},
                    headers=headers,
                    timeout=90,
                )
                data = resp.json().get("data") or {}
                md = data.get("markdown") or ""
                meta = data.get("metadata") or {}
                status = meta.get("statusCode") or 200
                if md and status < 400:
                    return FetchResult(
                        url,
                        "ok",
                        final_url=meta.get("sourceURL") or url,
                        archive="live",
                        capture_time=utcnow(),
                        title=meta.get("title"),
                        content=md,
                        text=md,
                    )
            except Exception:
                pass  # fall through to direct fetch
        try:
            resp = await self.http.get(url, max_bytes=self.s.max_payload_bytes)
            hops = 0
            while 300 <= resp.status_code < 400 and hops < self.s.max_redirects:
                url2 = str(resp.next_request.url) if resp.next_request else resp.headers.get("location")
                await check_url(url2)  # every hop: a public URL may redirect to an internal one
                resp = await self.http.get(url2, max_bytes=self.s.max_payload_bytes)
                hops += 1
        except BlockedURL as e:
            return FetchResult(url, "error", error=f"blocked: {e}")
        except HttpError as e:
            return FetchResult(url, "error", error=str(e))
        now = utcnow()  # stamp after the body arrived: content can't be newer than its capture time
        ex = extract(
            resp.content, resp.headers.get("content-type", ""), str(resp.url), now, resp.headers.get("content-type")
        )
        if not ex.text:
            return FetchResult(url, "no_content", final_url=str(resp.url), archive="live", capture_time=now)
        content = ex.markdown if fmt == "markdown" else ex.text
        return FetchResult(
            url,
            "ok",
            final_url=str(resp.url),
            archive="live",
            capture_time=now,
            title=ex.title,
            published=ex.published,
            content=content,
            text=ex.text,
        )
