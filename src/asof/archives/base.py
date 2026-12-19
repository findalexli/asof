from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

import surt as _surt


def urlkey(url: str) -> str:
    """SURT canonical key, the join key used by Wayback and Common Crawl CDX indexes."""
    try:
        return _surt.surt(url)
    except Exception:
        return url.lower()


@dataclass(frozen=True)
class Capture:
    source: str  # "cc" | "wayback" | "wikipedia"
    url: str  # original URL as captured
    ts: datetime  # capture (save) time, UTC
    status: int | None  # archived HTTP status
    mime: str | None = None
    digest: str | None = None
    redirect: str | None = None  # archived Location, for 3xx captures when known
    locator: tuple = field(default=(), compare=False)  # source-specific retrieval info


@dataclass
class Snapshot:
    capture: Capture
    status: int
    headers: dict[str, str]
    body: bytes
    truncated: bool = False

    @property
    def content_type(self) -> str:
        return (self.headers.get("content-type") or self.capture.mime or "").split(";")[0].strip().lower()


class ArchiveSource(Protocol):
    name: str

    def handles(self, url: str) -> bool: ...

    async def latest(self, url: str, cutoff: datetime) -> Capture | None:
        """Latest capture of `url` saved at or before `cutoff` (2xx/3xx only)."""

    async def fetch(self, cap: Capture) -> Snapshot:
        """Retrieve the archived payload of exactly this capture."""


class ArchiveError(Exception):
    pass
