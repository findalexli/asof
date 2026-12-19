"""Ingest CC-NEWS text already extracted and hosted on Hugging Face (AbedGarra/ccnews2024plus:
gzipped JSONL, one folder per month) into the store and index.

Each record carries the article URL, its CC-NEWS WARC-Date (the capture time = as-of key) and the
publication date. No HTML is fetched or parsed: Common Crawl crawled it, the dataset extracted it.

Incremental by construction:
  * a file is skipped if it was already ingested (tracked in the `ingested_files` table);
  * a version is stored only when its text differs from the URL's previous version (exact hash of
    normalised text; near-duplicates are kept, because a page that changes only by "Resolved: Yes"
    is exactly the change a cutoff must respect);
  * blobs are content-addressed, so identical text across URLs is stored once.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from ..archives.base import urlkey
from ..store import Store
from ..timeutil import to_epoch

log = logging.getLogger(__name__)
_WS = re.compile(r"\s+")


def _dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def text_digest(text: str) -> str:
    return "t:" + hashlib.sha1(_WS.sub(" ", text).strip().lower().encode()).hexdigest()


def _rows(path: Path, langs: set[str], min_chars: int):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            m = d.get("metadata") or {}
            if isinstance(m, str):
                continue
            url, text = m.get("url"), d.get("text") or ""
            cap = _dt(m.get("warc_date"))
            if not url or not cap or len(text) < min_chars:
                continue
            if langs and m.get("language") not in langs:
                continue
            pub = _dt(m.get("date"))
            if pub and pub > cap:
                pub = None  # a publication date can never be later than the capture
            title = m.get("title")
            body = f"# {title}\n\n{text}" if title else text
            yield {
                "url": url,
                "urlkey": urlkey(url),
                "host": urlsplit(url).hostname,
                "source": "ccnews-hf",
                "capture_ts": to_epoch(cap),
                "status": 200,
                "mime": "text/html",
                "digest": text_digest(text),
                "title": title,
                "published_ts": to_epoch(pub),
                "lang": m.get("language"),
                "kind": "html",
                "text": body,
            }


def ingest_file(store: Store, path: Path, langs: set[str], min_chars: int = 300, batch: int = 2000) -> dict:
    stats = {"records": 0, "new_versions": 0, "same_text": 0}
    buf: list[dict] = []

    def flush():
        if not buf:
            return
        # Skip a version only if it repeats the *latest* earlier version of the same URL (A, A -> one row).
        # A -> B -> A keeps all three, so a cutoff after the second A still sees A, not B.
        latest = store.latest_digests({r["urlkey"] for r in buf})  # {urlkey: (capture_ts, digest)}
        fresh = []
        for r in sorted(buf, key=lambda r: r["capture_ts"]):
            prev = latest.get(r["urlkey"])
            if prev and prev[1] == r["digest"] and prev[0] <= r["capture_ts"]:
                stats["same_text"] += 1
                continue
            if prev is None or prev[0] <= r["capture_ts"]:
                latest[r["urlkey"]] = (r["capture_ts"], r["digest"])
            fresh.append(r)
        stats["new_versions"] += store.insert_many(fresh)
        buf.clear()

    for r in _rows(path, langs, min_chars):
        stats["records"] += 1
        buf.append(r)
        if len(buf) >= batch:
            flush()
    flush()
    return stats


def run(
    root: str, months: list[str], store: Store, index=None, langs: set[str] = frozenset({"en"}), body_chars: int = 20000
) -> dict:
    total = {"files": 0, "records": 0, "new_versions": 0, "same_text": 0, "skipped_files": 0}
    t0 = time.time()
    for month in months:
        for path in sorted(Path(root, month).glob("*.jsonl.gz")):
            name = f"{month}/{path.name}"
            if store.file_done(name):
                total["skipped_files"] += 1
                continue
            st = ingest_file(store, path, langs)
            store.mark_file(name, st["records"], st["new_versions"])
            total["files"] += 1
            for k in ("records", "new_versions", "same_text"):
                total[k] += st[k]
            if index is not None:
                index.drain(store, body_chars)
            log.info("%s: %s (%.0f s total)", name, st, time.time() - t0)
    total["seconds"] = round(time.time() - t0, 1)
    return total
