"""AbedGarra/ccnews2024plus: recent CC-NEWS months as gzipped JSON lines, with exact save times."""

import gzip
import json
from collections.abc import Iterator
from datetime import UTC, datetime

from huggingface_hub import HfApi, HfFileSystem

REPO = "AbedGarra/ccnews2024plus"
MIN_CHARS = 300


def files(month: str = "") -> list[str]:
    names = [f.rfilename for f in HfApi().dataset_info(REPO).siblings]
    return sorted(n for n in names if n.startswith(month.replace("-", "_")) and n.endswith(".jsonl.gz"))


def records(name: str) -> Iterator[dict]:
    with HfFileSystem().open(f"datasets/{REPO}/{name}", "rb", block_size=16 << 20) as f:
        for line in gzip.open(f):
            yield json.loads(line)


def rows(month: str, ahead: int) -> Iterator[tuple]:
    for name in files(month):
        for record in records(name):
            text, m = record.get("text") or "", record.get("metadata") or {}
            url, saved = m.get("url"), unix(m.get("warc_date"))
            if url and saved and m.get("language") == "en" and len(text) >= MIN_CHARS:
                title = m.get("title")
                text = f"# {title}\n\n{text}" if title else text
                yield url, text, saved, unix(m.get("date"))


def unix(value: str | None) -> int | None:
    try:
        t = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return int((t if t.tzinfo else t.replace(tzinfo=UTC)).timestamp())
