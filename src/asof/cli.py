from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser("asof", description="Point-in-time web search and fetch engine")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("serve", help="run the HTTP API")
    sp.add_argument("--host", default="0.0.0.0")
    sp.add_argument("--port", type=int, default=8080)
    sp.add_argument("--workers", type=int, default=1)
    sp.add_argument("--no-indexer", action="store_true", help="read-only index (run `asof indexer` separately)")

    sub.add_parser("indexer", help="run the index writer loop (one per deployment)")

    sf = sub.add_parser("fetch", help="fetch URLs as of a time")
    sf.add_argument("urls", nargs="+")
    sf.add_argument("--as-of", required=True)
    sf.add_argument("--format", default="markdown")

    ss = sub.add_parser("search", help="search as of a time")
    ss.add_argument("query")
    ss.add_argument("--as-of")
    ss.add_argument("--mode", default="hybrid")
    ss.add_argument("-n", type=int, default=10)

    sr = sub.add_parser("recorder", help="capture pages ourselves going forward (seeds + GDELT news feed)")
    sr.add_argument("--seeds", default=None, help="file with one URL per line, re-captured every --interval min")
    sr.add_argument("--interval", type=int, default=60)
    sr.add_argument("--no-gdelt", action="store_true")
    sr.add_argument("--concurrency", type=int, default=32)

    sc = sub.add_parser("cc-prefetch", help="download Common Crawl cluster indexes for recent crawls")
    sc.add_argument("--crawls", type=int, default=12)

    si = sub.add_parser("ingest-ccnews", help="ingest Common Crawl News WARCs into the index")
    si.add_argument("--month", required=True, help="YYYY/MM")
    si.add_argument("--files", type=int, default=1, help="number of WARC files (~1 GB each)")
    si.add_argument("--skip", type=int, default=0)
    si.add_argument("--stride", type=int, default=1, help="take every Nth WARC (spread coverage over the month)")
    si.add_argument("--workers", type=int, default=8)
    si.add_argument("--langs", default="en", help="comma-separated languages to keep ('' = all)")

    sh = sub.add_parser("ingest-hfnews", help="ingest CC-NEWS text hosted on Hugging Face (ccnews2024plus layout)")
    sh.add_argument("--root", required=True, help="local folder with YYYY_MM/*.jsonl.gz (from `hf download`)")
    sh.add_argument("--months", required=True, help="comma-separated YYYY_MM")
    sh.add_argument("--langs", default="en")

    sa = sub.add_parser("ingest-atlantic", help="stream Atlantic-CC CC-NEWS months from Hugging Face into the store")
    sa.add_argument("--months", required=True, help="comma-separated YYYY-MM, or a range YYYY-MM:YYYY-MM")
    sa.add_argument("--workers", type=int, default=10)
    sa.add_argument("--max-units", type=int, help="stop after this many parquet row groups (smoke tests)")
    sa.add_argument(
        "--level",
        type=int,
        default=12,
        help="zstd level (12 is ~3.4x faster than 19 for ~3.5%% more text bytes, measured on CC-NEWS text)",
    )

    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if a.cmd == "serve":
        import faulthandler
        import signal

        import uvicorn

        faulthandler.register(signal.SIGUSR1, all_threads=True)  # `kill -USR1 <pid>` dumps every thread's stack

        from .api import create_app

        if a.workers > 1 and not a.no_indexer:
            sys.exit("multiple workers require --no-indexer plus a separate `asof indexer` process")
        uvicorn.run(
            create_app(run_indexer=not a.no_indexer),
            host=a.host,
            port=a.port,
            workers=1,
            proxy_headers=True,
            log_level="info",
        )
    elif a.cmd == "indexer":
        asyncio.run(_indexer())
    elif a.cmd == "fetch":
        asyncio.run(_fetch(a.urls, a.as_of, a.format))
    elif a.cmd == "search":
        asyncio.run(_search(a.query, a.as_of, a.mode, a.n))
    elif a.cmd == "recorder":
        asyncio.run(_recorder(a))
    elif a.cmd == "cc-prefetch":
        asyncio.run(_prefetch(a.crawls))
    elif a.cmd == "ingest-hfnews":
        from .config import get_settings
        from .index import Index
        from .ingest.hfnews import run as run_hf
        from .store import Store

        s = get_settings()
        st = Store(s.db_path, s.blobs)
        print(
            run_hf(
                a.root,
                a.months.split(","),
                st,
                Index(s.index_path, writable=True),
                {x for x in a.langs.split(",") if x},
                s.index_body_chars,
            )
        )
    elif a.cmd == "ingest-atlantic":
        from .config import get_settings
        from .index import Index
        from .ingest.atlantic import run as run_atl
        from .store import Store

        months = a.months.split(",")
        if len(months) == 1 and ":" in months[0]:
            lo, hi = months[0].split(":")
            y, m = map(int, lo.split("-"))
            months = []
            while f"{y}-{m:02d}" <= hi:
                months.append(f"{y}-{m:02d}")
                y, m = y + (m == 12), m % 12 + 1
        s = get_settings()
        print(
            run_atl(
                months,
                Store(s.db_path, s.blobs),
                Index(s.index_path, writable=True),
                a.workers,
                level=a.level,
                body_chars=s.index_body_chars,
                max_units=a.max_units,
            )
        )
    elif a.cmd == "ingest-ccnews":
        from .ingest.ccnews import run

        for month in a.month.split(","):
            run(month, a.files, a.skip, a.workers, [x for x in a.langs.split(",") if x], a.stride)


