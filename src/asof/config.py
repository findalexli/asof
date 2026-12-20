from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All runtime configuration. Every field can be set via env var ASOF_<NAME>."""

    model_config = SettingsConfigDict(env_prefix="ASOF_", env_file=".env", extra="ignore")

    # Storage. Hot state (SQLite metadata + full-text index) belongs on a fast local disk;
    # bulk blobs (extracted text, raw payloads, Common Crawl cluster indexes) may live elsewhere.
    data_dir: Path = Path("data")
    blob_dir: Path | None = None  # defaults to data_dir/blobs
    cc_index_dir: Path | None = None  # defaults to data_dir/cc
    store_raw: bool = False  # keep raw archived payloads (needed only for re-extraction)

    # Archives
    sources: list[str] = ["cc", "wayback", "arquivo", "wikipedia"]
    user_agent: str = "asof/0.1 (point-in-time search; +https://github.com/)"
    http_timeout: float = 30.0
    http_retry_budget_s: float = 15.0  # total retry time per archive request (Arquivo 503s once held a fetch >120 s)
    wayback_rps: float = 2.0  # Internet Archive answers 429 at 3 req/s (observed 2026-12-03)
    wayback_concurrency: int = 4
    cc_rps: float = 10.0  # data.commoncrawl.org (CloudFront) blocked our IP (403) under ~100 req/s on 2026-12-04
    cc_concurrency: int = 8
    wikipedia_rps: float = 10.0
    arquivo_rps: float = 2.0
    cc_max_crawls_per_lookup: int = 6  # how many crawls back to search for a URL
    cc_loaded_indexes: int = 14
    cc_index_remote: bool = True  # bisect cluster.idx over HTTP (no disk); False = download ~100 MB/crawl
    cc_preload: bool = False  # parse recent cluster indexes at startup (needs persistent disk; ~100 MB each)  # cluster.idx kept in memory (~100MB each)
    max_redirects: int = 5
    max_payload_bytes: int = 15_000_000

    # Search
    discovery: list[str] = [
        "keenable"
    ]  # arquivo textsearch: 0/30 answered within 6 s (eval7)  # general web; also: wikipedia, brave, searxng, firecrawl, gdelt, ddgs
    searxng_url: str | None = None
    brave_api_key: str | None = None
    keenable_api_key: str | None = None  # without a key the rate-limited keyless endpoint is used
    firecrawl_url: str | None = None  # self-hosted Firecrawl: used for live fetch and as a discovery backend
    firecrawl_api_key: str | None = None
    firecrawl_host_header: str | None = None  # e.g. "localhost:3002" for Firecrawl Local behind Docker
    discovery_budget_s: float = 10.0  # wall-clock budget for the whole discovery stage (engines + verification)
    verify_budget_s: float = 5.0  # archive verification time after the engines have answered
    discovery_candidates: int = 20
    discovery_concurrency: int = 10
    rerank_model: str | None = None  # e.g. BAAI/bge-reranker-v2-m3 (needs `asof[rerank]`)
    rerank_device: str | None = None
    rerank_min_score: float = 0.05
    rerank_timeout: float = 30.0  # seconds; on timeout the request falls back to BM25 order
    max_per_domain: int = 2  # result diversity: at most N results from one site (0 = no cap)
    recent_window_days: int = 30  # extra index pass over this many days before the cutoff (0 = off)
    recency_half_life_days: float = 365  # rank weight 0.6 + 0.4 * 0.5^(age/half-life) (0 = off)
    index_sources: list[str] = []  # stored sources searched in the index stage ([] = all), e.g. ["ccnews","asof"]
    index_body_chars: int = 20_000  # chars of body text indexed per document

    # API
    api_keys: list[str] = []
    allow_anonymous: bool = False  # must be set explicitly to run without API keys (dev only)
    max_lookback_days: int | None = None  # None = unlimited
    max_urls_per_fetch: int = 20
    rate_limit_per_min: int = 120  # requests per API key per minute

    @property
    def blobs(self) -> Path:
        return self.blob_dir or (self.data_dir / "blobs")

    @property
    def cc_dir(self) -> Path:
        return self.cc_index_dir or (self.data_dir / "cc")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "asof.db"

    @property
    def index_path(self) -> Path:
        return self.data_dir / "index"


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    for p in (s.data_dir, s.blobs, s.cc_dir, s.index_path):
        p.mkdir(parents=True, exist_ok=True)
    return s
