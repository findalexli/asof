"""Common Crawl source, reading the published ZipNum CDX index directly from data.commoncrawl.org.

index.commoncrawl.org (the CDX server) is frequently overloaded (504s), and cdx_toolkit depends
on it, so we use the static files it is built from: per crawl, `cluster.idx` (~100 MB, one line
per 3000-line block of the sorted CDX shards) is cached locally and binary-searched; the matching
gzip block of `cdx-NNNNN.gz` is range-read; the WARC record is range-read and parsed with warcio.
"""

from __future__ import annotations

import asyncio
import bisect
import io
import json
import logging
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

from warcio.archiveiterator import ArchiveIterator

from ..http import Http, HttpError
from ..timeutil import from_ts14
from .base import ArchiveError, Capture, Snapshot, urlkey

log = logging.getLogger(__name__)
DATA = "https://data.commoncrawl.org"
COLLINFO = "https://index.commoncrawl.org/collinfo.json"


@dataclass(frozen=True)
class Crawl:
    id: str
    start: datetime
    end: datetime


class ClusterIndex:
    __slots__ = ("crawl", "keys", "files", "offsets", "lengths", "shard_names")

    def __init__(self, crawl: str, path: Path):
        self.crawl = crawl
        keys: list[str] = []
        files: list[int] = []
        offsets: list[int] = []
        lengths: list[int] = []
        names: dict[str, int] = {}
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 4:
                    continue
                keys.append(parts[0])
                files.append(names.setdefault(parts[1], len(names)))
                offsets.append(int(parts[2]))
                lengths.append(int(parts[3]))
        self.keys, self.files, self.offsets, self.lengths = keys, files, offsets, lengths
        self.shard_names = {v: k for k, v in names.items()}

    def blocks_for(self, key: str, max_blocks: int = 4) -> list[tuple[str, int, int]]:
        lo = max(0, bisect.bisect_left(self.keys, key + " ") - 1)
        hi = max(lo + 1, bisect.bisect_right(self.keys, key + " ~"))
        out = []
        for i in range(lo, min(hi, lo + max_blocks)):
            out.append((self.shard_names[self.files[i]], self.offsets[i], self.lengths[i]))
        return out


