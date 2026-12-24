"""Readable text, title and publication date from an archived page."""

import re
import warnings
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import lxml.html
from htmldate import find_date

with warnings.catch_warnings():
    warnings.simplefilter("ignore")  # about SOCKS proxies, which are not used
    import trafilatura

SHORT = 300  # characters; below this, extraction probably missed the content


@dataclass
class Extracted:
    title: str | None
    text: str  # Markdown
    published: datetime | None


def extract(data: bytes, content_type: str, url: str, saved: datetime) -> Extracted | None:
    """None if the body is not text."""
    kind = content_type.split(";")[0].strip().lower()
    if kind in ("text/plain", "text/markdown", "application/json"):
        return Extracted(None, data.decode(errors="replace"), None)
    if kind and "html" not in kind and "xml" not in kind:
        return None

    html = decode(data, content_type)
    options = {"output_format": "markdown", "include_links": True, "include_formatting": True, "url": url}
    text = trafilatura.extract(html, **options) or ""
    if len(text) < SHORT:  # front pages and section pages have no main article to find
        text = trafilatura.extract(html, favor_recall=True, **options) or text
    if len(text) < SHORT:
        text = visible_text(html) or text
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    meta = trafilatura.extract_metadata(html)
    return Extracted(
        (meta and meta.title) or (title and " ".join(title[1].split())) or None,
        text,
        published(html, saved),
    )


def decode(data: bytes, content_type: str) -> str:
    declared = re.search(
        r"charset=[\"']?([\w-]+)", content_type + data[:2048].decode("ascii", "ignore"), re.I
    )
    for encoding in (declared[1] if declared else "utf-8", "utf-8", "cp1252"):
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            pass
    return data.decode("utf-8", "replace")


def published(html: str, saved: datetime) -> datetime | None:
    """The page's own date. It cannot be later than the capture; one day is allowed for time zones."""
    latest = (saved + timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        found = find_date(html, original_date=True, max_date=latest)
    except Exception:  # htmldate raises many kinds of error on broken markup
        return None
    return datetime.strptime(found, "%Y-%m-%d").replace(tzinfo=UTC) if found else None


def visible_text(html: str) -> str:
    try:
        root = lxml.html.fromstring(html)
    except (lxml.etree.ParserError, ValueError):
        return ""
    for hidden in root.xpath("//script|//style|//noscript|//template|//svg"):
        hidden.drop_tree()
    lines = (" ".join(t.split()) for t in root.itertext())
    return "\n".join(x for x in lines if len(x) > 1)
