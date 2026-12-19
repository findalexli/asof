"""Bulk ingestion of Common Crawl News (CC-NEWS) WARCs.

CC-NEWS records are fetched by Common Crawl shortly after publication; WARC-Date is the
capture time, which becomes the version's capture_ts (the as-of key). Text is extracted with
trafilatura in a process pool and written to the store; the indexer picks it up.
"""

from __future__ import annotations

import gzip
import logging
import os
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from urllib.parse import urlsplit

import httpx
from warcio.archiveiterator import ArchiveIterator

from ..archives.base import urlkey
from ..config import get_settings
from ..extract import extract
from ..store import Store
from ..timeutil import to_epoch

log = logging.getLogger(__name__)
DATA = "https://data.commoncrawl.org"


def _extract_one(args):
    url, ts_iso, ct, body = args
    try:
        cap = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
        ex = extract(body, ct.split(";")[0], url, cap, ct, want_markdown=False)
        if ex.kind != "html" or len(ex.text) < 200:
            return None
        return {
            "url": url,
            "urlkey": urlkey(url),
            "host": urlsplit(url).hostname,
            "source": "ccnews",
            "capture_ts": to_epoch(cap),
            "status": 200,
            "mime": "text/html",
            "title": ex.title,
            "published_ts": to_epoch(ex.published),
            "lang": ex.lang,
            "kind": "html",
            "text": ex.text,
        }
    except Exception:
        return None


def _records(path: str):
    with open(path, "rb") as f:
        for rec in ArchiveIterator(f):
            if rec.rec_type != "response" or not rec.http_headers:
                continue
            if rec.http_headers.get_statuscode() != "200":
                continue
            ct = rec.http_headers.get_header("Content-Type") or ""
            if "html" not in ct:
                continue
            yield (
                rec.rec_headers.get_header("WARC-Target-URI"),
                rec.rec_headers.get_header("WARC-Date"),
                ct,
                rec.content_stream().read(5_000_000),
            )


def run(month: str, n_files: int, skip: int, workers: int, langs: list[str], stride: int = 1) -> None:
    s = get_settings()
    store = Store(s.db_path, s.blobs)
    paths_url = f"{DATA}/crawl-data/CC-NEWS/{month}/warc.paths.gz"
    paths = gzip.decompress(httpx.get(paths_url, timeout=60).content).decode().split()
    todo = paths[skip::stride][:n_files]
    tmpdir = os.environ.get("ASOF_TMP", tempfile.gettempdir())
    with ProcessPoolExecutor(workers) as pool:
        for p in todo:
            t0 = time.time()
            local = os.path.join(tmpdir, os.path.basename(p))
            if not os.path.exists(local):
                log.info("downloading %s", p)
                with httpx.stream("GET", f"{DATA}/{p}", timeout=600, follow_redirects=True) as r:
                    r.raise_for_status()
                    with open(local + ".part", "wb") as f:
                        for chunk in r.iter_bytes(1 << 20):
                            f.write(chunk)
                os.rename(local + ".part", local)
            batch, kept, seen = [], 0, 0
            for row in pool.map(_extract_one, _records(local), chunksize=16):
                seen += 1
                if row is None or (langs and row["lang"] and not any(row["lang"].startswith(l) for l in langs)):
                    continue
                batch.append(row)
                if len(batch) >= 500:
                    kept += store.insert_many(batch)
                    batch = []
            if batch:
                kept += store.insert_many(batch)
            os.remove(local)
            log.info("%s: %d records, %d docs stored in %.0fs", os.path.basename(p), seen, kept, time.time() - t0)
