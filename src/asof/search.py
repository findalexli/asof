"""As-of search orchestration.

1. Index retrieval: BM25 over versions captured <= cutoff (strict: candidate set, ranking and
   content are all bounded by the cutoff, the same semantics as Perplexity Time Machine).
2. Federated discovery (hybrid mode): live/time-bounded engines propose URLs, each resolved to
   its latest capture <= cutoff via the fetcher (content-bounded, like Exa Snapshot/Parallel).
3. Version swap: every hit is replaced by its URL's latest version <= cutoff.
4. Rerank on the old text (cross-encoder if configured, else in-process BM25 on passages).
5. Leak guard annotations / strict drops; snippets from the old text.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from .archives.base import urlkey
from .config import Settings
from .discovery import Candidate, Discovery
from .fetcher import Fetcher
from .guard import OUTCOME_MARKERS, row_date, scan
from .index import Index
from .metrics import LEAK_DROPS, SEARCH_LATENCY
from .store import DocRow, Store
from .timeutil import from_epoch, iso, to_epoch, utcnow

log = logging.getLogger(__name__)
_TOKEN = re.compile(r"\w+", re.UNICODE)
_STOP = set(
    "a an the of in on at to for and or is are was were be by with from as that this it its what who how when "
    "where which why did does do".split()
)


@dataclass
class Hit:
    row: DocRow
    text: str
    origin: str  # index | discovery
    score: float = 0.0
    passage: str = ""
    verified: bool = True  # False: text from a provider whose timestamp we cannot verify
    copy: tuple[str, int] | None = None  # (archive, capture_ts) of a pre-cutoff copy /v1/fetch can serve


def _tokens(s: str) -> list[str]:
    return [t for t in _TOKEN.findall(s.lower()) if t not in _STOP]


def _passages(text: str, size: int = 700) -> list[str]:
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if len(p.strip()) > 30]
    out, buf = [], ""
    for p in paras:
        if len(buf) + len(p) < size:
            buf = f"{buf}\n{p}" if buf else p
        else:
            if buf:
                out.append(buf)
            buf = p[: size * 2]
    if buf:
        out.append(buf)
    return out or ([text[:size]] if text else [])


class Reranker:
    def __init__(self, model: str | None, device: str | None, timeout: float = 30.0):
        self.model_name = model
        self.device = device
        self.timeout = timeout
        self._model = None
        self._lock = asyncio.Lock()
        self._stuck: asyncio.Future | None = None  # a predict call that outlived its timeout

    def _load(self):
        import torch
        from sentence_transformers import CrossEncoder

        device = self.device or ("cuda" if torch.cuda.is_available() else "cpu")
        kw = {"model_kwargs": {"torch_dtype": torch.float16}} if device.startswith("cuda") else {}
        m = CrossEncoder(self.model_name, device=device, max_length=512, **kw)
        m.predict([("warm up", "the first call compiles kernels")] * 32, batch_size=32)
        return m

    async def warm(self) -> None:
        if self.model_name and self._model is None:
            async with self._lock:
                if self._model is None:
                    self._model = await asyncio.to_thread(self._load)

    async def scores(self, query: str, docs: list[str]) -> list[float] | None:
        if not self.model_name or not docs:
            return None
        if self._stuck is not None:
            if not self._stuck.done():
                return None  # an earlier call is still stuck in the model: skip reranking, don't queue behind it
            self._stuck = None
        try:
            await asyncio.wait_for(self.warm(), self.timeout * 4)
            await asyncio.wait_for(self._lock.acquire(), self.timeout)
        except TimeoutError:
            log.error("reranker busy for over %.0fs; serving BM25 order", self.timeout)
            return None
        try:
            call = asyncio.ensure_future(
                asyncio.to_thread(self._model.predict, [(query, d) for d in docs], batch_size=32)
            )
            done, _ = await asyncio.wait({call}, timeout=self.timeout)
            if not done:
                self._stuck = call
                log.error("reranker timed out after %.0fs; serving BM25 order until it returns", self.timeout)
                return None
            return list(map(float, call.result()))
        finally:
            self._lock.release()


class SearchService:
    def __init__(self, s: Settings, store: Store, index: Index, fetcher: Fetcher, discovery: Discovery):
        self.s = s
        self.store = store
        self.index = index
        self.fetcher = fetcher
        self.discovery = discovery
        self.reranker = Reranker(s.rerank_model, s.rerank_device, s.rerank_timeout)
        self._bg: set[asyncio.Task] = set()

    async def search(
        self,
        query: str,
        cutoff: datetime | None,
        max_results: int = 10,
        mode: str = "hybrid",
        domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        strict: bool = False,
        snippet_chars: int = 600,
        content_chars: int = 0,
    ) -> dict:
        t0 = time.monotonic()
        T = cutoff or utcnow()
        cts = to_epoch(T)
        hits: dict[str, Hit] = {}
        timings: dict[str, int] = {}
        copies: dict[str, tuple[str, int]] = {}  # urlkey -> archive copy found during discovery

        async def timed(name, coro):
            t = time.monotonic()
            try:
                return await coro
            finally:
                timings[name] = int((time.monotonic() - t) * 1000)

        index_task = (
            asyncio.create_task(timed("index", self._from_index(query, cts, domains, exclude_domains, cutoff)))
            if mode in ("index", "hybrid")
            else None
        )
        disc_task = (
            asyncio.create_task(
                timed("discovery", self._from_discovery(query, cutoff, domains, max_results, timings, copies))
            )
            if mode in ("hybrid", "discover")
            else None
        )
        for task in filter(None, (index_task, disc_task)):
            try:
                for h in await task:
                    k = h.row.urlkey
                    # A verified archive copy always beats an unverified provider snippet of the same URL.
                    if k not in hits or (h.verified, h.row.capture_ts) > (hits[k].verified, hits[k].row.capture_ts):
                        hits[k] = h
            except Exception:
                log.exception("search stage failed")

        for h in hits.values():
            if h.verified and h.copy is None:
                h.copy = (h.row.source, h.row.capture_ts)
            elif not h.verified and h.row.urlkey in copies:
                h.copy = copies[h.row.urlkey]
        ranked = await timed("rank", self._rank(query, list(hits.values()), cts))
        # Results an agent can open as of the cutoff come first (stable: relevance order kept within).
        ranked.sort(key=lambda h: h.copy is None)
        results, dropped = [], 0
        per_site: dict[str, int] = {}
        for h in ranked:
            if exclude_domains and any((h.row.host or "").endswith(d) for d in exclude_domains):
                continue
            site = _site(h.row.host)
            if self.s.max_per_domain and per_site.get(site, 0) >= self.s.max_per_domain and not domains:
                continue
            per_site[site] = per_site.get(site, 0) + 1
            pub = row_date(h.row, h.text)
            leak = scan(h.text, T, pub)
            if strict and (leak.suspicious or not h.verified):
                dropped += 1
                LEAK_DROPS.labels(
                    reason="published_after_cutoff" if leak.published_after_cutoff else "later_dates"
                ).inc()
                continue
            results.append(
                {
                    "title": h.row.title or h.row.url,
                    "url": h.row.url,
                    "snippet": _strip_title(h.passage or h.text[: snippet_chars + 300], h.row.title)[:snippet_chars],
                    "date": iso(pub),
                    "capture_time": iso(from_epoch(h.row.capture_ts)),
                    "archive": h.row.source,
                    # verified: capture_time is an archive's save time. false: provider-reported time
                    # (text passed our date/outcome checks but its timestamp is not independently proven).
                    "verified": h.verified,
                    # The pre-cutoff copy /v1/fetch will serve (null: no archive copy found in time).
                    "archive_copy": h.copy and {"archive": h.copy[0], "capture_time": iso(from_epoch(h.copy[1]))},
                    "origin": h.origin,
                    "score": round(h.score, 4),
                    "leak_signals": leak.as_dict(),
                    **({"content": h.text[:content_chars]} if content_chars else {}),
                }
            )
            if len(results) >= max_results:
                break
        took = time.monotonic() - t0
        SEARCH_LATENCY.labels(mode=mode).observe(took)
        out = {
            "query": query,
            "snapshot_as_of": iso(cutoff),
            "mode": mode,
            "results": results,
            "dropped_by_guard": dropped,
            "took_ms": int(took * 1000),
            "timings_ms": timings,
        }
        cov = await self.coverage()
        if cov.get("from_ts"):
            out["index_coverage"] = {
                "source": cov["source"],
                "from": iso(from_epoch(cov["from_ts"])),
                "to": iso(from_epoch(cov["to_ts"])),
                "docs": cov["docs"],
            }
            if cts < cov["from_ts"] and mode != "discover":
                out["notice"] = "snapshot_as_of predates the local index; index results are empty by construction"
        return out

    async def coverage(self) -> dict:
        """Corpus span, refreshed hourly in the background; never blocks a search (empty until first scan)."""
        cached = getattr(self, "_coverage", None)
        if (cached is None or time.monotonic() - cached[0] > 3600) and not getattr(self, "_cov_task", None):

            async def refresh():
                try:
                    self._coverage = (time.monotonic(), await asyncio.to_thread(self.store.coverage))
                finally:
                    self._cov_task = None

            self._cov_task = asyncio.create_task(refresh())
        return cached[1] if cached else {}

    # ---- stages ----------------------------------------------------------------------------
    async def _from_index(self, query: str, cts: int, domains, exclude, cutoff: datetime | None = None) -> list[Hit]:
        raw = await asyncio.to_thread(self.index.search, query, cts, 100, domains, exclude)
        if self.s.recent_window_days:
            # Second pass over the weeks before the cutoff: all-time BM25 alone favours old, long articles, and
            # news queries usually want what was current at the cutoff.
            recent = await asyncio.to_thread(
                self.index.search, query, cts, 50, domains, exclude, cts - self.s.recent_window_days * 86400
            )
            seen = {d for _, d in raw}
            raw = raw + [x for x in recent if x[1] not in seen]
        rows = await self.store.run(self.store.get_docs, [doc_id for _, doc_id in raw])
        best: dict[str, tuple[float, int]] = {}
        for score, doc_id in raw:
            r = rows.get(doc_id)
            if r is not None and r.urlkey not in best:
                best[r.urlkey] = (score, doc_id)
        out = []
        for key, (score, _doc_id) in list(best.items())[:50]:
            # Version swap: the URL's latest version at or before the cutoff.
            row = await self.store.run(self.store.latest_version, key, cts)
            if row is None or (self.s.index_sources and row.source not in self.s.index_sources):
                continue
            text = await self.store.run(self.store.text, row)
            out.append(Hit(row, text, "index", score))
        # Wikipedia revisions are exact and cheap to look up: refresh stored versions to the
        # latest revision at the cutoff (the store may only hold an older one).
        wiki = [h for h in out if h.row.source == "wikipedia"][:10]
        if wiki and cutoff is not None:
            tasks = [
                asyncio.create_task(
                    self.fetcher.fetch(h.row.url, cutoff, fmt="text", freshness="fast", want_content=False)
                )
                for h in wiki
            ]
            done, pending = await asyncio.wait(tasks, timeout=3.0)
            for t in pending:
                t.cancel()
            res = [t.result() for t in done if not t.exception()]
            ids = [r.doc_id for r in res if r.status == "ok" and r.doc_id]
            fresh = await self.store.run(self.store.get_docs, ids)
            by_key = {r.urlkey: r for r in fresh.values()}
            for h in wiki:
                nr = by_key.get(h.row.urlkey)
                if nr and nr.capture_ts > h.row.capture_ts:
                    h.row, h.text = nr, await self.store.run(self.store.text, nr)
        return out

    async def _from_discovery(
        self,
        query: str,
        cutoff: datetime | None,
        domains,
        max_results: int,
        timings: dict | None = None,
        copies: dict | None = None,
    ) -> list[Hit]:
        t = time.monotonic()
        deadline = t + self.s.discovery_budget_s  # whole stage: engines + archive verification
        sem = asyncio.Semaphore(self.s.discovery_concurrency)
        tasks: dict[str, asyncio.Task] = {}

        async def one(url: str):
            async with sem:
                if cutoff is None:
                    return await self.fetcher.fetch(url, None, fmt="text", want_content=False)
                # Index lookup only: the first pre-cutoff copy from any archive will do.
                cap = await self.fetcher.resolve(url, cutoff, freshness="any")
                if cap is None:
                    return None
                if copies is not None:
                    copies[urlkey(url)] = (cap.source, to_epoch(cap.ts))
                if cap.source in ("cc", "wikipedia") or (cap.locator and cap.locator[0] == "doc"):
                    # Cheap to read now (no rate limit / already stored): use the archived text itself.
                    return await self.fetcher.fetch(url, cutoff, fmt="text", freshness="fast", want_content=False)
                return None  # throttled archive: the copy is recorded; /v1/fetch reads it on demand

        early: dict[str, Candidate] = {}

        def start(batch):
            # Verification starts as soon as each engine answers, not after the slowest one.
            for c in batch:
                k = urlkey(c.url)
                early.setdefault(k, c)
                if k not in tasks:
                    tasks[k] = asyncio.create_task(one(c.url))

        try:
            cands = await asyncio.wait_for(
                self.discovery.discover(
                    query, cutoff, max(self.s.discovery_candidates, max_results * 2), domains, on_batch=start
                ),
                timeout=max(0.1, deadline - time.monotonic()),
            )
        except TimeoutError:
            cands = list(early.values())  # engines that answered in time
        if timings is not None:
            timings["discovery_engines"] = int((time.monotonic() - t) * 1000)
            timings["discovery_candidates"] = len(cands)
        if not cands and not tasks:
            return []

        # Candidates that arrive with pre-cutoff text from a point-in-time engine are used for this request only
        # (never stored, marked unverified); the rest are resolved via the archives.
        out = []
        # Providers' timestamps can describe *first* acquisition while the text is from a later
        # re-crawl (observed: Keenable pages stamped September showing "Resolved" in late October).
        # Any provider text mentioning a date after the cutoff is not trusted: it is re-resolved
        # to an archived copy saved before the cutoff (or dropped if none exists).
        if cutoff is not None:
            for c in cands:
                if c.text:
                    rep = scan(c.text, cutoff, None, slack_days=0)
                    if rep.later_dates or rep.future_mentions or OUTCOME_MARKERS.search(c.text):
                        c.text, c.captured = None, None
                        LEAK_DROPS.labels(reason="provider_text_after_cutoff").inc()
        for c in [c for c in cands if c.text and c.captured]:
            # Provider text is kept per request only: it is never written to our store as a
            # capture, because the provider's timestamp cannot be verified.
            from urllib.parse import urlsplit as _us

            pub = c.seen if c.seen and c.seen != c.captured and c.seen <= c.captured else None
            row = DocRow(
                -1,
                c.url,
                urlkey(c.url),
                _us(c.url).hostname,
                c.engine,
                to_epoch(c.captured),
                200,
                None,
                c.title,
                to_epoch(pub),
                None,
                "snippet",
                None,
                None,
                len(c.text),
            )
            out.append(Hit(row, c.text, "discovery", verified=False))
        # Every candidate (provider ones included) is also resolved to an archive copy <= cutoff;
        # where one arrives in time, the verified copy replaces the provider snippet in the merge.
        start(cands)  # live mode (no cutoff) and any candidate not yet started
        if not tasks:
            return out
        end = min(deadline, time.monotonic() + self.s.verify_budget_s)  # after engines answer
        done, pending = await asyncio.wait(list(tasks.values()), timeout=max(0.1, end - time.monotonic()))
        for t in pending:  # cancel: background work would starve the shared archive rate limits
            t.cancel()
        ids = []
        for t in done:
            r = t.result() if not t.exception() else None
            if r and r.status == "ok" and r.doc_id:
                ids.append((r.doc_id, r.text or ""))
        rows = await self.store.run(self.store.get_docs, [i for i, _ in ids])
        for doc_id, text in ids:
            if doc_id in rows:
                out.append(Hit(rows[doc_id], text, "discovery"))
        return out

    async def _rank(self, query: str, hits: list[Hit], cutoff_ts: int | None = None) -> list[Hit]:
        if not hits:
            return []
        q = _tokens(query)
        # Passage selection + lexical BM25 over passages of the (old) text.
        all_passages: list[tuple[int, str, list[str]]] = []
        for i, h in enumerate(hits):
            for p in _passages(h.text)[:40]:
                all_passages.append((i, p, _tokens(p)))
        n = max(1, len(all_passages))
        df = Counter(t for _, _, toks in all_passages for t in set(toks))
        avg = sum(len(t) for _, _, t in all_passages) / n
        best: dict[int, tuple[float, str]] = {}
        for i, p, toks in all_passages:
            tf = Counter(toks)
            s = 0.0
            for t in q:
                if t in tf:
                    idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                    s += idf * tf[t] * 2.2 / (tf[t] + 1.2 * (0.25 + 0.75 * len(toks) / max(avg, 1)))
            if i not in best or s > best[i][0]:
                best[i] = (s, p)
        for i, h in enumerate(hits):
            s, p = best.get(i, (0.0, h.text[:700]))
            title_bonus = sum(1 for t in q if t in set(_tokens(h.row.title or ""))) / max(1, len(q))
            h.passage, h.score = p, s + 2.0 * title_bonus
        ce = await self.reranker.scores(query, [f"{h.row.title or ''}\n{h.passage}" for h in hits])
        if ce is not None:
            for h, s in zip(hits, ce):
                h.score = s
            # Cross-encoder scores are calibrated probabilities: drop clearly irrelevant hits.
            hits = [h for h in hits if h.score >= self.s.rerank_min_score]
        if self.s.recency_half_life_days and cutoff_ts is not None:
            # Mild preference for what was recent at the cutoff: weight 1 for same-day, floor 0.6 for very old.
            hl = self.s.recency_half_life_days * 86400
            for h in hits:
                h.score *= 0.6 + 0.4 * 0.5 ** (max(0, cutoff_ts - h.row.capture_ts) / hl)
        return sorted(hits, key=lambda h: h.score, reverse=True)


def _strip_title(text: str, title: str | None) -> str:
    """Drop a leading '# <title>' heading (and a repeated title) so the snippet starts with body text."""
    t = text.lstrip()
    if title and t.startswith("# " + title):
        t = t[len(title) + 2 :].lstrip()
    if title and t.startswith(title):
        t = t[len(title) :].lstrip()
    return t or text


def _site(host: str | None) -> str:
    """Registrable-ish site key for diversity caps (last two labels; three for co.uk-style)."""
    parts = (host or "").lower().removeprefix("www.").split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac", "gov", "edu") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])
