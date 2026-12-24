"""Search as of a time.

index    pages in the corpus that were visible at the cutoff
hybrid   the same, plus what a live search engine finds. Which pages it suggests can depend on what happened
         since, so strict searches leave it out.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from . import leaks
from ._engine import recency, site, url_key
from .fetch import Fetcher
from .keenable import keenable
from .rerank import Reranker
from .times import iso

log = logging.getLogger(__name__)


@dataclass
class Hit:
    url: str
    title: str | None
    text: str
    archive: str
    saved: datetime
    published: datetime | None
    verified: bool = True  # False: the copy's date comes from a search engine, not an archive
    score: float = 0
    passage: str = ""


class Search:
    def __init__(self, settings, corpus, fetcher: Fetcher):
        self.settings = settings
        self.corpus = corpus
        self.fetcher = fetcher
        self.reranker = settings.rerank_model and Reranker(settings.rerank_model, settings.rerank_seconds)

    async def search(
        self,
        query: str,
        cutoff: datetime | None,
        max_results: int = 10,
        mode: str = "hybrid",
        sites: list[str] | None = None,
        strict: bool = False,
    ) -> list[Hit]:
        now = cutoff or datetime.now(UTC)
        sites = sites or []
        limit = 60 if self.reranker else max_results
        while True:
            jobs = [asyncio.to_thread(self._from_corpus, query, now, limit, sites)]
            if mode == "hybrid" and not strict:
                jobs.append(self._from_live(query, cutoff, now, sites))
            groups = await asyncio.gather(*jobs)
            if strict:
                clean = [h for h in groups[0] if not leaks.later_dates(h.text, now)["suspicious"]]
                if len(clean) < max_results and len(groups[0]) == limit:
                    limit *= 4
                    continue
                groups = [clean]
            break
        hits = {}
        for group in groups:
            for h in group:
                same = hits.get(url_key(h.url))
                if not same or (h.verified, h.saved) > (same.verified, same.saved):
                    hits[url_key(h.url)] = h
        ranked = await self._rank(query, now, list(hits.values()))
        return self._spread(ranked, max_results, bool(sites))

    def _from_corpus(self, query: str, now: datetime, limit: int, sites: list[str]) -> list[Hit]:
        if not self.corpus:
            return []
        per_site = 0 if sites else self.settings.max_per_site
        return [from_page(p) for p in self.corpus.search(query, unix(now), limit, sites, per_site)]

    async def _from_live(
        self, query: str, cutoff: datetime | None, now: datetime, sites: list[str]
    ) -> list[Hit]:
        """Pages from the live engine. As of a date, a page counts if the corpus has a copy of it, or if the
        engine dated its text and nothing in the text points past the cutoff."""
        asked = " ".join([query, " OR ".join(f"site:{s}" for s in sites)]).strip()
        try:
            async with asyncio.timeout(self.settings.live_seconds):
                found = await keenable(self.fetcher.http, self.settings.keenable_api_key, asked, cutoff)
                if sites:
                    found = [r for r in found if any(on_site(r.url, s) for s in sites)]
                if cutoff is None:
                    pages = await asyncio.gather(*(self.fetcher.fetch(r.url, None) for r in found))
        except (TimeoutError, httpx.HTTPError) as e:
            log.warning("live search: %r", e)
            return []
        if cutoff is None:
            read = [p for p in pages if p.status == "ok"]
            hits = [
                Hit(p.final_url, p.title, headed(p.title, p.content), "live", now, parse(p.date))
                for p in read
            ]
        else:
            hits = []
            for r in found:
                copy = self.corpus and await asyncio.to_thread(self.corpus.get, r.url, unix(now))
                if copy:
                    hits.append(from_page(copy))
                    continue
                text = headed(r.title, r.text)
                if r.saved <= cutoff and not leaks.reads_as_later(text, cutoff):
                    hits.append(Hit(r.url, r.title, text, "keenable", r.saved, None, verified=False))
        if self.corpus:
            pages = [(h.text, unix(h.saved)) for h in hits]
            scores = await asyncio.to_thread(self.corpus.score, query, unix(now), pages)
            for h, (score, passage) in zip(hits, scores, strict=True):
                h.score, h.passage = score, passage
        return hits

    async def _rank(self, query: str, now: datetime, hits: list[Hit]) -> list[Hit]:
        if self.reranker and hits:
            scores = await self.reranker.scores(query, [f"{h.title or ''}\n{h.passage}" for h in hits])
            if scores:
                for h, s in zip(hits, scores, strict=True):
                    h.score = s * recency(unix(h.saved), unix(now))
                hits = [h for h in hits if h.score >= 0.05]
        return sorted(hits, key=lambda h: h.score, reverse=True)

    def _spread(self, hits: list[Hit], limit: int, one_site_is_fine: bool) -> list[Hit]:
        """At most `max_per_site` results from one site."""
        out, seen = [], {}
        for h in hits:
            s = site(h.url)
            seen[s] = seen.get(s, 0) + 1
            if one_site_is_fine or not self.settings.max_per_site or seen[s] <= self.settings.max_per_site:
                out.append(h)
        return out[:limit]


def from_page(p) -> Hit:
    return Hit(p.url, p.title, p.text, p.source, utc(p.saved), utc(p.published), True, p.score, p.passage)


def headed(title: str | None, text: str) -> str:
    """Text as the corpus has it, starting with the headline."""
    return f"# {title}\n\n{text}" if title and not text.startswith("# ") else text


def unix(t: datetime) -> int:
    return int(t.timestamp())


def utc(t: int | None) -> datetime | None:
    return None if t is None else datetime.fromtimestamp(t, UTC)


def parse(date: str | None) -> datetime | None:
    return datetime.fromisoformat(date) if date else None


def on_site(url: str, domain: str) -> bool:
    return ("." + (urlsplit(url).hostname or "")).endswith("." + domain.lower())


def as_result(h: Hit, now: datetime, snippet_chars: int, content_chars: int) -> dict:
    title = h.title or h.url
    snippet = (h.passage or h.text).lstrip("# \n").removeprefix(title).strip()
    result = {
        "title": title,
        "url": h.url,
        "snippet": snippet[:snippet_chars],
        "date": iso(h.published or leaks.date_from_text(h.text, h.saved)),
        "capture_time": iso(h.saved),
        "archive": h.archive,
        "verified": h.verified,
        "score": round(h.score, 4),
        "leak_signals": leaks.later_dates(h.text, now),
    }
    if content_chars:
        result["content"] = h.text[:content_chars]
    return result