async def _components(writable: bool = False):
    from .config import get_settings
    from .discovery import Discovery
    from .fetcher import Fetcher, make_http
    from .index import Index
    from .search import SearchService
    from .store import Store

    s = get_settings()
    http = make_http(s)
    store = Store(s.db_path, s.blobs)
    index = Index(s.index_path, writable=writable)
    fetcher = Fetcher(s, http, store)
    disc = Discovery(
        s.discovery, http, s.searxng_url, s.firecrawl_url, s.firecrawl_api_key, s.brave_api_key, s.keenable_api_key
    )
    return s, http, store, index, fetcher, SearchService(s, store, index, fetcher, disc)


async def _indexer():
    s, http, store, index, *_ = await _components(writable=True)
    log = logging.getLogger("asof.indexer")
    while True:
        n = await asyncio.to_thread(index.drain, store, s.index_body_chars)
        if n:
            log.info("indexed %d docs (total %d)", n, index.num_docs())
        await asyncio.sleep(3)


async def _recorder(a):
    from pathlib import Path

    from .recorder import Recorder

    s, http, store, *_ = await _components()
    rec = Recorder(s, http, store, Path(a.seeds) if a.seeds else None, not a.no_gdelt, a.concurrency, a.interval)
    await rec.run()


async def _fetch(urls, as_of, fmt):
    from .timeutil import parse_cutoff

    s, http, store, index, fetcher, _ = await _components()
    cutoff = parse_cutoff(as_of)
    for u in urls:
        r = await fetcher.fetch(u, cutoff, fmt)
        d = r.as_dict()
        content = d.pop("content") or ""
        print(json.dumps(d, indent=2))
        print(content[:2000])
    await http.aclose()


async def _search(q, as_of, mode, n):
    from .timeutil import parse_cutoff

    s, http, store, index, fetcher, svc = await _components()
    res = await svc.search(q, parse_cutoff(as_of), n, mode)
    for i, r in enumerate(res["results"], 1):
        print(f"{i:2d}. [{r['capture_time']}] {r['title'][:90]}\n    {r['url']}\n    {r['snippet'][:200]!r}")
    print(f"took {res['took_ms']} ms")
    await http.aclose()


async def _prefetch(n):
    s, http, store, index, fetcher, _ = await _components()
    cc = fetcher.sources["cc"]
    for c in (await cc.crawls())[:n]:
        path = s.cc_dir / c.id / "cluster.idx"
        if not path.exists():
            await cc.download_index(c.id)
        print(c.id, "ok")
    await http.aclose()


if __name__ == "__main__":
    main()