class RemoteClusterIndex:
    """Binary search over a crawl's cluster.idx *in place* on data.commoncrawl.org with HTTP Range
    reads (64 KB pages, LRU-cached), so stateless/ephemeral deployments need no local index files.
    Cold lookup: ~log2(pages) ~= 11 range reads; upper levels are shared and stay cached."""

    PAGE = 1 << 16

    def __init__(self, http: Http, crawl: str, max_pages: int = 512, sparse: list[str] | None = None):
        self.http = http
        self.crawl = crawl
        self.url = f"{DATA}/cc-index/collections/{crawl}/indexes/cluster.idx"
        self.size: int | None = None
        self.pages: OrderedDict[int, bytes] = OrderedDict()
        self.max_pages = max_pages
        # Optional precomputed first key of every page (see build_sparse): turns the search into
        # a local bisect + one or two page reads.
        self.sparse = sparse

    async def _page(self, i: int) -> bytes:
        if i in self.pages:
            self.pages.move_to_end(i)
            return self.pages[i]
        start = i * self.PAGE
        resp = await self.http.get(self.url, headers={"Range": f"bytes={start}-{start + self.PAGE - 1}"})
        if self.size is None:
            cr = resp.headers.get("content-range", "")
            self.size = int(cr.rsplit("/", 1)[-1]) if "/" in cr else len(resp.content)
        self.pages[i] = resp.content
        while len(self.pages) > self.max_pages:
            self.pages.popitem(last=False)
        return resp.content

    async def _first_key(self, i: int) -> str | None:
        data = await self._page(i)
        if i > 0:
            nl = data.find(b"\n")
            if nl < 0:
                return None
            data = data[nl + 1 :]
        end = data.find(b"\t")
        return data[:end].decode("utf-8", "replace") if end > 0 else None

    async def blocks_for(self, key: str, max_blocks: int = 4) -> list[tuple[str, int, int]]:
        target = key + " "
        if self.sparse:
            # sparse[i] = first full key in page i ("" when none); largest page with key < target
            lo = max(0, bisect.bisect_left(self.sparse, target) - 1)
            return await self._scan_from(lo, key, target, max_blocks, len(self.sparse))
        await self._page(0)
        npages = max(1, -(-self.size // self.PAGE))
        lo, hi = 0, npages - 1
        k = 8  # k-ary search: k parallel probes per round => ~log9(pages) round trips instead of log2
        while lo < hi:  # largest page whose first full line sorts before the target
            step = max(1, (hi - lo) // (k + 1))
            probes = list(range(lo + step, hi + 1, step))[:k] or [hi]
            keys = await asyncio.gather(*(self._first_key(p) for p in probes))
            new_lo, new_hi = lo, hi
            for p, fk in zip(probes, keys):
                if fk is not None and fk < target:
                    new_lo = p
                else:
                    new_hi = p - 1
                    break
            if (new_lo, new_hi) == (lo, hi):
                break
            lo, hi = new_lo, max(new_lo, new_hi)
        return await self._scan_from(lo, key, target, max_blocks, npages)

    async def _scan_from(self, lo: int, key: str, target: str, max_blocks: int, npages: int):
        buf = b""
        for p in range(max(0, lo - 0), min(npages, lo + 3)):
            buf += await self._page(p)
            if (
                buf.rfind(b"\n") > 0
                and buf[: buf.rfind(b"\n")].rsplit(b"\n", 1)[-1].split(b"\t", 1)[0].decode("utf-8", "replace")
                > key + " ~"
            ):
                break
        lines = buf.split(b"\n")
        if lo > 0:
            lines = lines[1:]  # first line of a non-zero page is partial
        lines = lines[:-1]  # last line may be partial
        keys, rows = [], []
        for ln in lines:
            parts = ln.decode("utf-8", "replace").split("\t")
            if len(parts) >= 4:
                keys.append(parts[0])
                rows.append((parts[1], int(parts[2]), int(parts[3])))
        if not keys:
            return []
        a = max(0, bisect.bisect_left(keys, target) - 1)
        b = max(a + 1, bisect.bisect_right(keys, key + " ~"))
        return rows[a : min(b, a + max_blocks)]


class CommonCrawlSource:
    name = "cc"

    def __init__(
        self, http: Http, cache_dir: Path, max_crawls: int, max_loaded: int, max_bytes: int, remote_index: bool = False
    ):
        self.http = http
        self.remote_index = remote_index
        self._remote: dict[str, RemoteClusterIndex] = {}
        self.dir = cache_dir
        self.max_crawls = max_crawls
        self.max_loaded = max_loaded
        self.max_bytes = max_bytes
        self._crawls: list[Crawl] = []
        self._crawls_at = 0.0
        self._loaded: OrderedDict[str, ClusterIndex] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}

    def handles(self, url: str) -> bool:
        return True

    # ---- crawl catalogue -------------------------------------------------------------------
    async def crawls(self) -> list[Crawl]:
        """Crawl catalogue. Never blocks on index.commoncrawl.org (often overloaded): serve the cached
        or bundled copy immediately and refresh in the background every 6 hours."""
        if not self._crawls:
            path = self.dir / "collinfo.json"
            try:
                raw = json.loads(path.read_text())
            except (FileNotFoundError, ValueError):
                raw = json.loads(resources.files("asof.archives").joinpath("cc_collinfo.json").read_text())
            self._crawls = _parse_crawls(raw)
        if time.time() - self._crawls_at > 6 * 3600 and not getattr(self, "_refreshing", False):
            self._refreshing = True
            self._crawls_at = time.time()
            asyncio.get_running_loop().create_task(self._refresh())
        return self._crawls

    async def _refresh(self) -> None:
        try:
            resp = await self.http.get(COLLINFO, retries=1)
            raw = resp.json()
            (self.dir / "collinfo.json").write_text(json.dumps(raw))
            self._crawls = _parse_crawls(raw)
        except Exception as e:
            log.info("collinfo refresh failed (%s); keeping current catalogue", e)
        finally:
            self._refreshing = False

    async def crawls_before(self, cutoff: datetime) -> list[Crawl]:
        return [c for c in await self.crawls() if c.start <= cutoff][: self.max_crawls]

    # ---- cluster index ---------------------------------------------------------------------
    async def index(self, crawl: str):
        if self.remote_index:
            if crawl not in self._remote:
                self._remote[crawl] = RemoteClusterIndex(self.http, crawl, sparse=load_sparse(crawl, self.dir))
            return self._remote[crawl]
        if crawl in self._loaded:
            self._loaded.move_to_end(crawl)
            return self._loaded[crawl]
        lock = self._locks.setdefault(crawl, asyncio.Lock())
        async with lock:
            if crawl in self._loaded:
                return self._loaded[crawl]
            path = self.dir / crawl / "cluster.idx"
            if not path.exists():
                await self.download_index(crawl)
            idx = await asyncio.to_thread(ClusterIndex, crawl, path)
            self._loaded[crawl] = idx
            while len(self._loaded) > self.max_loaded:
                self._loaded.popitem(last=False)
            return idx

    async def download_index(self, crawl: str) -> Path:
        path = self.dir / crawl / "cluster.idx"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        url = f"{DATA}/cc-index/collections/{crawl}/indexes/cluster.idx"
        log.info("downloading %s", url)
        async with self.http.client.stream("GET", url, timeout=600) as resp:
            if resp.status_code != 200:
                raise ArchiveError(f"cluster.idx for {crawl}: HTTP {resp.status_code}")
            with open(tmp, "wb") as f:
                async for chunk in resp.aiter_bytes(1 << 20):
                    f.write(chunk)
        tmp.rename(path)
        return path

    # ---- lookups -----------------------------------------------------------------------------
    async def _crawl_captures(self, crawl: str, key: str) -> list[Capture]:
        idx = await self.index(crawl)
        caps: list[Capture] = []
        blocks = idx.blocks_for(key)
        if asyncio.iscoroutine(blocks):
            blocks = await blocks
        for shard, off, length in blocks:
            url = f"{DATA}/cc-index/collections/{crawl}/indexes/{shard}"
            try:
                resp = await self.http.get(url, headers={"Range": f"bytes={off}-{off + length - 1}"})
            except HttpError as e:
                raise ArchiveError(f"cc index block: {e}") from e
            text = zlib.decompress(resp.content, 16 + zlib.MAX_WBITS).decode("utf-8", "replace")
            for line in text.splitlines():
                k, _, rest = line.partition(" ")
                if k != key:
                    continue
                ts, _, js = rest.partition(" ")
                try:
                    rec = json.loads(js)
                except json.JSONDecodeError:
                    continue
                status = int(rec["status"]) if str(rec.get("status", "")).isdigit() else None
                caps.append(
                    Capture(
                        "cc",
                        rec.get("url", ""),
                        from_ts14(ts),
                        status,
                        rec.get("mime-detected") or rec.get("mime"),
                        rec.get("digest"),
                        rec.get("redirect"),
                        locator=(rec["filename"], int(rec["offset"]), int(rec["length"]), crawl),
                    )
                )
        return caps

    async def latest(self, url: str, cutoff: datetime, ok_only: bool = False) -> Capture | None:
        key = urlkey(url)
        crawls = await self.crawls_before(cutoff)
        # Query crawls newest-first in small parallel waves; stop at the first crawl with a hit.
        wave = 4  # newest crawls first, a few at a time: going wide got us blocked by the CC CDN
        errors: list[BaseException] = []
        for i in range(0, len(crawls), wave):
            batch = crawls[i : i + wave]
            results = await asyncio.gather(*(self._crawl_captures(c.id, key) for c in batch), return_exceptions=True)
            best: Capture | None = None
            for res in results:
                if isinstance(res, BaseException):
                    log.debug("cc lookup error: %s", res)
                    errors.append(res)
                    continue
                for c in res:
                    if c.ts > cutoff or c.status is None:
                        continue
                    if not (200 <= c.status < 300 or (not ok_only and 300 <= c.status < 400)):
                        continue
                    if best is None or c.ts > best.ts:
                        best = c
            if best is not None:
                return best
        if errors:  # some crawls could not be asked: "no capture" would be a guess
            raise ArchiveError(f"common crawl lookup failed for {len(errors)} crawl(s): {errors[0]!r}"[:300])
        return None

    async def fetch(self, cap: Capture) -> Snapshot:
        filename, offset, length, _crawl = cap.locator
        try:
            resp = await self.http.get(f"{DATA}/{filename}", headers={"Range": f"bytes={offset}-{offset + length - 1}"})
        except HttpError as e:
            raise ArchiveError(f"cc warc: {e}") from e
        return await asyncio.to_thread(_parse_warc_record, cap, resp.content, self.max_bytes)


def _parse_warc_record(cap: Capture, data: bytes, max_bytes: int) -> Snapshot:
    for rec in ArchiveIterator(io.BytesIO(data)):
        if rec.rec_type != "response":
            continue
        status = int(rec.http_headers.get_statuscode() or 0) if rec.http_headers else 0
        headers = {k.lower(): v for k, v in (rec.http_headers.headers if rec.http_headers else [])}
        if 300 <= status < 400 and "location" not in headers and cap.redirect:
            headers["location"] = cap.redirect
        body = rec.content_stream().read(max_bytes)
        truncated = bool(rec.rec_headers.get_header("WARC-Truncated")) or len(body) >= max_bytes
        warc_date = rec.rec_headers.get_header("WARC-Date")
        if (
            warc_date
            and _parse_iso(warc_date) > cap.ts.replace(microsecond=0)
            and (_parse_iso(warc_date) - cap.ts).total_seconds() > 1
        ):
            raise ArchiveError(f"cc record date {warc_date} after capture {cap.ts}")
        return Snapshot(cap, status, headers, body, truncated)
    raise ArchiveError("no response record in WARC range")


def _parse_iso(s: str) -> datetime:

    s = s.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


SPARSE_PAGE = RemoteClusterIndex.PAGE


def build_sparse(cluster_idx: Path) -> list[str]:
    """First full-line key of every 64 KB page of a local cluster.idx (pages without a line start: "")."""
    data = cluster_idx.read_bytes()
    out = []
    for i in range(0, -(-len(data) // SPARSE_PAGE)):
        start = i * SPARSE_PAGE
        if i > 0:
            nl = data.find(b"\n", start, start + SPARSE_PAGE)
            if nl < 0:
                out.append("")
                continue
            start = nl + 1
        tab = data.find(b"\t", start, start + 4096)
        out.append(data[start:tab].decode("utf-8", "replace") if tab > 0 else "")
    # keep the list monotone for bisect: empty slots inherit the previous key
    for i in range(1, len(out)):
        if not out[i]:
            out[i] = out[i - 1]
    return out


def load_sparse(crawl: str, cache_dir: Path) -> list[str] | None:
    import gzip

    for p in (
        resources.files("asof.archives").joinpath(f"cc_sparse/{crawl}.json.gz"),
        cache_dir / f"{crawl}.sparse.json.gz",
    ):
        try:
            return json.loads(gzip.decompress(p.read_bytes()))
        except (FileNotFoundError, OSError, ValueError):
            continue
    return None


def _parse_crawls(raw: list[dict]) -> list[Crawl]:
    crawls = []
    for c in raw:
        try:
            crawls.append(Crawl(c["id"], _parse_iso(c["from"]), _parse_iso(c["to"])))
        except Exception:
            continue
    crawls.sort(key=lambda c: c.start, reverse=True)
    return crawls
