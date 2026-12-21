"""HTTP API (FastAPI).

POST /v1/search   {query, snapshot_as_of?, max_results, mode, search_domain_filter, strict}
POST /v1/fetch    {urls[], snapshot_as_of?, format}
GET  /v1/captures ?url=&snapshot_as_of=
GET  /healthz, /metrics, /v1/stats
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, ORJSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from .config import Settings, get_settings
from .discovery import Discovery
from .fetcher import Fetcher, make_http
from .index import Index
from .search import SearchService
from .store import Store
from .timeutil import CutoffError, iso, parse_cutoff

log = logging.getLogger("asof")


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    snapshot_as_of: str | None = None
    max_results: int = Field(10, ge=1, le=50)
    mode: Literal["hybrid", "index", "discover"] = "hybrid"
    search_domain_filter: list[str] = Field(default_factory=list, max_length=20)
    strict: bool = False
    max_snippet_chars: int = Field(600, ge=50, le=20000)
    max_content_chars: int = Field(0, ge=0, le=200000)  # >0 includes each result's pre-cutoff text


class FetchRequest(BaseModel):
    urls: list[str] = Field(min_length=1)
    snapshot_as_of: str | None = None
    format: Literal["markdown", "text", "html"] = "markdown"
    freshness: Literal["best", "fast"] = "best"


class App:
    def __init__(self, s: Settings, run_indexer: bool):
        self.s = s
        self.http = make_http(s)
        self.store = Store(s.db_path, s.blobs)
        self.index = Index(s.index_path, writable=run_indexer)
        self.fetcher = Fetcher(s, self.http, self.store)
        self.discovery = Discovery(
            s.discovery,
            self.http,
            s.searxng_url,
            s.firecrawl_url,
            s.firecrawl_api_key,
            s.brave_api_key,
            s.keenable_api_key,
        )
        self.search = SearchService(s, self.store, self.index, self.fetcher, self.discovery)
        self.run_indexer = run_indexer
        self._task: asyncio.Task | None = None

    async def indexer_loop(self) -> None:
        while True:
            try:
                n = await asyncio.to_thread(self.index.drain, self.store, self.s.index_body_chars)
                if n:
                    log.info("indexed %d docs", n)
            except Exception:
                log.exception("indexer error")
            await asyncio.sleep(3)


def create_app(run_indexer: bool = True) -> FastAPI:
    s = get_settings()
    if not s.api_keys and not s.allow_anonymous:
        raise SystemExit("refusing to start without ASOF_API_KEYS (set ASOF_ALLOW_ANONYMOUS=true for local dev)")
    state: dict[str, App] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        a = App(s, run_indexer)
        state["app"] = a
        if run_indexer:
            a._task = asyncio.create_task(a.indexer_loop())
        await a.search.reranker.warm()
        await a.search.coverage()  # start the corpus-span scan now, off the request path
        cc = a.fetcher.sources.get("cc")
        if cc is not None and s.cc_preload:  # parse recent Common Crawl cluster indexes up front (seconds each)

            async def preload():
                for c in (await cc.crawls())[: s.cc_loaded_indexes]:
                    try:
                        await cc.index(c.id)
                    except Exception as e:
                        log.warning("cc preload %s: %r", c.id, e)

            asyncio.create_task(preload())
        yield
        if a._task:
            a._task.cancel()
        await a.http.aclose()

    app = FastAPI(title="asof", version="0.1.0", default_response_class=ORJSONResponse, lifespan=lifespan)

    buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, last refill)

    def auth(request: Request, authorization: str | None = Header(default=None)) -> None:
        token = (authorization or "").removeprefix("Bearer ").strip()
        if s.api_keys and token not in s.api_keys:
            raise HTTPException(401, "invalid API key")
        # Per-key token bucket (per client IP when anonymous); fetch costs one unit per URL.
        ident = token or (request.client.host if request.client else "anon")
        cap = float(s.rate_limit_per_min)
        now = time.monotonic()
        tokens, last = buckets.get(ident, (cap, now))
        tokens = min(cap, tokens + (now - last) * cap / 60.0)
        if tokens < 1:
            raise HTTPException(429, "rate limit exceeded", headers={"Retry-After": str(int(60 / cap) + 1)})
        buckets[ident] = (tokens - 1, now)

    def cutoff_or_400(v: str | None):
        try:
            return parse_cutoff(v, max_lookback_days=s.max_lookback_days)
        except CutoffError as e:
            raise HTTPException(400, {"type": "invalid_request", "message": str(e)}) from None

    @app.post("/v1/search", dependencies=[Depends(auth)])
    async def search(req: SearchRequest):
        cutoff = cutoff_or_400(req.snapshot_as_of)
        return await state["app"].search.search(
            req.query,
            cutoff,
            req.max_results,
            req.mode,
            req.search_domain_filter or None,
            None,
            req.strict,
            req.max_snippet_chars,
            req.max_content_chars,
        )

    @app.post("/v1/fetch", dependencies=[Depends(auth)])
    async def fetch(req: FetchRequest):
        if len(req.urls) > s.max_urls_per_fetch:
            raise HTTPException(400, f"at most {s.max_urls_per_fetch} urls per request")
        cutoff = cutoff_or_400(req.snapshot_as_of)
        a = state["app"]
        results = await asyncio.gather(*(a.fetcher.fetch(u, cutoff, req.format, req.freshness) for u in req.urls))
        return {"snapshot_as_of": iso(cutoff), "results": [r.as_dict() for r in results]}

    @app.get("/v1/captures", dependencies=[Depends(auth)])
    async def captures(url: str, snapshot_as_of: str):
        cutoff = cutoff_or_400(snapshot_as_of)
        a = state["app"]
        out = {}
        for name, src in a.fetcher.sources.items():
            if not src.handles(url):
                continue
            try:
                c = await src.latest(url, cutoff)
                out[name] = c and {"url": c.url, "capture_time": iso(c.ts), "status": c.status, "mime": c.mime}
            except Exception as e:
                out[name] = {"error": str(e)[:200]}
        return {"url": url, "snapshot_as_of": iso(cutoff), "latest": out}

    @app.get("/v1/stats", dependencies=[Depends(auth)])
    async def stats():
        a = state["app"]
        st = await a.store.run(a.store.stats)
        st["index_docs"] = await asyncio.to_thread(a.index.num_docs)
        return st

    demo_page = (Path(__file__).parent / "demo.html").read_text()

    @app.get("/", include_in_schema=False)
    async def demo():
        return HTMLResponse(demo_page)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/metrics", dependencies=[Depends(auth)])
    async def metrics(request: Request):
        return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app
