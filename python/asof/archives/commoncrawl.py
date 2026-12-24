"""Common Crawl, read straight from the files its index server is built on.

A crawl's index is a sorted, block-compressed list of captures. `cluster.idx` (about 100 MB) lists the
first URL of each block. This package ships the first URL of every 64 KB page of every cluster.idx, so a
lookup takes two range requests: one page of cluster.idx, then the block it points to.

After a new crawl is published, `python -m asof.archives.commoncrawl` adds it.
"""

import asyncio
import gzip
import io
import json
import zlib
from bisect import bisect_left
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from warcio.archiveiterator import ArchiveIterator

from ..net import Http, HttpError
from ..times import from_ts14
from . import ArchiveError, Body, Capture, urlkey, usable

DATA = "https://data.commoncrawl.org"
HERE = Path(__file__).parent
PAGE = 1 << 16
CRAWLS_PER_LOOKUP = 6  # how many crawls back to look for a URL


@lru_cache
def crawls() -> list[tuple[datetime, str]]:
    """(start, id), newest first."""
    starts = json.loads((HERE / "cc_crawls.json").read_text())
    return sorted(
        ((datetime.fromisoformat(t).replace(tzinfo=UTC), c) for c, t in starts.items()), reverse=True
    )


def page_keys_file(crawl: str) -> Path:
    return HERE / "cc_page_keys" / f"{crawl}.json.gz"


@lru_cache(maxsize=16)
def page_keys(crawl: str) -> list[str]:
    return json.loads(gzip.decompress(page_keys_file(crawl).read_bytes()))


class CommonCrawl:
    name = "commoncrawl"

    def __init__(self, http: Http):
        self.http = http

    async def _range(self, path: str, start: int, length: int) -> bytes:
        headers = {"Range": f"bytes={start}-{start + length - 1}"}
        return (await self.http.get(f"{DATA}/{path}", headers=headers)).content

    async def _blocks(self, crawl: str, key: str) -> list[tuple[str, int, int]]:
        """The index blocks that can hold `key`: (file, offset, length)."""
        page = max(0, bisect_left(page_keys(crawl), key + " ") - 1)
        path = f"cc-index/collections/{crawl}/indexes/cluster.idx"
        lines = (await self._range(path, page * PAGE, 2 * PAGE)).decode(errors="replace").split("\n")
        rows = [x.split("\t") for x in lines[page > 0 : -1]]  # the first and last lines may be cut off
        first = max(0, bisect_left(rows, key + " ", key=lambda r: r[0]) - 1)
        rows = [r for i, r in enumerate(rows[first : first + 4]) if i == 0 or r[0].startswith(key + " ")]
        return [(r[1], int(r[2]), int(r[3])) for r in rows]

    async def _captures(self, crawl: str, key: str) -> list[Capture]:
        found = []
        for shard, offset, length in await self._blocks(crawl, key):
            block = await self._range(f"cc-index/collections/{crawl}/indexes/{shard}", offset, length)
            for line in zlib.decompress(block, 16 + zlib.MAX_WBITS).decode(errors="replace").splitlines():
                if line.startswith(key + " "):
                    _, ts, record = line.split(" ", 2)
                    r = json.loads(record)
                    at = (r["filename"], int(r["offset"]), int(r["length"]))
                    status = int(r["status"]) if r.get("status", "").isdigit() else 0
                    found.append(Capture(self.name, r["url"], from_ts14(ts), status, r.get("redirect"), at))
        return found

    async def latest(self, url: str, cutoff: datetime, ok_only: bool = False) -> Capture | None:
        key = urlkey(url)
        ids = [c for start, c in crawls() if start <= cutoff][:CRAWLS_PER_LOOKUP]
        for i in range(0, len(ids), 3):  # a few at a time: asking for everything at once gets blocked
            try:
                found = await asyncio.gather(*(self._captures(c, key) for c in ids[i : i + 3]))
            except (HttpError, ValueError, KeyError) as e:
                raise ArchiveError(f"commoncrawl: {e}") from e
            fits = [c for cs in found for c in cs if c.time <= cutoff and usable(c.status, ok_only)]
            if fits:
                return max(fits, key=lambda c: c.time)
        return None

    async def read(self, capture: Capture) -> Body:
        try:
            data = await self._range(*capture.at)
        except HttpError as e:
            raise ArchiveError(f"commoncrawl: {e}") from e
        for record in ArchiveIterator(io.BytesIO(data)):
            if record.rec_type == "response":
                kind = record.http_headers.get_header("content-type") or ""
                return Body(record.content_stream().read(), kind)
        raise ArchiveError("commoncrawl: no response in the archived record")


def add_new_crawls() -> None:
    import httpx

    listed = httpx.get("https://index.commoncrawl.org/collinfo.json", timeout=60).json()
    starts = {c["id"]: c["from"] for c in listed}
    for crawl in (c for c in starts if not page_keys_file(c).exists()):
        idx = httpx.get(f"{DATA}/cc-index/collections/{crawl}/indexes/cluster.idx", timeout=600).content
        keys = [idx[: idx.find(b"\t")].decode()]
        for start in range(PAGE, len(idx), PAGE):
            line = idx.find(b"\n", start) + 1
            keys.append(idx[line : idx.find(b"\t", line)].decode(errors="replace") or keys[-1])
        page_keys_file(crawl).write_bytes(gzip.compress(json.dumps(keys).encode()))
        print(crawl, len(keys))
    (HERE / "cc_crawls.json").write_text(json.dumps(starts, indent=0))


if __name__ == "__main__":
    add_new_crawls()
