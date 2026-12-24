"""Public web archives, each asked the same question: what was the last copy of this URL at a given time?"""

import warnings
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

with warnings.catch_warnings():
    warnings.simplefilter("ignore", SyntaxWarning)  # its regexes predate Python 3.12
    import surt


class ArchiveError(Exception):
    """The archive could not be asked, which is different from having no copy."""


@dataclass(frozen=True)
class Capture:
    archive: str
    url: str
    time: datetime
    status: int
    redirect: str | None = None  # where an archived 3xx pointed
    at: tuple = field(default=(), compare=False)  # how the archive finds the body again


@dataclass
class Body:
    data: bytes
    content_type: str = "text/html"
    title: str | None = None


class Archive(Protocol):
    name: str

    async def latest(self, url: str, cutoff: datetime, ok_only: bool = False) -> Capture | None:
        """The newest 2xx (or, unless ok_only, 3xx) capture of `url` at or before `cutoff`."""

    async def read(self, capture: Capture) -> Body:
        """The body of exactly this capture."""


def urlkey(url: str) -> str:
    """The canonical form Common Crawl and the Wayback Machine sort their indexes by."""
    try:
        return surt.surt(url)
    except Exception:
        return url.lower()


def usable(status: int, ok_only: bool) -> bool:
    return 200 <= status < 300 or (not ok_only and 300 <= status < 400)
