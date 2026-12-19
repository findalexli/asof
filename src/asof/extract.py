"""Content extraction from archived payloads (trafilatura + htmldate; pypdf for PDFs if installed)."""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import trafilatura
from htmldate import find_date

log = logging.getLogger(__name__)


@dataclass
class Extracted:
    title: str | None
    text: str  # plain text (indexing, snippets)
    markdown: str  # readable markdown (fetch API)
    published: datetime | None  # page's own publication date, if detectable
    lang: str | None
    kind: str  # html | wiki | text | pdf | unsupported


def _decode_html(body: bytes, content_type_header: str | None) -> str:
    enc = None
    if content_type_header and "charset=" in content_type_header.lower():
        enc = content_type_header.lower().split("charset=")[-1].split(";")[0].strip()
    for e in filter(None, (enc, "utf-8", "cp1252")):
        try:
            return body.decode(e)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", "replace")


def extract(
    body: bytes,
    content_type: str,
    url: str,
    captured: datetime,
    raw_ct_header: str | None = None,
    want_markdown: bool = True,
) -> Extracted:
    ct = (content_type or "").lower()
    if ct == "text/x-asof-wikitext":
        text = body.decode("utf-8", "replace")
        title = text.split("\n", 1)[0].lstrip("# ").strip() if text.startswith("#") else None
        return Extracted(title, text, text, None, None, "wiki")
    if ct == "application/pdf" or body[:5] == b"%PDF-":
        return _extract_pdf(body)
    if ct.startswith("text/plain") or ct in ("text/markdown", "application/json"):
        t = body.decode("utf-8", "replace")
        return Extracted(None, t, t, None, None, "text")
    if ct and not any(x in ct for x in ("html", "xml")) and not body.lstrip()[:1] == b"<":
        return Extracted(None, "", "", None, None, "unsupported")

    html = _decode_html(body, raw_ct_header or content_type)
    # Publication dates can never legitimately exceed the capture time.
    max_date = (captured + timedelta(days=1)).strftime("%Y-%m-%d")
    date_params = {"extensive_search": True, "original_date": True, "max_date": max_date}
    doc = trafilatura.bare_extraction(
        html,
        url=url,
        with_metadata=True,
        include_comments=False,
        include_tables=True,
        favor_precision=True,
        date_extraction_params=date_params,
    )
    title = text = None
    published = None
    lang = None
    if doc is not None:
        d = doc if isinstance(doc, dict) else doc.as_dict()
        title = d.get("title")
        text = d.get("text")
        lang = d.get("language")
        published = _to_dt(d.get("date"))
    if not text or len(text) < 300:
        # Index and section pages (homepages) defeat precision-first extraction: retry for recall,
        # then fall back to all visible text.
        try:
            text = trafilatura.extract(html, url=url, favor_recall=True, include_tables=True) or text
        except Exception:
            pass
        if not text or len(text) < 300:
            text = _visible_text(html) or text
    if published is None:
        try:
            published = _to_dt(find_date(html, extensive_search=False, original_date=True, max_date=max_date))
        except Exception:
            published = None
    if published and published > captured + timedelta(days=1):
        published = None
    md = text or ""
    if want_markdown and text:
        try:
            md = (
                trafilatura.extract(
                    html,
                    url=url,
                    output_format="markdown",
                    include_links=True,
                    include_tables=True,
                    include_formatting=True,
                    with_metadata=False,
                )
                or text
            )
        except Exception:
            md = text
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        title = re.sub(r"\s+", " ", m.group(1)).strip() if m else None
    return Extracted(title, text or "", md, published, lang, "html")


def _visible_text(html: str) -> str:
    try:
        import lxml.html

        root = lxml.html.fromstring(html)
    except Exception:
        return ""
    for el in root.xpath("//script|//style|//noscript|//template|//svg"):
        el.drop_tree()
    lines = (re.sub(r"\s+", " ", t).strip() for t in root.itertext())
    return "\n".join(l for l in lines if len(l) > 1)


def _extract_pdf(body: bytes) -> Extracted:
    try:
        from pypdf import PdfReader
    except ImportError:
        return Extracted(None, "", "", None, None, "unsupported")
    try:
        r = PdfReader(io.BytesIO(body))
        text = "\n\n".join((p.extract_text() or "") for p in r.pages[:200])
        title = (r.metadata.title if r.metadata else None) or None
        return Extracted(title, text, text, None, None, "pdf")
    except Exception as e:
        log.debug("pdf extract failed: %s", e)
        return Extracted(None, "", "", None, None, "unsupported")


def _to_dt(v) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None
