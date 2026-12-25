"""Build the corpus from public datasets of Common Crawl's news crawl, one part per month."""

import logging
import re
import time
from collections.abc import Iterator
from pathlib import Path

from .._engine import PartWriter, seal
from .dates import Dates

log = logging.getLogger(__name__)
BATCH = 20_000

Row = tuple[str, str, int, int | None]  # url, Markdown text, saved, published


def ingest(
    settings,
    months: str,
    dataset: str,
    limit: int | None,
    level: int,
    every: int = 1,
    since: str = "",
    replace: bool = False,
) -> None:
    from . import atlantic, ccnews, ccnews2024plus

    read, suffix = {
        "atlantic-cc": (atlantic.rows, ""),
        "ccnews2024plus": (ccnews2024plus.rows, "-ccnews2024plus"),
        "cc-news": (
            lambda month, ahead: ccnews.rows(month, settings.data_dir / "ccnews", every, since),
            "-cc-news",
        ),
    }[dataset]
    corpus, text = settings.corpus_dir, settings.text_dir
    dates = Dates(settings.data_dir / "dates")
    for month in months_in(months):
        name = month + suffix
        if (corpus / f"{name}.index").exists():
            if not replace:
                log.info("%s: already there", name)
                continue
            remove(corpus, text, name)
        start = time.monotonic()
        # A sample goes by another name, so that it is not taken for the whole month later.
        sample = f"{name}-sample"
        writer = PartWriter(corpus, sample if limit else name, dataset, text, level)
        for batch in batches(read(month, ahead=2 if limit else 8), limit):
            writer.add(dates.fill(batch))
        pages = writer.finish()
        log.info("%s: %s pages in %.0f s", name, f"{pages:,}", time.monotonic() - start)
        if not limit:
            remove(corpus, text, sample)
    log.info("%s copies replaced by a newer one", f"{seal(corpus, text):,}")


def remove(corpus: Path, text: Path | None, name: str) -> None:
    (corpus / f"{name}.index").unlink(missing_ok=True)
    ((text or corpus) / f"{name}.text.zst").unlink(missing_ok=True)


def batches(rows: Iterator[Row], limit: int | None) -> Iterator[list[Row]]:
    batch, total = [], 0
    for row in rows:
        batch.append(row)
        total += 1
        if len(batch) == BATCH or total == limit:
            yield batch
            batch = []
        if total == limit:
            return
    if batch:
        yield batch


def months_in(spec: str) -> list[str]:
    ends = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])(?::(\d{4})-(0[1-9]|1[0-2]))?", spec)
    if not ends:
        raise SystemExit(f"{spec!r} is not a month such as 2024-01 or a range such as 2016-08:2026-10")
    first = int(ends[1]) * 12 + int(ends[2]) - 1
    last = int(ends[3]) * 12 + int(ends[4]) - 1 if ends[3] else first
    if last < first:
        raise SystemExit(f"{spec!r} ends before it starts")
    return [f"{m // 12}-{m % 12 + 1:02d}" for m in range(first, last + 1)]
