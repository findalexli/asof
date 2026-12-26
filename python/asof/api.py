"""The HTTP API."""

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from .archives.commoncrawl import CommonCrawl
from .archives.pywb import Arquivo, Wayback
from .archives.wikipedia import Wikipedia
from .cache import Cache
from .config import Settings
from .fetch import Fetcher
from .mcp import Tools
from .net import Http
from .search import Search, as_result
from .times import CutoffError, iso, parse_cutoff

NO_CORPUS = "nothing to search yet: build a corpus with `asof ingest`"


class Body(BaseModel):
    # A misspelled snapshot_as_of must not quietly search the present.
    model_config = ConfigDict(extra="forbid")


class SearchRequest(Body):
    query: str = Field(min_length=1, max_length=2000)
    snapshot_as_of: str | None = None
    days: int | None = Field(None, ge=1)
    max_results: int = Field(10, ge=1, le=50)
    search_domain_filter: list[str] = Field([], max_length=20)
    strict: bool = False
    max_snippet_chars: int = Field(600, ge=50, le=20_000)
    max_content_chars: int = Field(0, ge=0, le=200_000)


class FetchRequest(Body):
    urls: list[str] = Field(min_length=1, max_length=20)
    snapshot_as_of: str | None = None
    freshness: Literal["fast", "best"] = "fast"


class Services:
    """Everything a request needs, shared by the API and the command line."""

    def __init__(self, settings: Settings):
        s = self.settings = settings
        archives = [Wikipedia, CommonCrawl, Wayback, Arquivo]
        rates = {
            "wikipedia.org": s.wikipedia_rps,
            "commoncrawl.org": s.commoncrawl_rps,
            "archive.org": s.wayback_rps,
            "arquivo.pt": s.arquivo_rps,
        }
        self.http = Http(s.user_agent, rates, ipv4_only=s.ipv4_only)
        self.corpus = open_corpus(s)
        cache = Cache(s.data_dir / "cache.db")
        self.fetcher = Fetcher(
            self.http, [a(self.http) for a in archives if a.name in s.archives], cache, self.corpus
        )
        self.search = Search(s, self.corpus)

    @asynccontextmanager
    async def running(self):
        if self.search.reranker:
            await self.search.reranker.load()
        yield self
        await self.http.client.aclose()


def open_corpus(s: Settings):
    from ._engine import Corpus

    # Without a corpus, fetch still works.
    return Corpus(s.corpus_dir, s.text_dir) if s.corpus_dir.exists() else None


def create_app(settings: Settings | None = None) -> FastAPI:
    s = settings or Settings()
    if not s.api_keys and not s.allow_anonymous:
        raise SystemExit("set ASOF_API_KEYS, or ASOF_ALLOW_ANONYMOUS=true for local use")
    services = Services(s)
    used: dict[str, tuple[float, float]] = {}  # caller: (requests left, when that was true)

    def caller(request: Request, authorization: Annotated[str, Header()] = "") -> None:
        key = authorization.removeprefix("Bearer ").strip()
        if s.api_keys and key not in s.api_keys:
            raise HTTPException(401, "invalid API key")
        who, now = key if s.api_keys else request.client.host, time.monotonic()
        left, then = used.get(who, (s.rate_limit_per_min, now))
        left = min(s.rate_limit_per_min, left + (now - then) * s.rate_limit_per_min / 60)
        if left < 1:
            raise HTTPException(429, "rate limit exceeded", {"Retry-After": "1"})
        used[who] = (left - 1, now)

    tools = Tools(services, lambda request: caller(request, request.headers.get("authorization", "")))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with services.running(), tools.running():
            yield

    app = FastAPI(title="asof", lifespan=lifespan)
    app.mount("/mcp", tools)

    def cutoff_of(value: str | None):
        try:
            return parse_cutoff(value)
        except CutoffError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/v1/search", dependencies=[Depends(caller)])
    async def search(q: SearchRequest) -> dict:
        start, cutoff = time.monotonic(), cutoff_of(q.snapshot_as_of)
        if not services.corpus:
            raise HTTPException(503, NO_CORPUS)
        hits = await services.search.search(
            q.query, cutoff, q.max_results, q.search_domain_filter, q.strict, q.days
        )
        return {
            "query": q.query,
            "snapshot_as_of": iso(cutoff) if q.snapshot_as_of else None,
            "results": [as_result(h, cutoff, q.max_snippet_chars, q.max_content_chars) for h in hits],
            "took_ms": round(1000 * (time.monotonic() - start)),
        }

    @app.post("/v1/fetch", dependencies=[Depends(caller)])
    async def fetch(q: FetchRequest) -> dict:
        cutoff = cutoff_of(q.snapshot_as_of) if q.snapshot_as_of else None
        pages = await asyncio.gather(
            *(services.fetcher.fetch(u, cutoff, q.freshness == "fast") for u in q.urls)
        )
        return {"snapshot_as_of": iso(cutoff), "results": [p.as_dict() for p in pages]}

    @app.get("/v1/stats", dependencies=[Depends(caller)])
    async def stats() -> dict:
        parts = services.corpus.parts if services.corpus else []
        first, last = min((p[2] for p in parts), default=None), max((p[3] for p in parts), default=None)
        return {"pages": sum(p[1] for p in parts), "from": iso(first), "to": iso(last)}

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    async def ui():
        return FileResponse(Path(__file__).parent / "ui.html")

    return app
