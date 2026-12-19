"""As-of fetch: resolve a URL to its latest archived capture at or before a cutoff, across archives.

Guarantees:
  * every byte returned comes from a capture whose save time is <= cutoff;
  * redirects are re-resolved against the cutoff hop by hop (we never follow an archive's own
    redirect, which may land on a later capture);
  * results are written through to the store, so the search index grows with every fetch.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from .archives.arquivo import ArquivoSource
from .archives.base import ArchiveError, ArchiveSource, Capture, Snapshot, urlkey
from .archives.commoncrawl import CommonCrawlSource
from .archives.wayback import WaybackSource
from .archives.wikipedia import WikipediaSource
from .config import Settings
from .extract import Extracted, extract
from .guard import row_date, row_mime, scan
from .http import HostPolicy, Http
from .live import LiveFetcher
from .metrics import FETCH_LATENCY, FETCH_RESULTS
from .store import DocRow, Store
from .timeutil import from_epoch, from_ts14, iso, to_epoch

log = logging.getLogger(__name__)
# Bump when lookup semantics change so stale cached resolutions are ignored (no deletes needed).
LOOKUP_CACHE_VERSION = 2


@dataclass
class FetchResult:
    url: str
    status: str  # ok | no_content | error
    final_url: str | None = None
    archive: str | None = None
    capture_time: datetime | None = None
    title: str | None = None
    published: datetime | None = None
    content: str | None = None
    text: str | None = None
    doc_id: int | None = None
    redirects: list[str] = field(default_factory=list)
    leak: dict | None = None
    error: str | None = None
    content_format: str | None = None

    def as_dict(self, content: bool = True) -> dict:
        d = {
            "url": self.url,
            "status": self.status,
            "final_url": self.final_url,
            "archive": self.archive,
            "capture_time": iso(self.capture_time),
            "title": self.title,
            "date": iso(self.published),
            "redirects": self.redirects,
            "leak_signals": self.leak,
            "content_format": self.content_format,
        }
        if content:
            d["content"] = self.content
        if self.error:
            d["error"] = self.error
        return d


def make_http(s: Settings) -> Http:
    return Http(
        s.user_agent,
        s.http_timeout,
        {
            "archive.org": HostPolicy(s.wayback_rps, s.wayback_concurrency),
            "commoncrawl.org": HostPolicy(s.cc_rps, s.cc_concurrency),
            "wikipedia.org": HostPolicy(s.wikipedia_rps, 8),
            "gdeltproject.org": HostPolicy(0.2, 1),
            "arquivo.pt": HostPolicy(s.arquivo_rps, 6),
        },
        retry_budget_s=s.http_retry_budget_s,
    )


class Fetcher:
    def __init__(self, s: Settings, http: Http, store: Store):
        self.s = s
        self.http = http
        self.store = store
        all_sources: dict[str, ArchiveSource] = {
            "wikipedia": WikipediaSource(http),
            "cc": CommonCrawlSource(
                http,
                s.cc_dir,
                s.cc_max_crawls_per_lookup,
                s.cc_loaded_indexes,
                s.max_payload_bytes,
                remote_index=s.cc_index_remote,
            ),
            "wayback": WaybackSource(http, s.max_payload_bytes),
            "arquivo": ArquivoSource(http, s.max_payload_bytes),
        }
        self.sources = {k: v for k, v in all_sources.items() if k in s.sources}
        self.live = LiveFetcher(s, http)

    # ---- resolution ----------------------------------------------------------------------
    async def _lookup(self, src: ArchiveSource, url: str, cutoff: datetime, ok_only: bool) -> Capture | None:
        key, cts = urlkey(url), to_epoch(cutoff)
        # Past cutoffs are stable; very recent ones may still gain captures (archive ingest lag).
        max_age = 30 * 86400 if (time.time() - cts) > 14 * 86400 else 3600
        if src.name != "wikipedia":
            hit, cached = await self.store.run(
                self.store.get_lookup, f"{src.name}:v{LOOKUP_CACHE_VERSION}", key, cts, ok_only, max_age
            )
            if hit:
                return _cap_from_json(cached) if cached else None
        cap = await src.latest(url, cutoff, ok_only=ok_only)
        if src.name != "wikipedia":
            await self.store.run(
                self.store.put_lookup,
                f"{src.name}:v{LOOKUP_CACHE_VERSION}",
                key,
                cts,
                ok_only,
                _cap_to_json(cap) if cap else None,
            )
        return cap

    async def resolve(
        self,
        url: str,
        cutoff: datetime,
        ok_only: bool = False,
        freshness: str = "best",
        exclude: set[str] = frozenset(),
    ) -> Capture | None:
        """Latest capture <= cutoff across archives.

        freshness="best": query all general archives, newest capture wins (slower, Wayback-limited).
        freshness="fast": Common Crawl first; fall back to Wayback only if CC has nothing.
        """
        wiki = self.sources.get("wikipedia")
        if wiki and wiki.handles(url) and "wikipedia" not in exclude:
            try:
                return await self._lookup(wiki, url, cutoff, ok_only)
            except ArchiveError as e:
                log.info("wikipedia lookup failed for %s: %s", url, e)
        general = [s for n, s in self.sources.items() if n != "wikipedia" and n not in exclude]
        # Our own store (ingested news, recorder captures, earlier fetches) is an archive too.
        local = None
        if "local" not in exclude:
            row = await self.store.run(self.store.latest_version, urlkey(url), to_epoch(cutoff))
            if row is not None:
                local = Capture(
                    row.source,
                    row.url,
                    from_epoch(row.capture_ts),
                    200,
                    row_mime(row),
                    None,
                    None,
                    locator=("doc", row.id),
                )
        if freshness == "fast" and local is not None:
            return local
        if freshness == "any":
            # First pre-cutoff copy from any archive wins (search-time existence check).
            errs = []
            tasks = [asyncio.create_task(self._lookup(s, url, cutoff, ok_only)) for s in general]
            try:
                for fut in asyncio.as_completed(tasks):
                    try:
                        cap = await fut
                    except Exception as e:
                        errs.append(e)
                        continue
                    if cap:
                        return cap
            finally:
                for t in tasks:  # don't spend rate-limited archive slots on an answered question
                    t.cancel()
            if local is not None:
                return local
            if errs and len(errs) == len(general):
                raise ArchiveError(f"archive lookup failed: {errs[0]!r}"[:300])
            return None
        if freshness == "fast":
            # Unthrottled archives first; Wayback and Arquivo (rate-limited) in parallel only if they miss.
            slow = {"wayback", "arquivo"}  # tightly rate-limited hosts
            tiers = [[s for s in general if s.name not in slow], [s for s in general if s.name in slow]]
            errs = []
            for tier in [t for t in tiers if t]:
                results = await asyncio.gather(
                    *(self._lookup(s, url, cutoff, ok_only) for s in tier), return_exceptions=True
                )
                caps = [r for r in results if isinstance(r, Capture)]
                for r in results:
                    if isinstance(r, BaseException):
                        log.info("lookup failed for %s: %r", url, r)
                        errs.append(r)
                if caps:
                    return max(caps, key=lambda c: (c.ts, c.source == "cc"))
            if errs:  # an archive we could not ask might hold a copy
                raise ArchiveError(f"archive lookup failed: {errs[0]!r}"[:300])
            return None
        results = await asyncio.gather(
            *(self._lookup(s, url, cutoff, ok_only) for s in general), return_exceptions=True
        )
        caps = [r for r in results if isinstance(r, Capture)] + ([local] if local else [])
        errors = [r for r in results if isinstance(r, BaseException)]
        for r in errors:
            log.warning("lookup error for %s: %r", url, r)
        if not caps:
            if errors:
                # Don't report "not archived" when we simply couldn't ask: surface a retryable error.
                raise ArchiveError(f"archive lookup failed: {errors[0]!r}"[:300])
            return None
        # Newest wins; on equal timestamps prefer Common Crawl (no rate limit).
        return max(caps, key=lambda c: (c.ts, c.source == "cc"))

    # ---- fetching --------------------------------------------------------------------------
    async def fetch(
        self,
        url: str,
        cutoff: datetime | None,
        fmt: str = "markdown",
        freshness: str = "best",
        want_content: bool = True,
    ) -> FetchResult:
        t0 = time.monotonic()
        try:
            if cutoff is None:
                res = await self.live.fetch(url, fmt)
                if res.status == "ok" and res.text:  # live copies are captures too: store them
                    final = res.final_url or url
                    res.doc_id = await self.store.run(
                        self.store.insert_doc,
                        url=final,
                        urlkey=urlkey(final),
                        host=urlsplit(final).hostname,
                        source="live",
                        capture_ts=to_epoch(res.capture_time),
                        status=200,
                        mime=None,
                        digest=None,
                        title=res.title,
                        published_ts=to_epoch(res.published),
                        lang=None,
                        kind="html",
                        text=res.text,
                        markdown=res.content if fmt == "markdown" else None,
                        raw=None,
                    )
            else:
                res = await self._fetch_asof(url, cutoff, fmt, freshness, want_content)
        except Exception as e:  # never let one URL fail a batch
            log.exception("fetch failed for %s", url)
            res = FetchResult(url, "error", error=str(e)[:300])
        FETCH_LATENCY.observe(time.monotonic() - t0)
        FETCH_RESULTS.labels(status=res.status, archive=res.archive or "none").inc()
        return res

    async def _fetch_asof(
        self, url: str, cutoff: datetime, fmt: str, freshness: str, want_content: bool
    ) -> FetchResult:
        if not urlsplit(url).scheme:
            url = "https://" + url
        cur, ok_only, chain = url, False, []
        failed: set[str] = set()
        for _hop in range(self.s.max_redirects + 1):
            try:
                cap = await self.resolve(cur, cutoff, ok_only=ok_only, freshness=freshness, exclude=failed)
            except ArchiveError as e:
                return FetchResult(url, "error", redirects=chain, error=str(e))
            if cap is None:
                return FetchResult(
                    url,
                    "no_content",
                    redirects=chain,
                    error="no capture at or before cutoff"
                    if not chain
                    else "redirect target not archived before cutoff",
                )
            assert cap.ts <= cutoff, "capture after cutoff"  # hard invariant

            if cap.locator and cap.locator[0] == "doc":  # resolved from our own store
                row = (await self.store.run(self.store.get_docs, [cap.locator[1]])).get(cap.locator[1])
                if row:
                    return await self._from_row(url, row, cutoff, fmt, chain, want_content)
                failed.add("local")
                continue
            # Already extracted this exact capture? Serve from store.
            # (Not for format=html: raw HTML isn't kept, so re-read the archive copy.)
            row = (
                None
                if fmt == "html" and not self.s.store_raw
                else await self.store.run(self.store.find_doc, urlkey(cap.url), cap.source, to_epoch(cap.ts))
            )
            if row and row.status and 200 <= row.status < 300:
                return await self._from_row(url, row, cutoff, fmt, chain, want_content)

            try:
                snap = await self.sources[cap.source].fetch(cap)
            except ArchiveError as e:
                log.info("fetch from %s failed for %s: %s", cap.source, cur, e)
                failed.add(cap.source)
                if len(failed - {"local"}) >= len(self.sources):
                    return FetchResult(url, "error", redirects=chain, error=str(e)[:300])
                continue

            if snap.status == 399:  # Wayback: exact capture unavailable, points at another capture
                alt = snap.headers.get("x-asof-alt-ts")
                if alt and from_ts14(alt) <= cutoff:
                    cap = Capture(cap.source, cap.url, from_ts14(alt), cap.status, cap.mime, None, None, locator=(alt,))
                    try:
                        snap = await self.sources[cap.source].fetch(cap)
                    except ArchiveError:
                        failed.add(cap.source)
                        continue
                else:
                    failed.add(cap.source)
                    continue

            if 300 <= snap.status < 400:
                target = snap.headers.get("location") or cap.redirect
                if not target:
                    return FetchResult(url, "no_content", redirects=chain, error="archived redirect without target")
                target = urljoin(cap.url, target)
                chain.append(target)
                ok_only = urlkey(target) == urlkey(cur)  # self-redirect (http->https etc.): need a 2xx capture
                cur = target
                continue
            if snap.status >= 400:
                return FetchResult(
                    url,
                    "no_content",
                    final_url=cap.url,
                    archive=cap.source,
                    capture_time=cap.ts,
                    redirects=chain,
                    error=f"archived HTTP {snap.status}",
                )
            return await self._materialize(url, snap, cutoff, fmt, chain, want_content)
        return FetchResult(url, "no_content", redirects=chain, error="too many redirects")

    async def _materialize(
        self, url: str, snap: Snapshot, cutoff: datetime, fmt: str, chain: list[str], want_content: bool
    ) -> FetchResult:
        cap = snap.capture
        ex: Extracted = await asyncio.to_thread(
            extract, snap.body, snap.content_type, cap.url, cap.ts, snap.headers.get("content-type"), True
        )
        if ex.kind == "unsupported" or not ex.text.strip():
            return FetchResult(
                url,
                "no_content",
                final_url=cap.url,
                archive=cap.source,
                capture_time=cap.ts,
                redirects=chain,
                error=f"no extractable text ({snap.content_type or 'unknown type'})",
            )
        title = ex.title or snap.headers.get("x-asof-title")
        if ex.kind == "wiki" and ex.published is None:
            ex.published = cap.ts  # a revision's save time is the page's own "last edited" date
        doc_id = await self.store.run(
            self.store.insert_doc,
            url=cap.url,
            urlkey=urlkey(cap.url),
            host=urlsplit(cap.url).hostname,
            source=cap.source,
            capture_ts=to_epoch(cap.ts),
            status=200,
            mime=snap.content_type,
            digest=cap.digest,
            title=title,
            published_ts=to_epoch(ex.published),
            lang=ex.lang,
            kind=ex.kind,
            text=ex.text,
            markdown=ex.markdown,
            raw=snap.body if self.s.store_raw else None,
        )
        leak = scan(ex.text, cutoff, ex.published)
        content = None
        if want_content:
            content = (
                ex.markdown if fmt == "markdown" else ex.text if fmt == "text" else snap.body.decode("utf-8", "replace")
            )
        return FetchResult(
            url,
            "ok",
            final_url=cap.url,
            archive=cap.source,
            capture_time=cap.ts,
            title=title,
            published=ex.published,
            content=content,
            text=ex.text,
            doc_id=doc_id,
            redirects=chain,
            leak=leak.as_dict(),
            content_format=fmt if want_content else None,
        )

    async def _from_row(
        self, url: str, row: DocRow, cutoff: datetime, fmt: str, chain: list[str], want_content: bool
    ) -> FetchResult:
        text = await self.store.run(self.store.text, row)
        content, cf = None, None
        if want_content:
            # Raw HTML is not kept by default (store_raw=False): serve markdown and say so.
            content = await self.store.run(self.store.markdown, row) if fmt in ("markdown", "html") else text
            cf = "markdown" if fmt in ("markdown", "html") else "text"
        pub = row_date(row, text)
        return FetchResult(
            url,
            "ok",
            final_url=row.url,
            archive=row.source,
            capture_time=from_epoch(row.capture_ts),
            title=row.title,
            published=pub,
            content=content,
            text=text,
            doc_id=row.id,
            redirects=chain,
            leak=scan(text, cutoff, pub).as_dict(),
            content_format=cf,
        )


def _cap_to_json(c: Capture) -> dict:
    return {
        "source": c.source,
        "url": c.url,
        "ts": iso(c.ts),
        "status": c.status,
        "mime": c.mime,
        "digest": c.digest,
        "redirect": c.redirect,
        "locator": list(c.locator),
    }


def _cap_from_json(d: dict) -> Capture:
    return Capture(
        d["source"],
        d["url"],
        datetime.fromisoformat(d["ts"].replace("Z", "+00:00")),
        d["status"],
        d.get("mime"),
        d.get("digest"),
        d.get("redirect"),
        locator=tuple(d.get("locator") or ()),
    )
