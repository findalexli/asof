"""Which Hugging Face CC-NEWS derivative dates the most Atlantic CC-NEWS docs? URL join, per source and union.

Sample: random stored ccnews-atl docs captured in --window. For each source, load
URL -> publication date (metadata columns only where the format allows), then report per-source join rate, union
join rate, agreement with the URL date, and coverage of union-join -> URL date -> head_date.

Sources: stanford (stanford-oval/ccnews, files picked from footer crawl_date ranges), cdl (ComplexDataLab/
cdl-data-chai-ccnews), hotchpotch_en (hotchpotch/multilingual_cc_news en), vblagoje (vblagoje/cc_news),
abed (AbedGarra/ccnews2024plus month folders, gz JSONL, whole files).

    python eval/date_join_multi.py --window 2020-08-07,2020-08-30 --sources stanford,cdl,hotchpotch_en --n 1000
Writes eval/results/date_join_multi_<window>.json.
"""

import argparse
import concurrent.futures as cf
import datetime as dt
import gzip
import io
import json
import pathlib
import random
import sqlite3

import pyarrow.parquet as pq
from huggingface_hub import HfApi, HfFileSystem

from asof.config import get_settings
from asof.guard import head_date
from asof.store import Store

ap = argparse.ArgumentParser()
ap.add_argument("--window", required=True)
ap.add_argument("--sources", required=True)
ap.add_argument("--n", type=int, default=1000)
ap.add_argument("--seed", type=int, default=0)
ap.add_argument("--db", help="store database (default: the configured store)")
ap.add_argument("--blobs", help="store blob dir (default: the configured store)")
ap.add_argument(
    "--footers",
    default=str(pathlib.Path(__file__).parent / "data" / "stanford_footers.json"),
    help="per-file [name, rows, min crawl_date, max crawl_date] of stanford-oval/ccnews; built if missing",
)
a = ap.parse_args()
R = pathlib.Path(__file__).with_name("results")
W0, W1 = (dt.datetime.fromisoformat(x).replace(tzinfo=dt.UTC) for x in a.window.split(","))
w0, w1 = int(W0.timestamp()), int(W1.timestamp())
fs, api = HfFileSystem(), HfApi()


def norm(u: str) -> str:
    u = u.strip()
    for p in ("https://", "http://"):
        if u.startswith(p):
            u = u[len(p) :]
    if u.startswith("www."):
        u = u[4:]
    return u.rstrip("/")


def pq_cols(rid, files, url_cols, date_col):
    def one(f):
        t = pq.ParquetFile(fs.open(f"datasets/{rid}/{f}", block_size=1 << 22)).read(columns=url_cols + [date_col])
        cols = [t[c].to_pylist() for c in url_cols]
        out = []
        for i, d in enumerate(t[date_col].to_pylist()):
            if d is None or d == "":
                continue
            ds = d.isoformat() if hasattr(d, "isoformat") else str(d)
            for c in cols:
                if c[i]:
                    out.append((c[i], ds[:10]))
        return out

    m = {}
    with cf.ThreadPoolExecutor(8) as ex:
        for out in ex.map(one, files):
            for u, d in out:
                m.setdefault(norm(u), d)
    return m


def stanford_footers(path: str) -> list:
    """[file, rows, min crawl_date, max crawl_date] per stanford-oval/ccnews parquet file, from footer statistics only."""
    p = pathlib.Path(path)
    if p.exists():
        return json.load(open(p))
    files = sorted(
        s.rfilename for s in api.dataset_info("stanford-oval/ccnews").siblings if s.rfilename.endswith(".parquet")
    )

    def one(f):
        md = pq.ParquetFile(fs.open(f"datasets/stanford-oval/ccnews/{f}")).metadata
        col = md.schema.names.index("crawl_date")
        st = [md.row_group(i).column(col).statistics for i in range(md.num_row_groups)]
        st = [x for x in st if x is not None and x.has_min_max]
        iso = lambda v: v.isoformat() if hasattr(v, "isoformat") else str(v)  # noqa: E731
        return [
            f,
            md.num_rows,
            iso(min(x.min for x in st)) if st else None,
            iso(max(x.max for x in st)) if st else None,
        ]

    with cf.ThreadPoolExecutor(16) as ex:
        res = list(ex.map(one, files))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(res))
    return res


