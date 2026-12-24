"""Publication dates by URL.

The Atlantic text has no page metadata, so most of its pages have no publication date. Two other CC-NEWS
datasets kept the date for the same URLs. This builds one sorted table from them (6 GB for about
500 million URLs) that ingest looks dates up in. Ingest works without it; more pages are then undated.
"""

import logging
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from .._engine import url_hashes

log = logging.getLogger(__name__)
STANFORD = "datasets/stanford-oval/ccnews"
SHARDS = 256
ENTRY = np.dtype([("key", "<u8"), ("day", "<i4")])  # days since 1970


class Dates:
    def __init__(self, path: Path):
        table = path / "dates.bin"
        self.table = np.memmap(table, ENTRY, "r") if table.exists() else None

    def fill(self, rows: list[tuple]) -> list[tuple]:
        """Add the publication date to rows that have none. The writer drops dates over a day later than the
        capture."""
        missing = [i for i, r in enumerate(rows) if r[3] is None]
        if self.table is None or not missing:
            return rows
        keys = np.frombuffer(url_hashes([rows[i][0] for i in missing]), "<u8")
        at = np.searchsorted(self.table["key"], keys)
        found = self.table[np.minimum(at, len(self.table) - 1)]
        for i, hit, day in zip(missing, found["key"] == keys, found["day"].tolist(), strict=True):
            if hit:
                rows[i] = (*rows[i][:3], day * 86400)
        return rows


def build(path: Path) -> None:
    """Resumable: each source file is written once, as sorted entries, then all are merged."""
    from huggingface_hub import HfFileSystem

    from . import ccnews2024plus

    pieces = path / "pieces"
    pieces.mkdir(parents=True, exist_ok=True)
    stanford = [f for f in HfFileSystem().ls(STANFORD, detail=False) if f.endswith(".parquet")]
    jobs = [(f, stanford_dates) for f in stanford] + [
        (f, ccnews2024plus_dates) for f in ccnews2024plus.files()
    ]

    def load(job):
        name, read = job
        piece = pieces / (name.replace("/", "_") + ".npy")
        if not piece.exists():
            save(piece, entries(read(name)))
            log.info("%s", name)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(load, jobs))
    merge(sorted(pieces.glob("*.npy")), path / "dates.bin")


def stanford_dates(name: str) -> Iterator[tuple[str, str]]:
    import pyarrow.parquet as pq
    from huggingface_hub import HfFileSystem

    with HfFileSystem().open(name, block_size=8 << 20) as f:
        t = pq.ParquetFile(f).read(["requested_url", "responded_url", "published_date"])
    for asked, answered, date in zip(*(c.to_pylist() for c in t.columns), strict=True):
        yield asked, date
        if answered != asked:
            yield answered, date


def ccnews2024plus_dates(name: str) -> Iterator[tuple[str, str]]:
    from . import ccnews2024plus

    for record in ccnews2024plus.records(name):
        m = record.get("metadata") or {}
        yield m.get("url"), m.get("date")


def entries(pairs: Iterator[tuple[str | None, object]]) -> np.ndarray:
    urls, days = [], []
    for url, date in pairs:
        try:
            day = np.datetime64(str(date)[:10], "D").astype(int)
        except ValueError:
            continue
        if url and day >= 7305:  # 1990; earlier dates are mistakes
            urls.append(url)
            days.append(day)
    out = np.empty(len(urls), ENTRY)
    out["key"], out["day"] = np.frombuffer(url_hashes(urls), "<u8"), days
    return np.sort(out, order=["key", "day"])


def merge(pieces: list[Path], target: Path) -> None:
    """One sorted table with the earliest date of each URL, built a slice of the key space at a time."""
    maps = [np.load(p, mmap_mode="r") for p in pieces]
    edges = np.arange(1, SHARDS, dtype="<u8") * np.uint64(2**64 // SHARDS)
    cuts = [np.concatenate([[0], np.searchsorted(m["key"], edges), [len(m)]]) for m in maps]
    total, partial = 0, target.with_suffix(".tmp")
    with open(partial, "wb") as f:
        for i in range(SHARDS):
            part = np.concatenate([m[c[i] : c[i + 1]] for m, c in zip(maps, cuts, strict=True)])
            part.sort(order=["key", "day"])
            first = np.ones(len(part), bool)
            first[1:] = part["key"][1:] != part["key"][:-1]
            part[first].tofile(f)
            total += int(first.sum())
    partial.rename(target)
    log.info("%s URLs with a date", f"{total:,}")


def save(path: Path, table: np.ndarray) -> None:
    with open(path.with_suffix(".tmp"), "wb") as f:
        np.save(f, table)
    path.with_suffix(".tmp").rename(path)
