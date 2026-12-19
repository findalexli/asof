"""Ingest Atlantic-CC (commoncrawl/atlantic-cc-v1.0 on Hugging Face) CC-NEWS partitions, streamed: parquet row
groups are read over HTTP and written straight into packs + SQLite + the index; nothing is stored locally.

Capture time. Atlantic rows carry no per-record date, only the WARC file they came from. We use the start time of
the *next* WARC file in Common Crawl's warc.paths listing as an upper bound: measured on 2026-08 against exact
WARC-Dates (n=545,450), it is not earlier than the true capture for 99.997% of records. A later-than-true capture time can only hide a page, never leak one.

Dedup (on top of the store's (url, capture_ts, source) key):
  * same capture from another copy of Common Crawl (e.g. ccnews2024plus): skip if the URL already has a version
    within SAME_CAPTURE_S of this one (exact times and file-level bounds differ by up to a few hours);
  * unchanged recapture: skip if the text equals the URL's latest earlier version.
Resumable: every (file, row group) is recorded in ingested_files once committed.

    asof ingest-atlantic --months 2026-09,2026-10 [--workers 10]
"""

from __future__ import annotations

import gzip
import logging
import re
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime

import httpx
import zstandard

from ..archives.base import urlkey
from ..index import host_variants, url_terms
from ..store import MAX_FRAME, Store, _host, ukh
from .hfnews import text_digest

log = logging.getLogger(__name__)
REPO = "commoncrawl/atlantic-cc-v1.0"
SOURCE = "ccnews-atl"
SAME_CAPTURE_S = 6 * 3600
MIN_CHARS = 300
_FILE_TS = re.compile(r"CC-NEWS-(\d{14})-\d+\.warc\.gz")
_URL_DATE = re.compile(r"(?<!\d)(20\d\d|19\d\d)[/-](0[1-9]|1[0-2])[/-](0[1-9]|[12]\d|3[01])(?!\d)")
_W: dict = {}


def _file_ts(name: str) -> int | None:
    m = _FILE_TS.search(name or "")
    if not m:
        return None
    return int(datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=UTC).timestamp())


def capture_bounds(months: list[str], http: httpx.Client | None = None) -> dict[int, int]:
    """file start ts -> upper bound on its records' capture time (= start of the next file; the month's last file
    uses the next month's first file, or start + the largest gap seen in the month when that is not published)."""
    http = http or httpx.Client(timeout=60)

    def starts(month: str) -> list[int]:
        y, m = month.split("-")
        r = http.get(f"https://data.commoncrawl.org/crawl-data/CC-NEWS/{y}/{m}/warc.paths.gz")
        if r.status_code != 200:
            return []
        return sorted(t for t in (_file_ts(p) for p in gzip.decompress(r.content).decode().split()) if t)

    out: dict[int, int] = {}
    for month in months:
        s = starts(month)
        if not s:
            raise RuntimeError(f"no warc.paths for CC-NEWS {month}")
        y, m = map(int, month.split("-"))
        nxt = starts(f"{y + (m == 12)}-{m % 12 + 1:02d}")
        max_gap = max((b - a for a, b in zip(s, s[1:])), default=86400)
        for i, t in enumerate(s):
            out[t] = s[i + 1] if i + 1 < len(s) else (nxt[0] if nxt and nxt[0] > t else t + max_gap)
        time.sleep(0.2)  # Common Crawl asks for <= 10 req/s
    return out


def url_date(url: str, capture_ts: int) -> int | None:
    """Publication date written in the URL (/2026/08/03/ or 2026-08-03), if it is not after the capture."""
    m = _URL_DATE.search(url)
    if not m:
        return None
    try:
        t = int(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=UTC).timestamp())
    except ValueError:
        return None
    return t if t <= capture_ts else None


def _title(text: str) -> str | None:
    for line in text.splitlines()[:40]:
        if line.startswith("# "):
            return line[2:].strip()[:500] or None
    return None


def _init(dict_bytes: bytes | None, level: int, bounds: dict[int, int], body_chars: int = 20000):
    from huggingface_hub import HfFileSystem

    _W["fs"] = HfFileSystem()
    _W["c"] = zstandard.ZstdCompressor(
        level=level, dict_data=zstandard.ZstdCompressionDict(dict_bytes) if dict_bytes else None
    )
    _W["bounds"] = bounds
    _W["body_chars"] = body_chars


