"""Build the bundled sparse page-key indexes (src/asof/archives/cc_sparse/<crawl>.json.gz) for every
Common Crawl crawl. Downloads each cluster.idx (~100 MB) once into --cache (kept for reuse)."""

import argparse
import gzip
import json
import sys
from pathlib import Path

import httpx

from asof.archives.commoncrawl import DATA, build_sparse

ap = argparse.ArgumentParser()
ap.add_argument("--cache", default="data/cc", help="where to keep the downloaded cluster.idx files")
a = ap.parse_args()
out = Path(__file__).parent.parent / "src/asof/archives/cc_sparse"
out.mkdir(exist_ok=True)
crawls = [
    c["id"] for c in json.loads((Path(__file__).parent.parent / "src/asof/archives/cc_collinfo.json").read_text())
]
for cid in crawls:
    dst = out / f"{cid}.json.gz"
    if dst.exists():
        continue
    idx = Path(a.cache) / cid / "cluster.idx"
    if not idx.exists():
        idx.parent.mkdir(parents=True, exist_ok=True)
        with httpx.stream("GET", f"{DATA}/cc-index/collections/{cid}/indexes/cluster.idx", timeout=600) as r:
            if r.status_code != 200:
                print(cid, "HTTP", r.status_code, file=sys.stderr)
                continue
            with open(str(idx) + ".tmp", "wb") as f:
                for ch in r.iter_bytes(1 << 20):
                    f.write(ch)
        Path(str(idx) + ".tmp").rename(idx)
    keys = build_sparse(idx)
    dst.write_bytes(gzip.compress(json.dumps(keys).encode()))
    print(cid, len(keys), dst.stat().st_size, flush=True)
