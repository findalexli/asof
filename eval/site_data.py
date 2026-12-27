"""Collect what the project page shows into docs/data.json: titles, URLs, times and measured results.

    python eval/site_data.py data/corpus --api http://localhost:8080

The page's searches run here against the corpus. The example question also runs through the API, with and
without a cutoff. Everything else is read from results/.
"""

import argparse
import json
import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from asof._engine import Corpus

HERE = Path(__file__).parent
TOPICS = [  # label, query, first cutoff, last cutoff, days between cutoffs, cutoff shown first, what to try
    (
        "OpenAI’s CEO",
        "OpenAI Sam Altman",
        "2023-11-01",
        "2023-12-15",
        1,
        "2023-11-17",
        "Move the red line forward a day to see what happened to OpenAI’s CEO.",
    ),
    (
        "Russia and Ukraine",
        "Russia Ukraine invasion",
        "2022-02-01",
        "2022-03-15",
        1,
        "2022-02-22",
        "Move the red line forward three days to see the invasion begin.",
    ),
    (
        "Fed rate cut",
        "Federal Reserve rate cut",
        "2024-01-07",
        "2024-12-29",
        7,
        "2024-09-15",
        "Move the red line forward a week to see what the Fed decided.",
    ),
    (
        "COVID vaccine",
        "coronavirus vaccine",
        "2020-01-05",
        "2021-01-03",
        7,
        "2020-01-19",
        "Move the red line forward a week to see the first work on a vaccine.",
    ),
    (
        "US election 2024",
        "2024 presidential election",
        "2024-01-07",
        "2024-11-17",
        7,
        "2024-11-03",
        "Move the red line forward a week to see the first results.",
    ),
]
EXAMPLE = {
    "query": "Will Joe Biden drop out of the 2024 presidential race?",
    "decided": "2024-07-21",
    "cutoff": "2024-07-14",
}


def topic(corpus, label, query, first, last, step, start, hint) -> dict:
    runs, pages, day = [], {}, date.fromisoformat(first)
    while day <= date.fromisoformat(last):
        cutoff = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
        found = []
        for p in corpus.search(query, cutoff, 30):
            story = re.sub(r"\W", "", (p.title or "").lower())
            if story and all(story != s for _, s in found):  # one copy of a syndicated story is enough
                found.append((p.url, story))
                pages.setdefault((p.url, p.saved), {"title": p.title, "url": p.url, "saved": p.saved})
                found[-1] = ((p.url, p.saved), story)
        runs.append([cutoff, [k for k, _ in found[:8]]])
        day += timedelta(days=step)
    used = sorted({k for _, ks in runs for k in ks}, key=lambda k: (k[1], k[0]))
    place = {k: i for i, k in enumerate(used)}
    return {
        "label": label,
        "query": query,
        "start": start,
        "hint": hint,
        "pages": [pages[k] for k in used],
        "runs": [[cutoff, [place[k] for k in ks]] for cutoff, ks in runs],
    }


def months(corpus) -> dict:
    """How many pages were saved in each month, from the first month to the last."""
    saved = Counter()
    for name, pages, *_ in corpus.parts:
        saved[name[:7]] += pages
    return {"from": min(saved), "pages": [saved[m] for m in sorted(saved)]}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("corpus", type=Path)
    p.add_argument("--text", type=Path, help="where the text files are, if not next to the index")
    p.add_argument("--api", default="http://localhost:8080")
    p.add_argument("--key", default="")
    a = p.parse_args()
    corpus = Corpus(a.corpus, a.text)

    def ask(cutoff):
        body = {"query": EXAMPLE["query"], "snapshot_as_of": cutoff, "max_results": 5}
        r = httpx.post(
            f"{a.api}/v1/search",
            json=body,
            headers={"authorization": f"Bearer {a.key}"} if a.key else None,
            timeout=120,
        )
        keep = ("title", "url", "date", "capture_time")
        return [{k: x[k] for k in keep} for x in r.raise_for_status().json()["results"]]

    out = {
        "months": months(corpus),
        "topics": [topic(corpus, *t) for t in TOPICS],
        "example": EXAMPLE
        | {"asked": date.today().isoformat(), "ordinary": ask(None)}
        | {"asof": ask(f"{EXAMPLE['cutoff']}T00:00:00Z")},
        "speed": json.loads((HERE / "results/speed.json").read_text()),
        "disk": {
            "index": sum(f.stat().st_size for f in a.corpus.glob("*.index")),
            "text": sum(f.stat().st_size for f in (a.text or a.corpus).glob("*.text.zst")),
        },
    }
    target = HERE.parent / "docs/data.json"
    target.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    print(target, target.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
