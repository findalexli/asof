"""Wikipedia's revision history, which records every save to the second.

Old revisions are rendered from their wikitext. The API's own HTML would expand templates as they are
today, and an election template from today knows who won.
"""

import re
from datetime import datetime
from urllib.parse import unquote, urlsplit

import mwparserfromhell

from ..net import Http, HttpError
from ..times import iso
from . import ArchiveError, Body, Capture


def article(url: str) -> tuple[str, str] | None:
    """(language, title), or None if `url` is not a Wikipedia article."""
    parts = urlsplit(url)
    host = re.fullmatch(r"([a-z-]+)\.(?:m\.)?wikipedia\.org", parts.hostname or "")
    if not host or not parts.path.startswith("/wiki/"):
        return None
    title = unquote(parts.path.removeprefix("/wiki/")).replace("_", " ")
    return None if title.split(":")[0] in ("", "Special", "File", "Talk") else (host[1], title)


class Wikipedia:
    name = "wikipedia"

    def __init__(self, http: Http):
        self.http = http

    async def latest(self, url: str, cutoff: datetime, ok_only: bool = False) -> Capture | None:
        found = article(url)
        if not found:
            return None
        lang, title = found
        params = {
            "action": "query",
            "prop": "revisions",
            "titles": title,
            "rvlimit": 1,
            "rvstart": iso(cutoff),
            "rvprop": "timestamp|content",
            "rvslots": "main",
            "format": "json",
            "formatversion": 2,
        }
        try:
            reply = (await self.http.get(f"https://{lang}.wikipedia.org/w/api.php", params=params)).json()
        except (HttpError, ValueError) as e:
            raise ArchiveError(f"wikipedia: {e}") from e
        page = (reply.get("query", {}).get("pages") or [{}])[0]
        if not page.get("revisions"):
            return None
        revision = page["revisions"][0]
        text = revision["slots"]["main"].get("content", "")
        link = f"https://{lang}.wikipedia.org/wiki/".__add__
        moved = re.match(r"\s*#REDIRECT\s*\[\[([^\]|#]+)", text, re.I)
        return Capture(
            self.name,
            link(page["title"].replace(" ", "_")),
            datetime.fromisoformat(revision["timestamp"]),
            301 if moved else 200,
            link(moved[1].strip().replace(" ", "_")) if moved else None,
            at=(page["title"], text),
        )

    async def read(self, capture: Capture) -> Body:
        title, wikitext = capture.at
        return Body(f"# {title}\n\n{plain_text(wikitext)}".encode(), "text/markdown", title)


def plain_text(wikitext: str) -> str:
    code = mwparserfromhell.parse(wikitext)
    for tag in code.filter_tags(matches=lambda t: str(t.tag).lower() in ("ref", "gallery", "references")):
        try:
            code.remove(tag)
        except ValueError:
            pass  # inside a tag that is already gone
    lines = code.strip_code(collapse=True).splitlines()
    text = "\n".join(x for x in lines if not x.strip().startswith(("thumb|", "File:", "Category:")))
    return re.sub(r"\n{3,}", "\n\n", text).strip()
