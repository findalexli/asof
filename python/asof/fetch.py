"""Read a URL as of a time: find the last copy any archive had by then, and follow its redirects as they
stood at that time."""

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urljoin

from . import leaks
from .archives import Archive, ArchiveError, Capture, urlkey
from .cache import Cache
from .extract import extract
from .net import Http, HttpError
from .times import iso

log = logging.getLogger(__name__)
RATE_LIMITED = ("wayback", "arquivo")


@dataclass
class Fetched:
    url: str
    status: str  # ok, no_content or error
    final_url: str | None = None
    archive: str | None = None
    capture_time: str | None = None
    title: str | None = None
    date: str | None = None
    content: str | None = None
    redirects: list[str] = field(default_factory=list)
    leak_signals: dict | None = None
    error: str | None = None

    as_dict = asdict


class Fetcher:
    def __init__(self, http: Http, archives: list[Archive], cache: Cache, corpus=None):
        self.http = http
        self.archives = {a.name: a for a in archives}
        self.cache = cache
        self.corpus = corpus

    async def fetch(self, url: str, cutoff: datetime | None, fast: bool = True) -> Fetched:
        """`cutoff=None` reads the live page. `fast` settles for the copy in the corpus, or for the first
        archives that answer quickly, instead of comparing all of them."""
        if "://" not in url:
            url = "https://" + url
        try:
            if cutoff is None:
                return await self._live(url)
            return await self._as_of(url, cutoff, fast)
        except (ArchiveError, HttpError) as e:
            return Fetched(url, "error", error=str(e))
        except Exception as e:  # one bad page must not fail the others in a request
            log.exception("fetch failed: %s", url)
            return Fetched(url, "error", error=repr(e)[:300])

    # Resolving

    async def _lookup(self, archive: Archive, url: str, cutoff: datetime, ok_only: bool) -> Capture | None:
        if archive.name == "wikipedia":  # one request answers both "which" and "what", so nothing to cache
            return await archive.latest(url, cutoff, ok_only)
        key = ("lookup", archive.name, urlkey(url), iso(cutoff), ok_only)
        known, value = self.cache.get(*key)
        if known:
            return value and Capture(
                **value | {"time": datetime.fromisoformat(value["time"]), "at": tuple(value["at"])}
            )
        capture = await archive.latest(url, cutoff, ok_only)
        value = capture and asdict(capture) | {"time": iso(capture.time)}
        settled = datetime.now(UTC) - cutoff > timedelta(days=14)  # archives publish captures with a delay
        self.cache.put(*key, value=value, days=30 if settled else 1 / 24)
        return capture

    async def resolve(self, url, cutoff, ok_only=False, fast=False, skip=()) -> Capture | None:
        """The newest capture at or before the cutoff in any archive or in the corpus."""
        archives = [a for a in self.archives.values() if a.name not in skip]
        if any(a.name == "wikipedia" for a in archives):
            capture = await self._lookup(self.archives["wikipedia"], url, cutoff, ok_only)
            if capture:
                return capture
        archives = [a for a in archives if a.name != "wikipedia"]

        found = []
        page = self.corpus and await asyncio.to_thread(self.corpus.get, url, int(cutoff.timestamp()))
        if page:
            found.append(
                Capture(page.source, page.url, datetime.fromtimestamp(page.saved, UTC), 200, at=(page,))
            )
            if fast:
                return found[0]
        groups = [archives]
        if fast:
            groups = [
                [a for a in archives if a.name not in RATE_LIMITED],
                [a for a in archives if a.name in RATE_LIMITED],
            ]
        failed = []
        for group in groups:
            asked = (self._lookup(a, url, cutoff, ok_only) for a in group)
            for answer in await asyncio.gather(*asked, return_exceptions=True):
                if isinstance(answer, Capture):
                    found.append(answer)
                elif isinstance(answer, Exception):
                    failed.append(answer)
            if found:
                return max(found, key=lambda c: c.time)
        if failed:  # an archive we could not ask may hold a copy, so this is not "no copy"
            raise ArchiveError(str(failed[0]))
        return None

    # Reading

    async def _as_of(self, url: str, cutoff: datetime, fast: bool) -> Fetched:
        here, ok_only, skip, hops = url, False, set(), []
        while len(hops) <= 5:
            capture = await self.resolve(here, cutoff, ok_only, fast, skip)
            if capture is None:
                return Fetched(url, "no_content", redirects=hops, error="no copy saved by the cutoff")
            assert capture.time <= cutoff
            if capture.redirect:
                target = urljoin(capture.url, capture.redirect)
                ok_only = urlkey(target) == urlkey(here)  # http to https: the same page, so find its content
                here = target
                hops.append(target)
                continue
            try:
                page = await self._read(capture)
            except ArchiveError as e:
                log.info("%s", e)
                skip.add(capture.archive)
                if skip >= self.archives.keys():
                    raise
                continue
            return self._result(url, capture, page, cutoff, hops)
        return Fetched(url, "no_content", redirects=hops, error="too many redirects")

    async def _read(self, capture: Capture) -> dict | None:
        """{title, text, published} of one capture, or None if it is not text."""
        if capture.archive not in self.archives:  # from the corpus
            page = capture.at[0]
            return {"title": page.title, "text": page.text, "published": iso(page.published)}
        key = ("page", capture.archive, capture.url, iso(capture.time))
        known, page = self.cache.get(*key)
        if not known:
            body = await self.archives[capture.archive].read(capture)
            page = await self._extract(body.data, body.content_type, capture.url, capture.time)
            if page and body.title:
                page["title"] = body.title
            self.cache.put(*key, value=page, days=30)
        return page

    async def _extract(self, data: bytes, content_type: str, url: str, saved: datetime) -> dict | None:
        x = await asyncio.to_thread(extract, data, content_type, url, saved)
        return x and {"title": x.title, "text": x.text, "published": iso(x.published)}

    async def _live(self, url: str) -> Fetched:
        r = await self.http.get_public(url)
        now = datetime.now(UTC)  # after the body arrived, so nothing in it can be newer
        page = await self._extract(r.content, r.headers.get("content-type", ""), str(r.url), now)
        return self._result(url, Capture("live", str(r.url), now, r.status_code), page, now, [])

    def _result(
        self, url: str, capture: Capture, page: dict | None, cutoff: datetime, hops: list[str]
    ) -> Fetched:
        result = Fetched(url, "ok", capture.url, capture.archive, iso(capture.time), redirects=hops)
        if not page or not page["text"].strip():
            result.status, result.error = "no_content", "the copy has no readable text"
            return result
        written = None if page["published"] else leaks.date_from_text(page["text"], capture.time)
        result.title, result.content = page["title"], page["text"]
        result.date = page["published"] or iso(capture.time if capture.archive == "wikipedia" else written)
        result.leak_signals = leaks.later_dates(page["text"], cutoff)
        return result