class Row(tuple):
    """Everything the main process needs for one record, computed in a worker (the main process is the
    single-threaded bottleneck: SQLite writes + feeding the index)."""

    __slots__ = ()
    url, cts, title, pub, digest, frame, raw, key, h, hosts, terms, body, text_len = (
        property(lambda r, i=i: r[i]) for i in range(13)
    )


def _work(unit: tuple[str, int]) -> list[Row]:
    """One parquet row group -> prepared rows. `raw` (the encoded text) is only kept for a frame too large for a
    pack ref; `body` is the indexed prefix of the text."""
    import pyarrow.parquet as pq

    path, rg = unit
    for attempt in range(5):
        try:
            with _W["fs"].open(f"datasets/{REPO}/{path}", block_size=16 << 20) as f:
                t = pq.ParquetFile(f).read_row_group(rg, columns=["url", "warc_path", "text"])
            break
        except Exception:
            if attempt == 4:
                raise
            time.sleep(5 * (attempt + 1))
    out, bc = [], _W["body_chars"]
    for url, wp, text in zip(
        t.column("url").to_pylist(), t.column("warc_path").to_pylist(), t.column("text").to_pylist()
    ):
        if not url or not text or len(text) < MIN_CHARS:
            continue
        start = _file_ts(wp)
        cts = _W["bounds"].get(start) if start else None
        if cts is None:
            continue  # unknown file: no safe capture time
        raw = text.encode()
        frame = _W["c"].compress(raw)
        k = urlkey(url)
        out.append(
            Row(
                (
                    url,
                    cts,
                    _title(text),
                    url_date(url, cts),
                    bytes.fromhex(text_digest(text)[2:]),
                    frame,
                    raw if len(frame) > MAX_FRAME else None,
                    k,
                    ukh(k),
                    host_variants(_host(url)),
                    url_terms(url),
                    text[:bc],
                    len(text),
                )
            )
        )
    return out


def units_for(months: list[str]) -> list[tuple[str, int]]:
    import pyarrow.parquet as pq
    from huggingface_hub import HfApi, HfFileSystem

    api, fs = HfApi(), HfFileSystem()
    units = []
    for month in months:
        for f in sorted(
            api.list_repo_tree(REPO, path_in_repo=f"data-parquet/crawl=CC-NEWS-{month}", repo_type="dataset"),
            key=lambda f: f.path,
        ):
            if not f.path.endswith(".parquet") or "/part-" not in f.path:
                continue  # "contaminated-*" holds benchmark-overlapping docs Atlantic set aside
            n = pq.ParquetFile(fs.open(f"datasets/{REPO}/{f.path}")).metadata.num_row_groups
            units += [(f.path, i) for i in range(n)]
    return units


