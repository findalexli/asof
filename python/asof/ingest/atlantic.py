"""commoncrawl/atlantic-cc-v1.0: the text of every CC-NEWS crawl since August 2016.

Rows name the WARC file they came from but not the time each page was saved. We use the time the *next*
file was started. A late time can hide a page from a search; only an early one could show it too soon.
Checked against 545,450 exact times, it was early for 0.003% of pages (eval/capture_times.py).
"""

import gzip
import re
from bisect import bisect_right
from collections import deque
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import httpx
import pyarrow.parquet as pq
from huggingface_hub import HfApi, HfFileSystem

REPO = "commoncrawl/atlantic-cc-v1.0"
MIN_CHARS = 300
FILE_TIME = re.compile(r"CC-NEWS-(\d{14})-")
URL_DATE = re.compile(r"(?<!\d)(20\d\d)[/-](0[1-9]|1[0-2])[/-](0[1-9]|[12]\d|3[01])(?!\d)")


def rows(month: str, ahead: int) -> Iterator[tuple]:
    """Rows of a month, downloading up to `ahead` row groups at a time."""
    starts = file_times(month)
    if not starts:
        raise SystemExit(f"Common Crawl lists no news files for {month}")
    starts += file_times(next_month(month))[:1]
    folder = f"data-parquet/crawl=CC-NEWS-{month}"
    files = [f.path for f in HfApi().list_repo_tree(REPO, folder, repo_type="dataset")]
    # Files not named part-* hold pages the dataset's authors set aside for overlapping benchmarks.
    files = sorted(f for f in files if "/part-" in f and f.endswith(".parquet"))
    fs = HfFileSystem()

    def read(path: str, group: int) -> list[tuple]:
        with fs.open(f"datasets/{REPO}/{path}", block_size=4 << 20) as f:
            table = pq.ParquetFile(f).read_row_group(group, columns=["url", "warc_path", "text"])
        out = []
        for url, warc, text in zip(*(c.to_pylist() for c in table.columns), strict=True):
            started = FILE_TIME.search(warc or "")
            if url and text and started and len(text) >= MIN_CHARS:
                nxt = bisect_right(starts, unix(started[1]))
                if nxt < len(starts):  # without a following file there is no safe time
                    saved = starts[nxt]
                    out.append((url, text, saved, url_date(url)))
        return out

    def groups():
        for path in files:
            with fs.open(f"datasets/{REPO}/{path}") as f:
                n = pq.ParquetFile(f).metadata.num_row_groups
            yield from ((path, i) for i in range(n))

    with ThreadPoolExecutor(ahead) as pool:
        loading, todo = deque(), groups()
        while True:
            while len(loading) < ahead and (unit := next(todo, None)):
                loading.append(pool.submit(read, *unit))
            if not loading:
                return
            yield from loading.popleft().result()


def next_month(month: str) -> str:
    year, m = map(int, month.split("-"))
    return f"{year + m // 12}-{m % 12 + 1:02d}"


def file_times(month: str) -> list[int]:
    """When each of a month's WARC files was started."""
    listing = f"https://data.commoncrawl.org/crawl-data/CC-NEWS/{month.replace('-', '/')}/warc.paths.gz"
    r = httpx.get(listing, timeout=60)
    if r.status_code == 404:  # not published yet
        return []
    r.raise_for_status()
    return sorted(unix(t) for t in FILE_TIME.findall(gzip.decompress(r.content).decode()))


def unix(ts14: str) -> int:
    return int(datetime.strptime(ts14, "%Y%m%d%H%M%S").replace(tzinfo=UTC).timestamp())


def url_date(url: str) -> int | None:
    """The publication date in URLs like /2026/08/03/."""
    found = URL_DATE.search(url)
    try:
        return found and int(datetime(*map(int, found.groups()), tzinfo=UTC).timestamp())
    except ValueError:
        return None
