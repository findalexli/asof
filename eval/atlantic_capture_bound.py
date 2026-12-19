"""Is a WARC file's timestamp a safe capture time for Atlantic-CC records (which carry no per-record date)?
Joins Atlantic CC-NEWS rows (url, warc_path) with the same URLs' exact WARC-Date from our ccnews2024plus store
for one month, and measures record time minus file-start time, and minus the next file's start time.

    python eval/atlantic_capture_bound.py --month 2026-08 [--data DIR]
Writes eval/results/atlantic_capture_bound.json.
"""

import argparse
import gzip
import json
import os
import pathlib
import re
import sqlite3
import statistics
from datetime import UTC, datetime

import httpx
import pyarrow.parquet as pq
from huggingface_hub import HfApi, HfFileSystem

from asof.archives.base import urlkey
from asof.config import get_settings
from asof.store import ukh

ap = argparse.ArgumentParser()
ap.add_argument("--month", default="2026-08")
ap.add_argument(
    "--data", help="data dir of a store holding ccnews2024plus docs (exact WARC-Dates); default: the configured store"
)
a = ap.parse_args()
R = "commoncrawl/atlantic-cc-v1.0"
TS = re.compile(r"CC-NEWS-(\d{14})-\d+\.warc\.gz")


def ts(name):
    return int(datetime.strptime(TS.search(name).group(1), "%Y%m%d%H%M%S").replace(tzinfo=UTC).timestamp())


y, m = a.month.split("-")
paths = (
    gzip.decompress(
        httpx.get(f"https://data.commoncrawl.org/crawl-data/CC-NEWS/{y}/{m}/warc.paths.gz", timeout=60).content
    )
    .decode()
    .split()
)
starts = sorted(ts(p) for p in paths)
nxt = {s: starts[i + 1] if i + 1 < len(starts) else None for i, s in enumerate(starts)}
fs, api = HfFileSystem(), HfApi()
rows = []
for f in api.list_repo_tree(R, path_in_repo=f"data-parquet/crawl=CC-NEWS-{a.month}", repo_type="dataset"):
    if f.path.endswith(".parquet") and "/part-" in f.path:
        t = pq.read_table(fs.open(f"datasets/{R}/{f.path}"), columns=["url", "warc_path"])
        rows += list(zip(t.column("url").to_pylist(), t.column("warc_path").to_pylist()))
db = sqlite3.connect(
    f"file:{os.path.expanduser(a.data) + '/asof.db' if a.data else get_settings().db_path}?mode=ro", uri=True
)
d_start, d_next, n_join = [], [], 0
for i in range(0, len(rows), 900):
    chunk = rows[i : i + 900]
    by = {}
    for u, w in chunk:
        by.setdefault(ukh(urlkey(u)), []).append((u, w))
    q = "SELECT ukh, url, capture_ts FROM docs WHERE source='ccnews-hf' AND ukh IN (%s)" % ",".join("?" * len(by))
    for h, url, cts in db.execute(q, list(by)):
        for u, w in by.get(h, []):
            if urlkey(u) != urlkey(url):
                continue
            s = ts(w)
            if abs(cts - s) > 3 * 86400:  # a different capture of the same URL, not this record
                continue
            n_join += 1
            d_start.append(cts - s)
            if nxt.get(s):
                d_next.append(cts - nxt[s])
gaps = [b - a_ for a_, b in zip(starts, starts[1:])]
q = lambda xs, p: sorted(xs)[min(len(xs) - 1, int(p * len(xs)))] if xs else None  # noqa: E731
out = {
    "month": a.month,
    "atlantic_rows": len(rows),
    "joined_with_exact_time": n_join,
    "warc_files": len(starts),
    "file_gap_s": {"median": statistics.median(gaps), "max": max(gaps)},
    "record_minus_file_start_s": {
        "min": min(d_start),
        "p50": q(d_start, 0.5),
        "p99": q(d_start, 0.99),
        "max": max(d_start),
    },
    "record_minus_next_file_start_s": {
        "p50": q(d_next, 0.5),
        "p99": q(d_next, 0.99),
        "max": max(d_next),
        "share_after_next_start": round(sum(x > 0 for x in d_next) / len(d_next), 5),
    },
}
(pathlib.Path(__file__).with_name("results") / "atlantic_capture_bound.json").write_text(json.dumps(out, indent=1))
print(json.dumps(out, indent=1))
