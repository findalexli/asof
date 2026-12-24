from functools import cached_property
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Every field can be set as ASOF_<NAME>, in the environment or in .env."""

    model_config = SettingsConfigDict(env_prefix="ASOF_", env_file=".env", extra="ignore")

    data_dir: Path = Path("data")
    text_dir: Path | None = None  # the pages' text, if it is not next to the index; may be a slower disk

    # API
    api_keys: list[str] = []
    allow_anonymous: bool = False  # serve without a key, for local use
    rate_limit_per_min: int = 120  # per key

    # Archives read by /v1/fetch. Request rates are the fastest each host tolerated in December 2026.
    archives: list[str] = ["wikipedia", "commoncrawl", "wayback", "arquivo"]
    user_agent: str = "asof/0.2 (+https://github.com/findalexli/open-timetravel)"
    ipv4_only: bool = False  # for networks where IPv6 lookups hang, such as some WSL setups
    commoncrawl_rps: float = 10
    wayback_rps: float = 2
    arquivo_rps: float = 2
    wikipedia_rps: float = 10

    # Hybrid search
    keenable_api_key: str | None = None  # without a key, the rate-limited public endpoint is used
    live_seconds: float = 8  # after this, only the corpus answers

    # Ranking
    rerank_model: str | None = None  # e.g. BAAI/bge-reranker-v2-m3; needs the "rerank" extra
    rerank_seconds: float = 30  # after this, results keep their BM25 order
    max_per_site: int = 2

    @cached_property
    def corpus_dir(self) -> Path:
        return self.data_dir / "corpus"
