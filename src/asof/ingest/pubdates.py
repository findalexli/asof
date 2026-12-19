"""Publication dates for Atlantic CC-NEWS docs by URL join with CC-NEWS derivatives that kept page metadata.

Atlantic-CC stores extracted Markdown only (no HTML, no WARC offsets), so its docs carry no publication date except
one written in the URL. Two Hugging Face CC-NEWS derivatives keep a metadata publication date per URL:
  * stanford-oval/ccnews (2016-10 .. 2024-06): parquet; only the URL and date columns are read (~37 GB, not 967 GB);
  * AbedGarra/ccnews2024plus (2024-06 .. 2026-08): gz JSONL, whole files (39.6 GB).
Validated in eval/date_join_multi.py: joins 45-53% of docs; the joined date agrees with the URL date within 1 day in
99-100% of docs that have both. Exact URL match (normalising scheme/www/slash added nothing there).

Steps (each resumable; outputs under <out>):
  fetch-stanford / fetch-abed  -> <out>/{stanford,abed}/<file>.parquet   (url, pub DATE)
  export                       -> <out>/docs/<chunk>.parquet             (id, url, capture_ts) for ccnews-atl rows
                                  without published_ts
  join                         -> <out>/matches.parquet                  (id, pub_ts): earliest joined date that is
                                  not after the doc's capture day + 1
  apply                        -> UPDATE docs SET published_ts for matches (only rows still NULL)

    python -m asof.ingest.pubdates fetch-stanford      # --out defaults to $ASOF_DATA_DIR/pubdates, --db to the store
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import io
import json
import logging
import pathlib
import sqlite3
import time

import pyarrow as pa
import pyarrow.parquet as pq

log = logging.getLogger("pubdates")
SCHEMA = pa.schema([("url", pa.string()), ("pub", pa.string())])


def _fs():
    from huggingface_hub import HfFileSystem

    return HfFileSystem()


def _write(path: pathlib.Path, urls: list, pubs: list) -> None:
    tmp = path.with_suffix(".tmp")
    pq.write_table(pa.table({"url": urls, "pub": pubs}, schema=SCHEMA), tmp, compression="zstd")
    tmp.rename(path)


def _retry(fn, *a, tries=5):
    for k in range(tries):
        try:
            return fn(*a)
        except Exception as e:  # network hiccups on the Hub
            if k == tries - 1:
                raise
            log.warning("retry %s: %s", a[:1], e)
            time.sleep(10 * (k + 1))


def fetch_stanford(out: pathlib.Path, threads: int) -> None:
    fs = _fs()
    rid = "datasets/stanford-oval/ccnews"
    files = sorted(p.split("/")[-1] for p in fs.ls(rid, detail=False) if p.endswith(".parquet"))
    d = out / "stanford"
    d.mkdir(parents=True, exist_ok=True)

    def one(f):
        dst = d / f
        if dst.exists():
            return 0
        t = pq.ParquetFile(_fs().open(f"{rid}/{f}", block_size=1 << 23)).read(
            columns=["requested_url", "responded_url", "published_date"]
        )
        urls, pubs = [], []
        for ru, rs, p in zip(*(t[c].to_pylist() for c in t.column_names)):
            if not p:
                continue
            p = str(p)[:10]
            urls.append(ru)
            pubs.append(p)
            if rs and rs != ru:
                urls.append(rs)
                pubs.append(p)
        _write(dst, urls, pubs)
        return len(urls)

    _run(files, lambda f: _retry(one, f), threads, "stanford")


def fetch_abed(out: pathlib.Path, threads: int) -> None:
    from huggingface_hub import HfApi

    rid = "AbedGarra/ccnews2024plus"
    files = sorted(s.rfilename for s in HfApi().dataset_info(rid).siblings if s.rfilename.endswith(".jsonl.gz"))
    d = out / "abed"
    d.mkdir(parents=True, exist_ok=True)

    def one(f):
        dst = d / (f.replace("/", "_").replace(".jsonl.gz", ".parquet"))
        if dst.exists():
            return 0
        with _fs().open(f"datasets/{rid}/{f}", "rb", block_size=1 << 23) as fh:
            raw = fh.read()
        urls, pubs = [], []
        for line in gzip.open(io.BytesIO(raw)):
            try:
                m = json.loads(line).get("metadata") or {}
            except json.JSONDecodeError:
                continue
            if isinstance(m, dict) and m.get("url") and m.get("date"):
                urls.append(m["url"])
                pubs.append(str(m["date"])[:10])
        _write(dst, urls, pubs)
        return len(urls)

    _run(files, lambda f: _retry(one, f), threads, "abed")


def _run(files, fn, threads, name):
    t0, done, rows = time.time(), 0, 0
    with cf.ThreadPoolExecutor(threads) as ex:
        for r in ex.map(fn, files):
            done += 1
            rows += r
            if done % 20 == 0 or done == len(files):
                log.info("%s %d/%d files, %d new urls, %.0f s", name, done, len(files), rows, time.time() - t0)


def export(out: pathlib.Path, db: str, chunk: int = 5_000_000) -> None:
    d = out / "docs"
    d.mkdir(parents=True, exist_ok=True)
    if (d / "_done").exists():
        return
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    cur = c.execute("SELECT id, url, capture_ts FROM docs WHERE source='ccnews-atl' AND published_ts IS NULL")
    k = n = 0
    schema = pa.schema([("id", pa.int64()), ("url", pa.string()), ("capture_ts", pa.int64())])
    while True:
        rows = cur.fetchmany(chunk)
        if not rows:
            break
        ids, urls, caps = zip(*rows)
        pq.write_table(
            pa.table({"id": ids, "url": urls, "capture_ts": caps}, schema=schema),
            d / f"{k:04d}.parquet",
            compression="zstd",
        )
        k += 1
        n += len(rows)
        log.info("export %d rows", n)
    (d / "_done").write_text(str(n))


def join(out: pathlib.Path, mem: str, threads: int) -> None:
    import duckdb

    con = duckdb.connect(str(out / "join.duckdb"))
    con.execute(
        f"SET memory_limit='{mem}'; SET threads={threads}; SET temp_directory='{out / 'tmp'}'; "
        "SET preserve_insertion_order=false"
    )
    src = f"read_parquet(['{out}/stanford/*.parquet', '{out}/abed/*.parquet'])"
    con.execute(f"""
        COPY (
          SELECT d.id, CAST(epoch(MIN(TRY_CAST(s.pub AS DATE))) AS BIGINT) AS pub_ts
          FROM read_parquet('{out}/docs/*.parquet') d
          JOIN {src} s ON s.url = d.url
          WHERE TRY_CAST(s.pub AS DATE) IS NOT NULL
            AND TRY_CAST(s.pub AS DATE) >= DATE '1990-01-01'
            AND epoch(TRY_CAST(s.pub AS DATE)) <= d.capture_ts + 86400
          GROUP BY d.id
        ) TO '{out}/matches.parquet' (FORMAT parquet, COMPRESSION zstd)""")
    n = con.execute(f"SELECT count(*) FROM read_parquet('{out}/matches.parquet')").fetchone()[0]
    log.info("matches %d", n)


def apply(out: pathlib.Path, db: str, batch: int = 200_000) -> None:
    # Updates in id order touch the docs B-tree sequentially (random order ran at ~2.5k rows/s on the VHDX).
    srt = out / "matches_sorted.parquet"
    if not srt.exists():
        import duckdb

        duckdb.connect().execute(
            f"COPY (SELECT * FROM read_parquet('{out / 'matches.parquet'}') ORDER BY id) "
            f"TO '{srt}.tmp' (FORMAT parquet, COMPRESSION zstd)"
        )
        pathlib.Path(f"{srt}.tmp").rename(srt)
    pf = pq.ParquetFile(srt)
    c = sqlite3.connect(db, timeout=600)
    c.execute("PRAGMA busy_timeout=600000")
    n = 0
    for b in pf.iter_batches(batch_size=batch, columns=["id", "pub_ts"]):
        rows = list(zip(b.column("pub_ts").to_pylist(), b.column("id").to_pylist()))
        with c:
            c.executemany("UPDATE docs SET published_ts=? WHERE id=? AND published_ts IS NULL", rows)
        n += len(rows)
        log.info("applied %d", n)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["fetch-stanford", "fetch-abed", "export", "join", "apply"])
    ap.add_argument("--out", help="work dir (default: $ASOF_DATA_DIR/pubdates)")
    ap.add_argument("--db", help="store database (default: the configured store)")
    ap.add_argument("--threads", type=int, default=12)
    ap.add_argument("--mem", default="20GB")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    from ..config import get_settings

    s = get_settings()
    out = pathlib.Path(a.out) if a.out else s.data_dir / "pubdates"
    a.db = a.db or str(s.db_path)
    out.mkdir(parents=True, exist_ok=True)
    {
        "fetch-stanford": lambda: fetch_stanford(out, a.threads),
        "fetch-abed": lambda: fetch_abed(out, a.threads),
        "export": lambda: export(out, a.db),
        "join": lambda: join(out, a.mem, a.threads),
        "apply": lambda: apply(out, a.db),
    }[a.step]()


if __name__ == "__main__":
    main()
