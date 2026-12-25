import argparse
import asyncio
import json
import logging

from . import _engine
from .config import Settings


def main() -> None:
    p = argparse.ArgumentParser("asof", description="Search and read the web as it was at a past instant.")
    commands = p.add_subparsers(dest="command", required=True)

    c = commands.add_parser("ingest", help="add months of news to the corpus")
    c.add_argument("months", help="2024-01, or a range such as 2016-08:2026-10")
    c.add_argument(
        "--from", dest="dataset", choices=["atlantic-cc", "ccnews2024plus", "cc-news"], default="atlantic-cc"
    )
    c.add_argument("--every", type=int, default=1, help="cc-news only: read one in this many files")
    c.add_argument("--since", default="", help="cc-news only: leave out what was saved before this day")
    c.add_argument("--replace", action="store_true", help="build months again that are already there")
    c.add_argument("--limit", type=int, help="only a sample: stop each month after this many pages")
    c.add_argument(
        "--level", type=int, default=12, help="zstd level; 19 takes 10 times as long and saves 6%% of disk"
    )

    commands.add_parser("dates", help="build the table of publication dates that ingest uses")
    commands.add_parser("seal", help="finish a corpus after parts were added or removed by hand")

    c = commands.add_parser("serve", help="run the HTTP API")
    c.add_argument("--host", default="127.0.0.1")
    c.add_argument("--port", type=int, default=8080)

    for name, what in (("search", "query"), ("fetch", "url")):
        c = commands.add_parser(name)
        c.add_argument(what)
        c.add_argument("--as-of", help="RFC 3339 time, e.g. 2024-09-11T00:00:00Z")

    a = p.parse_args()
    logging.basicConfig(format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("asof").setLevel(logging.INFO)
    settings = Settings()

    if a.command == "ingest":
        from .ingest import ingest

        ingest(settings, a.months, a.dataset, a.limit, a.level, a.every, a.since, a.replace)
    elif a.command == "dates":
        from .ingest.dates import build

        build(settings.data_dir / "dates")
    elif a.command == "seal":
        print(_engine.seal(settings.corpus_dir, settings.text_dir), "copies replaced by a newer one")
    elif a.command == "serve":
        serve(settings, a.host, a.port)
    else:
        asyncio.run(ask(settings, a))


def serve(settings: Settings, host: str, port: int) -> None:
    import faulthandler
    import signal

    import uvicorn

    from .api import create_app

    faulthandler.register(signal.SIGUSR1, all_threads=True)  # kill -USR1 prints every thread's stack
    uvicorn.run(create_app(settings), host=host, port=port)


async def ask(settings: Settings, a) -> None:
    from .api import NO_CORPUS, Services
    from .search import as_result
    from .times import parse_cutoff

    now = parse_cutoff(a.as_of)
    cutoff = now if a.as_of else None
    async with Services(settings).running() as services:
        if a.command == "fetch":
            out = (await services.fetcher.fetch(a.url, cutoff)).as_dict()
        elif not services.corpus:
            raise SystemExit(NO_CORPUS)
        else:
            hits = await services.search.search(a.query, now)
            out = [as_result(h, now, 300, 0) for h in hits]
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