def run(
    months: list[str],
    store: Store,
    index,
    workers: int = 10,
    level: int = 19,
    body_chars: int = 20000,
    train_dict: bool = True,
    window: int | None = None,
    max_units: int | None = None,
) -> dict:
    t0 = time.time()
    done = {r[0] for r in store._conn().execute("SELECT name FROM ingested_files WHERE name LIKE 'atlantic:%'")}
    units = [u for u in units_for(months) if f"atlantic:{u[0]}#rg{u[1]}" not in done][:max_units]
    stats = {
        "units": len(units),
        "rows": 0,
        "new_versions": 0,
        "same_capture": 0,
        "same_text": 0,
        "skipped_units": len(done),
    }
    if not units:
        return stats
    bounds = capture_bounds(months)
    dict_id = store.packs.current_dict_id()
    if train_dict and store._conn().execute("SELECT v FROM meta WHERE k='atlantic_dict'").fetchone() is None:
        _init(None, 1, bounds, body_chars)  # run one worker's job in-process to get a sample
        sample = [r.body.encode() for u in units[:3] for r in _work(u)][:20000]
        dict_id = store.packs.train_dict(sample)
        store._conn().execute("INSERT OR REPLACE INTO meta VALUES ('atlantic_dict', ?)", (str(dict_id),))
        log.info("trained dictionary %d on %d Atlantic texts", dict_id, len(sample))
    dict_bytes = store.packs._dict(dict_id).as_bytes() if dict_id else None
    c = store._conn()
    window = window or 2 * workers
    from functools import lru_cache

    kcache = lru_cache(maxsize=200_000)(urlkey)
    with ProcessPoolExecutor(workers, initializer=_init, initargs=(dict_bytes, level, bounds, body_chars)) as ex:
        it = iter(units)
        inflight: deque = deque()
        for u in it:
            inflight.append((u, ex.submit(_work, u)))
            if len(inflight) >= window:
                break
        since_commit = 0
        pending_ids: list[int] = []

        def commit_index():
            # Rows become indexed=1 only after the index commit that contains them (a crash in between leaves
            # them pending, and `Index.drain` re-adds them idempotently).
            if index is not None:
                index.writer.commit()
                c.execute("BEGIN IMMEDIATE")
                c.executemany("UPDATE docs SET indexed=1 WHERE id=?", [(i,) for i in pending_ids])
                c.execute("COMMIT")
            pending_ids.clear()

        while inflight:
            u, fut = inflight.popleft()
            rows = fut.result()
            nu = next(it, None)
            if nu is not None:
                inflight.append((nu, ex.submit(_work, nu)))
            stats["rows"] += len(rows)
            # Existing versions of these URLs, for both dedup rules.
            keys: dict[int, list[Row]] = {}
            for r in rows:
                keys.setdefault(r.h, []).append(r)
            have: dict[int, list[tuple[str, int, bytes]]] = {}
            kl = list(keys)
            for i in range(0, len(kl), 500):
                q = "SELECT ukh, url, capture_ts, digest FROM docs WHERE ukh IN (%s)" % ",".join(
                    "?" * len(kl[i : i + 500])
                )
                for h, url, cts, dg in c.execute(q, kl[i : i + 500]):
                    have.setdefault(h, []).append(
                        (
                            url,
                            cts,
                            dg
                            if isinstance(dg, bytes)
                            else bytes.fromhex(dg[2:])
                            if dg and dg.startswith("t:")
                            else dg,
                        )
                    )
            fresh: list[Row] = []
            for h, rs in keys.items():
                vers = have.get(h, [])
                for r in sorted(rs, key=lambda r: r.cts):
                    # Same hash almost always means same urlkey; confirm (cheap when the url string is equal).
                    mine = [(cts, dg) for url, cts, dg in vers if url == r.url or kcache(url) == r.key]
                    if any(abs(cts - r.cts) <= SAME_CAPTURE_S for cts, _ in mine):
                        stats["same_capture"] += 1
                        continue
                    earlier = [v for v in mine if v[0] <= r.cts]
                    if earlier and max(earlier, key=lambda v: v[0])[1] == r.digest:
                        stats["same_text"] += 1
                        continue
                    fresh.append(r)
                    vers.append((r.url, r.cts, r.digest))
            refs = store._put_frames([r.frame for r in fresh], [r.raw for r in fresh], dict_id)
            now = int(time.time())
            c.execute("BEGIN IMMEDIATE")
            try:
                # Single writer: assign ids up front so the batch is one executemany.
                base = (c.execute("SELECT max(id) FROM docs").fetchone()[0] or 0) + 1
                before = c.total_changes
                c.executemany(
                    "INSERT INTO docs (id,ukh,url,source,capture_ts,status,mime,digest,title,published_ts,lang,kind,"
                    "text_ref,md_ref,raw_ref,text_len,indexed,created_at) VALUES (?,?,?,?,?,200,'text/markdown',?,?,?,NULL,"
                    "'html',?,NULL,NULL,?,0,?) ON CONFLICT(ukh,capture_ts,source) DO NOTHING",
                    [
                        (base + j, r.h, r.url, SOURCE, r.cts, r.digest, r.title, r.pub, ref, r.text_len, now)
                        for j, (r, ref) in enumerate(zip(fresh, refs))
                    ],
                )
                ids = list(range(base, base + len(fresh)))
                if c.total_changes - before != len(fresh):  # a (ukh, capture_ts) conflict: keep only rows that landed
                    got = {i for (i,) in c.execute("SELECT id FROM docs WHERE id >= ?", (base,))}
                    ids = [i if i in got else None for i in ids]
                c.execute(
                    "INSERT OR REPLACE INTO ingested_files VALUES (?,?,?,?)",
                    (f"atlantic:{u[0]}#rg{u[1]}", len(rows), len(fresh), now),
                )
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise
            for i, r in zip(ids, fresh):
                if i is None:
                    continue
                stats["new_versions"] += 1
                pending_ids.append(i)
                if index is not None:
                    index.add_fields(i, r.hosts, r.title, r.body, r.terms, r.cts, r.pub, None)
            since_commit += len(fresh)
            if since_commit >= 200_000:
                commit_index()
                since_commit = 0
                log.info("%s: %s (%.0fs)", u[0].split("/")[-2], stats, time.time() - t0)
        commit_index()
    stats["seconds"] = round(time.time() - t0)
    return stats
