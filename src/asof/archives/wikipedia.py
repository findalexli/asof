"""Wikipedia (any *.wikipedia.org language) via MediaWiki revision history.

Revisions carry exact save timestamps, so this is the most precise as-of source there is.
We return the revision's *wikitext* converted to plain text (mwparserfromhell), never the
API's rendered HTML: rendering an old revision expands templates at their *current* version,
which leaks later facts (e.g. election-result or "current events" templates).
"""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import unquote, urlsplit

import mwparserfromhell

from ..http import Http, HttpError
from ..timeutil import iso
from .base import ArchiveError, Capture, Snapshot

_WIKI_RE = re.compile(r"^([a-z\-]{2,12})\.(?:m\.)?wikipedia\.org$")


def parse_wiki_url(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url)
    m = _WIKI_RE.match((parts.hostname or "").lower())
    if not m or not parts.path.startswith("/wiki/"):
        return None
    title = unquote(parts.path[len("/wiki/") :]).replace("_", " ")
    if not title or ":" in title.split(" ")[0] and title.split(":")[0] in {"Special", "File", "Talk"}:
        return None
    return m.group(1), title


class WikipediaSource:
    name = "wikipedia"

    def __init__(self, http: Http):
        self.http = http

    def handles(self, url: str) -> bool:
        return parse_wiki_url(url) is not None

    def _api(self, lang: str) -> str:
        return f"https://{lang}.wikipedia.org/w/api.php"

    async def latest(self, url: str, cutoff: datetime, ok_only: bool = False) -> Capture | None:
        parsed = parse_wiki_url(url)
        if not parsed:
            return None
        lang, title = parsed
        params = {
            "action": "query",
            "prop": "revisions",
            "titles": title,
            "rvlimit": "1",
            "rvdir": "older",
            "rvstart": iso(cutoff),
            "rvprop": "ids|timestamp|content",
            "rvslots": "main",
            "format": "json",
            "formatversion": "2",
        }
        try:
            data = (await self.http.get(self._api(lang), params=params)).json()
        except HttpError as e:
            raise ArchiveError(f"wikipedia: {e}") from e
        pages = data.get("query", {}).get("pages", [])
        if not pages or pages[0].get("missing") or not pages[0].get("revisions"):
            return None
        rev = pages[0]["revisions"][0]
        ts = datetime.fromisoformat(rev["timestamp"].replace("Z", "+00:00"))
        if ts > cutoff:
            return None
        text = rev.get("slots", {}).get("main", {}).get("content", "")
        canon = f"https://{lang}.wikipedia.org/wiki/{pages[0]['title'].replace(' ', '_')}"
        redirect = _wikitext_redirect(text)
        if redirect:
            target = f"https://{lang}.wikipedia.org/wiki/{redirect.replace(' ', '_')}"
            return Capture(
                "wikipedia",
                canon,
                ts,
                301,
                "text/x-wiki",
                str(rev["revid"]),
                target,
                locator=(lang, rev["revid"], pages[0]["title"], ""),
            )
        return Capture(
            "wikipedia",
            canon,
            ts,
            200,
            "text/x-wiki",
            str(rev["revid"]),
            None,
            locator=(lang, rev["revid"], pages[0]["title"], text),
        )

    async def fetch(self, cap: Capture) -> Snapshot:
        lang, revid, title, wikitext = cap.locator
        if cap.status and 300 <= cap.status < 400:
            return Snapshot(cap, cap.status, {"location": cap.redirect or ""}, b"")
        plain = wikitext_to_text(wikitext)
        body = f"# {title}\n\n{plain}".encode()
        return Snapshot(cap, 200, {"content-type": "text/x-asof-wikitext", "x-asof-title": title}, body)


def _wikitext_redirect(text: str) -> str | None:
    m = re.match(r"\s*#REDIRECT\s*\[\[([^\]|#]+)", text, re.I)
    return m.group(1).strip() if m else None


def wikitext_to_text(wikitext: str) -> str:
    code = mwparserfromhell.parse(wikitext)
    # Drop references and templates (templates resolve to *current* content elsewhere anyway).
    for tag in code.filter_tags(matches=lambda n: str(n.tag).lower() in {"ref", "gallery", "references"}):
        try:
            code.remove(tag)
        except ValueError:
            pass
    text = code.strip_code(normalize=True, collapse=True)
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(("thumb|", "File:", "Category:")):
            continue
        lines.append(line)
    out = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", out).strip()