def load(src):
    if src == "stanford":
        res = stanford_footers(a.footers)
        lo, hi = (W0 - dt.timedelta(days=1)).isoformat(), (W1 + dt.timedelta(days=1)).isoformat()
        files = [f for f, n, flo, fhi in res if flo and fhi[:7] == flo[:7] and flo <= hi and fhi >= lo]
        return pq_cols("stanford-oval/ccnews", files, ["requested_url", "responded_url"], "published_date"), len(files)
    if src == "cdl":
        files = [
            s.rfilename
            for s in api.dataset_info("ComplexDataLab/cdl-data-chai-ccnews").siblings
            if s.rfilename.endswith(".parquet")
        ]
        return pq_cols("ComplexDataLab/cdl-data-chai-ccnews", files, ["url"], "publishing_date"), len(files)
    if src == "hotchpotch_en":
        files = [
            s.rfilename
            for s in api.dataset_info("hotchpotch/multilingual_cc_news").siblings
            if s.rfilename.startswith("en/")
        ]
        return pq_cols("hotchpotch/multilingual_cc_news", files, ["url"], "date_publish"), len(files)
    if src == "vblagoje":
        files = [s.rfilename for s in api.dataset_info("vblagoje/cc_news").siblings if s.rfilename.endswith(".parquet")]
        return pq_cols("vblagoje/cc_news", files, ["url"], "date"), len(files)
    if src == "abed":
        months = sorted({f"{W0:%Y_%m}", f"{W1:%Y_%m}"})
        files = [
            s.rfilename
            for s in api.dataset_info("AbedGarra/ccnews2024plus").siblings
            if s.rfilename.split("/")[0] in months
        ]

        def one(f):
            out = []
            with fs.open(f"datasets/AbedGarra/ccnews2024plus/{f}", "rb", block_size=1 << 22) as fh:
                for line in gzip.open(io.BytesIO(fh.read())):
                    m = json.loads(line).get("metadata") or {}
                    if isinstance(m, dict) and m.get("url") and m.get("date"):
                        out.append((m["url"], str(m["date"])[:10]))
            return out

        m = {}
        with cf.ThreadPoolExecutor(8) as ex:
            for out in ex.map(one, files):
                for u, d in out:
                    m.setdefault(norm(u), d)
        return m, len(files)
    raise SystemExit(f"unknown source {src}")


srcs = a.sources.split(",")
maps, nfiles = {}, {}
for s in srcs:
    maps[s], nfiles[s] = load(s)
    print(s, "files", nfiles[s], "urls", len(maps[s]), flush=True)

_s = get_settings()
a.db, a.blobs = a.db or str(_s.db_path), a.blobs or str(_s.blobs)
c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
lo, hi = c.execute("SELECT min(id), max(id) FROM docs WHERE source='ccnews-atl'").fetchone()
rng = random.Random(a.seed)
picked = []
while len(picked) < a.n:
    r = c.execute(
        "SELECT id, url, capture_ts, published_ts FROM docs WHERE id=? AND source='ccnews-atl'", (rng.randint(lo, hi),)
    ).fetchone()
    if r and w0 <= r[2] < w1:
        picked.append(r)
st = Store(pathlib.Path(a.db), pathlib.Path(a.blobs))
docs = st.get_docs([p[0] for p in picked])


def day(s):
    try:
        return dt.datetime.fromisoformat(s[:10]).replace(tzinfo=dt.UTC)
    except ValueError:
        return None


per = {s: 0 for s in srcs}
union = any_date = 0
url_cmp = {s: [0, 0] for s in srcs}
for i, url, cap, pub in picked:
    k = norm(url)
    hit = None
    for s in srcs:
        d = maps[s].get(k)
        if d is None or day(d) is None:
            continue
        per[s] += 1
        hit = hit or d
        if pub is not None:
            url_cmp[s][0] += 1
            url_cmp[s][1] += abs((day(d) - dt.datetime.fromtimestamp(pub, dt.UTC)).days) <= 1
    union += hit is not None
    if hit is not None or pub is not None:
        any_date += 1
    elif i in docs and head_date(st.text(docs[i]), dt.datetime.fromtimestamp(cap, dt.UTC)):
        any_date += 1
n = len(picked)
out = {
    "args": vars(a),
    "n": n,
    "files": nfiles,
    "urls_loaded": {s: len(m) for s, m in maps.items()},
    "joined_pct": {s: round(100 * per[s] / n, 1) for s in srcs},
    "union_joined_pct": round(100 * union / n, 1),
    "any_date_pct_join_then_url_then_head": round(100 * any_date / n, 1),
    "vs_url_date_within_1d": {s: {"n": v[0], "pct": round(100 * v[1] / max(1, v[0]), 1)} for s, v in url_cmp.items()},
}
(R / f"date_join_multi_{a.window.replace(',', '_')}.json").write_text(json.dumps(out, indent=1))
print(json.dumps(out, indent=1))
