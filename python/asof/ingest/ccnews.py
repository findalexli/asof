"""Straight from Common Crawl: the news pages it saved up to a few hours ago, with exact save times.

The other two sources are text that somebody has already extracted, and they end months ago. This one reads the raw
crawl, about 11 files of 1 GB a day. The text of each file is kept in data/ccnews, so running it again for the
current month only reads what is new.
"""

import gzip
import logging
import re
import tempfile
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

log = logging.getLogger(__name__)
SITE = "https://data.commoncrawl.org/"
MIN_CHARS = 300
SCHEMA = pa.schema(
    [("url", pa.string()), ("text", pa.string()), ("saved", pa.int64()), ("published", pa.int64())]
)
DECLARED = re.compile(rb"<html[^>]*\slang\s*=\s*[\"']?([a-z]{2})", re.I)
PUBLISHED = re.compile(
    rb"""(?:"datePublished"\s*:\s*"|article:published_time["'][^>]{0,40}content=["'])([0-9T:.+Z-]{10,35})"""
)


def rows(month: str, folder: Path, every: int = 1, since: str = "", workers: int = 4) -> Iterator[tuple]:
    """Pages of a month, from one in `every` of its files, leaving out those begun before the day `since`."""
    began = re.compile(r"CC-NEWS-(\d{8})")
    files = [f for f in listing(month) if began.search(f)[1] >= since.replace("-", "")][::every]
    if not files:
        raise SystemExit(f"Common Crawl lists no news files for {month}")
    folder = folder / month
    folder.mkdir(parents=True, exist_ok=True)

    with ProcessPoolExecutor(workers) as readers, ThreadPoolExecutor(workers + 1) as downloads:

        def load(name: str) -> Path:
            kept = folder / (Path(name).name.removesuffix(".warc.gz") + ".parquet")
            if not kept.exists():
                with tempfile.NamedTemporaryFile(dir=folder, suffix=".warc.gz") as f:
                    download(SITE + name, f)
                    pages = readers.submit(read, f.name, kept).result()
                log.info("%s: %s pages", kept.stem, f"{pages:,}")
            return kept

        for kept in downloads.map(load, files):
            table = pq.read_table(kept)
            yield from zip(*(c.to_pylist() for c in table.columns), strict=True)


def listing(month: str) -> list[str]:
    r = httpx.get(f"{SITE}crawl-data/CC-NEWS/{month.replace('-', '/')}/warc.paths.gz", timeout=60)
    if r.status_code == 404:  # not published yet
        return []
    r.raise_for_status()
    return gzip.decompress(r.content).decode().split()


def download(url: str, f) -> None:
    for attempt in range(5):
        try:
            f.seek(0)
            f.truncate()
            with httpx.stream("GET", url, timeout=60) as r:
                r.raise_for_status()
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
            return f.flush()
        except httpx.HTTPError as e:
            log.info("%s: %r, attempt %d", url, e, attempt + 1)
    raise SystemExit(f"could not download {url}")


def read(warc: str, kept: Path) -> int:
    """Write the English pages of one file to `kept`."""
    from fastwarc.warc import ArchiveIterator, WarcRecordType

    found = []
    with open(warc, "rb") as f:
        for r in ArchiveIterator(f, record_types=WarcRecordType.response, parse_http=True):
            if r.http_headers and r.http_headers.status_code == 200:
                page = page_text(r.reader.read())
                if page:
                    text, published = page
                    found.append(
                        (r.headers["WARC-Target-URI"], text, int(r.record_date.timestamp()), published)
                    )
    unfinished = kept.with_suffix(".unfinished")
    columns = zip(*found, strict=True) if found else [[]] * 4
    pq.write_table(
        pa.table([pa.array(c, t) for c, t in zip(columns, SCHEMA.types, strict=True)], schema=SCHEMA),
        unfinished,
        compression="zstd",
    )
    unfinished.rename(kept)
    return len(found)


def page_text(html: bytes) -> tuple[str, int | None] | None:
    """Title and article as text, and the publication date. None if the page is not in English or has no article."""
    from resiliparse.extract.html2text import extract_plain_text
    from resiliparse.parse.encoding import detect_encoding
    from resiliparse.parse.html import HTMLTree
    from resiliparse.parse.lang import detect_fast

    declared = DECLARED.search(html[:4096])
    if declared and declared[1].lower() != b"en":
        return None
    tree = HTMLTree.parse_from_bytes(html, detect_encoding(html))
    text = extract_plain_text(tree, main_content=True, alt_texts=False, links=False, form_fields=False)
    if len(text) < MIN_CHARS or detect_fast(text)[0] != "en":  # many pages declare the wrong language
        return None
    title = " ".join(re.sub(r"<!--.*?-->", "", tree.title or "").split())
    return (f"# {title}\n\n{text}" if title else text), published(html)


def published(html: bytes) -> int | None:
    found = PUBLISHED.search(html)
    try:
        t = datetime.fromisoformat(found[1].decode())
    except (TypeError, ValueError):
        return None
    return int((t if t.tzinfo else t.replace(tzinfo=UTC)).timestamp())
