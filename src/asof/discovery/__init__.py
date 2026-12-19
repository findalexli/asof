"""Federated URL discovery. Discovery only proposes candidate URLs; nothing it returns is ever
shown to the caller. Every candidate is re-resolved to an archived capture <= cutoff and ranked
on that old text.

Time-bounded discovery (GDELT: only articles first seen before the cutoff) is preferred; live
engines (SearXNG, ddgs, Firecrawl) widen recall, at the cost that *which* URLs are proposed is
influenced by today's web (content is still strictly pre-cutoff).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..archives.base import urlkey
from ..http import Http
from ..timeutil import to_ts14, utcnow

log = logging.getLogger(__name__)


@dataclass
class Candidate:
    url: str
    title: str | None
    engine: str
    time_bounded: bool  # True if the engine guaranteed the URL existed before the cutoff
    seen: datetime | None = None
    text: str | None = None  # pre-cutoff text supplied by a point-in-time engine (used as-is)
    captured: datetime | None = None  # that text's capture/acquisition time


class Discovery:
    def __init__(
        self,
        backends: list[str],
        http: Http,
        searxng_url: str | None = None,
        firecrawl_url: str | None = None,
        firecrawl_key: str | None = None,
        brave_key: str | None = None,
        keenable_key: str | None = None,
    ):
        self.backends = backends
        self.keenable_key = keenable_key
        self.brave_key = brave_key
        self.timeout = 4.0  # per-backend wall clock; a slow engine must not stall search
        self.timeouts = {"keenable": 8.0, "arquivo": 6.0}
        self.http = http
        self.searxng_url = searxng_url
        self.firecrawl_url = firecrawl_url
        self.firecrawl_key = firecrawl_key

    async def discover(
        self, query: str, cutoff: datetime | None, limit: int, domains: list[str] | None = None, on_batch=None
    ) -> list[Candidate]:
        """Merged candidates from all engines. `on_batch(list)` is called as each engine returns."""
        q = query
        if domains:
            q = f"{query} " + " OR ".join(f"site:{d}" for d in domains[:5])
        tasks, names = [], []
        for b in self.backends:
            n_before = len(tasks)
            if b == "ddgs":
                tasks.append(self._ddgs(q, limit))
            elif b == "searxng" and self.searxng_url:
                tasks.append(self._searxng(q, limit))
            elif b == "firecrawl" and self.firecrawl_url:
                tasks.append(self._firecrawl(q, limit))
            elif b == "keenable":
                tasks.append(self._keenable(query, cutoff, limit))
            elif b == "arquivo":
                tasks.append(self._arquivo(query, cutoff, limit))
            elif b == "wikipedia":
                tasks.append(self._wikipedia(query, min(limit, 10)))
            elif b == "brave" and self.brave_key:
                tasks.append(self._brave(q, limit))
            elif b == "gdelt" and cutoff and utcnow() - cutoff < timedelta(days=89):
                tasks.append(self._gdelt(query, cutoff, limit, domains))
            if len(tasks) > n_before:
                names.append(b)

        async def run(t, n):
            r = await asyncio.wait_for(t, self.timeouts.get(n, self.timeout))
            if on_batch is not None and r:
                on_batch(self._in_domains(r, domains)[:limit])  # let the caller start work early
            return r

        results = await asyncio.gather(*(run(t, n) for t, n in zip(tasks, names)), return_exceptions=True)
        # (Arquivo's full-text search is the slowest engine; it gets the same budget and simply
        # contributes nothing when it misses it.)
        seen: dict[str, Candidate] = {}
        # Interleave engines so one engine can't crowd out the rest; time-bounded engines first.
        lists = [r for r in results if isinstance(r, list)]
        for r in results:
            if isinstance(r, BaseException):
                log.info("discovery backend failed: %r", r)
        lists.sort(key=lambda l: not (l and l[0].time_bounded))
        i = 0
        while len(seen) < limit and any(i < len(l) for l in lists):
            for l in lists:
                if i < len(l):
                    c = l[i]
                    k = urlkey(c.url)
                    if k not in seen:
                        seen[k] = c
            i += 1
        return self._in_domains(list(seen.values()), domains)[:limit]

    @staticmethod
    def _in_domains(cands: list[Candidate], domains: list[str] | None) -> list[Candidate]:
        if not domains:
            return cands
        ds = [d.lower().lstrip(".") for d in domains]
        return [c for c in cands if any(_host(c.url) == d or _host(c.url).endswith("." + d) for d in ds)]

    async def _ddgs(self, q: str, limit: int) -> list[Candidate]:
        from ddgs import DDGS

        def run():
            return DDGS().text(q, max_results=limit, backend="auto")

        rows = await asyncio.wait_for(asyncio.to_thread(run), timeout=12)
        return [Candidate(r["href"], r.get("title"), "ddgs", False) for r in rows or [] if r.get("href")]

    async def _keenable(self, q: str, cutoff: datetime | None, limit: int) -> list[Candidate]:
        # Hosted point-in-time index: `query_time` excludes pages acquired after it. We still
        # re-check every acquired_at against the cutoff and run our leak guard on the text.
        body: dict = {"query": q}
        if cutoff is not None:
            body["query_time"] = cutoff.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.keenable_key:
            url, headers = "https://api.keenable.ai/v1/search", {"X-API-Key": self.keenable_key}
        else:
            url, headers = "https://api.keenable.ai/v1/search/public", {"X-Keenable-Title": "asof"}
        resp = await self.http.client.post(url, json=body, headers=headers, timeout=30)
        resp.raise_for_status()
        out = []
        for r in resp.json().get("results", [])[:limit]:
            acq = _parse_dt(r.get("acquired_at"))
            if cutoff is not None and (acq is None or acq > cutoff):
                continue  # never trust a provider's cutoff blindly
            text = "\n".join(x for x in (r.get("description"), r.get("snippet")) if x)
            pub = _parse_dt(r.get("published_at") or r.get("published") or r.get("date"))
            out.append(
                Candidate(r["url"], r.get("title"), "keenable", cutoff is not None, pub or acq, text or None, acq)
            )
        return out

    async def _arquivo(self, q: str, cutoff: datetime | None, limit: int) -> list[Candidate]:
        # Historical full-text search over Arquivo.pt's collections, bounded by the cutoff itself.
        params = {"q": q, "maxItems": str(min(limit, 25)), "fields": "title,originalURL,tstamp", "dedupValue": "1"}
        if cutoff is not None:
            params["to"] = to_ts14(cutoff)
            params["from"] = to_ts14(cutoff - timedelta(days=730))
        resp = await self.http.get("https://arquivo.pt/textsearch", params=params, retries=0)
        out = []
        for r in resp.json().get("response_items", []):
            u = r.get("originalURL")
            if u:
                out.append(Candidate(u, r.get("title"), "arquivo", cutoff is not None))
        return out

    async def _wikipedia(self, q: str, limit: int, lang: str = "en") -> list[Candidate]:
        # Candidate titles come from today's search index; content is resolved to the revision
        # at the cutoff by the Wikipedia archive source.
        resp = await self.http.get(
            f"https://{lang}.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": q,
                "srlimit": str(limit),
                "format": "json",
                "srprop": "",
            },
            retries=1,
        )
        rows = resp.json().get("query", {}).get("search", [])
        return [
            Candidate(
                f"https://{lang}.wikipedia.org/wiki/{r['title'].replace(' ', '_')}", r["title"], "wikipedia", False
            )
            for r in rows
        ]

    async def _brave(self, q: str, limit: int) -> list[Candidate]:
        resp = await self.http.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": q, "count": str(min(20, limit))},
            headers={"X-Subscription-Token": self.brave_key, "Accept": "application/json"},
            retries=1,
        )
        rows = resp.json().get("web", {}).get("results", [])
        return [Candidate(r["url"], r.get("title"), "brave", False) for r in rows if r.get("url")]

    async def _searxng(self, q: str, limit: int) -> list[Candidate]:
        resp = await self.http.get(
            self.searxng_url.rstrip("/") + "/search", params={"q": q, "format": "json"}, retries=1
        )
        rows = resp.json().get("results", [])[:limit]
        return [Candidate(r["url"], r.get("title"), "searxng", False) for r in rows if r.get("url")]

    async def _firecrawl(self, q: str, limit: int) -> list[Candidate]:
        headers = {"Authorization": f"Bearer {self.firecrawl_key}"} if self.firecrawl_key else {}
        resp = await self.http.client.post(
            self.firecrawl_url.rstrip("/") + "/v2/search",
            json={"query": q, "limit": limit},
            headers=headers,
            timeout=30,
        )
        data = resp.json().get("data", [])
        rows = data.get("web", []) if isinstance(data, dict) else data
        return [Candidate(r["url"], r.get("title"), "firecrawl", False) for r in rows if r.get("url")]

    async def _gdelt(self, q: str, cutoff: datetime, limit: int, domains: list[str] | None) -> list[Candidate]:
        query = q if len(q.split()) > 1 else q
        if domains:
            query += " (" + " OR ".join(f"domainis:{d}" for d in domains[:5]) + ")"
        params = {
            "query": query,
            "mode": "artlist",
            "format": "json",
            "maxrecords": str(min(75, limit * 2)),
            "sort": "hybridrel",
            "startdatetime": to_ts14(cutoff - timedelta(days=88)),
            "enddatetime": to_ts14(cutoff),
        }
        resp = await self.http.get("https://api.gdeltproject.org/api/v2/doc/doc", params=params, retries=0)
        try:
            arts = resp.json().get("articles", [])
        except ValueError:  # GDELT answers rate limits / bad queries with plain text
            log.info("gdelt: %s", resp.text[:120])
            return []
        out = []
        for a in arts:
            seen = None
            try:
                seen = datetime.strptime(a["seendate"], "%Y%m%dT%H%M%SZ").replace(tzinfo=cutoff.tzinfo)
            except Exception:
                pass
            if seen and seen > cutoff:
                continue
            out.append(Candidate(a["url"], a.get("title"), "gdelt", True, seen))
        return out


def _host(url: str) -> str:
    from urllib.parse import urlsplit

    return (urlsplit(url).hostname or "").lower()


def _parse_dt(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None
