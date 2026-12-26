"""Search the corpus as of a time."""

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import leaks
from ._engine import recency, site
from .rerank import Reranker
from .times import iso

# Pages with one headline are the same story if they were saved this close together. A headline that only starts the
# same, or that one site uses again, soon belongs to another story.
SAME_HEADLINE, SAME_START = timedelta(days=7), timedelta(days=1)


@dataclass
class Hit:
    url: str
    title: str | None
    text: str
    archive: str
    saved: datetime
    published: datetime | None
    score: float
    passage: str


class Search:
    def __init__(self, settings, corpus):
        self.settings = settings
        self.corpus = corpus
        self.reranker = settings.rerank_model and Reranker(settings.rerank_model, settings.rerank_seconds)

    async def search(
        self,
        query: str,
        cutoff: datetime,
        max_results: int = 10,
        sites: list[str] | None = None,
        strict: bool = False,
        days: int | None = None,
        without: tuple[str, ...] = (),
    ) -> list[Hit]:
        """The best pages that were visible at the cutoff, or of those saved in the last `days` before it.

        `strict` leaves out pages that mention later dates, `without` those that contain any of these words.
        """

        def wanted(h: Hit) -> bool:
            if mentions(h.url + h.text, without):
                return False
            return not (strict and leaks.later_dates(h.text, cutoff)["suspicious"])

        since = unix(cutoff) - days * 86_400 if days else 0
        limit = 60 if self.reranker else max_results + 5
        while True:
            found = await asyncio.to_thread(self._from_corpus, query, cutoff, limit, sites or [], since)
            hits = one_copy_each([h for h in found if wanted(h)])
            if len(hits) >= max_results or len(found) < limit:
                break
            limit *= 4
        if self.reranker and hits:
            hits = await self._rerank(query, cutoff, hits)
        return hits[:max_results]

    def _from_corpus(
        self, query: str, cutoff: datetime, limit: int, sites: list[str], since: int
    ) -> list[Hit]:
        per_site = 0 if sites else self.settings.max_per_site
        pages = self.corpus.search(query, unix(cutoff), limit, sites, per_site, since)
        return [
            Hit(p.url, p.title, p.text, p.source, utc(p.saved), utc(p.published), p.score, p.passage)
            for p in pages
        ]

    async def _rerank(self, query: str, cutoff: datetime, hits: list[Hit]) -> list[Hit]:
        scores = await self.reranker.scores(query, [f"{h.title or ''}\n{h.passage}" for h in hits])
        if not scores:
            return hits
        for h, s in zip(hits, scores, strict=True):
            h.score = s * recency(unix(h.saved), unix(cutoff))
        return sorted((h for h in hits if h.score >= 0.05), key=lambda h: h.score, reverse=True)


def headline(title: str) -> str:
    """Without the name of the site at the end."""
    return re.split(r"\s[|–—-]\s(?=[^|–—]{2,40}$)", title)[0].strip() or title


def one_copy_each(hits: list[Hit]) -> list[Hit]:
    """The best copy of each story. Many sites print the same agency story, and some give it two addresses."""
    kept, seen = [], {}
    for h in hits:
        words = re.findall(r"\w+", headline(h.title or "").lower())
        copies = seen.setdefault(tuple(words[:10]), []) if len(words) > 3 else []
        for other, theirs in copies:
            same = words == theirs and site(h.url) != site(other.url)
            if abs(h.saved - other.saved) < (SAME_HEADLINE if same else SAME_START):
                break
        else:
            copies.append((h, words))
            kept.append(h)
    return kept


def mentions(text: str, words: tuple[str, ...]) -> bool:
    text = text.lower() if words else ""
    return any(w in text for w in words)


def unix(t: datetime) -> int:
    return int(t.timestamp())


def utc(t: int | None) -> datetime | None:
    return None if t is None else datetime.fromtimestamp(t, UTC)


def as_result(h: Hit, cutoff: datetime, snippet_chars: int, content_chars: int) -> dict:
    title = (h.title or h.url)[:300]  # some pages have their whole text as the headline
    snippet = (h.passage or h.text).lstrip("# \n").removeprefix(title).strip()
    result = {
        "title": title,
        "url": h.url,
        "snippet": snippet[:snippet_chars],
        "date": iso(h.published or leaks.date_from_text(h.text, h.saved)),
        "capture_time": iso(h.saved),
        "archive": h.archive,
        "score": round(h.score, 4),
        "leak_signals": leaks.later_dates(h.text, cutoff),
    }
    if content_chars:
        result["content"] = h.text[:content_chars]
    return result
