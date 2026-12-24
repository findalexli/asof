"""Collect what the project page shows into docs/data.json: titles, URLs, times and measured results.

    python eval/site_data.py data/corpus --api http://localhost:8080

The page's searches run here against the corpus. The Fed question also runs in hybrid mode through the
API, with and without a cutoff. Everything else is read from results/.
"""

import argparse
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from asof._engine import Corpus

HERE = Path(__file__).parent
TOPICS = [  # label, query, first cutoff, last cutoff, days between cutoffs, cutoff shown first
    ("OpenAI’s CEO", "OpenAI Sam Altman", "2023-11-01", "2023-12-15", 1, "2023-11-17"),
    ("Russia and Ukraine", "Russia Ukraine invasion", "2022-02-01", "2022-03-15", 1, "2022-02-22"),
    ("Fed rate cut", "Federal Reserve rate cut", "2024-01-07", "2024-12-29", 7, "2024-09-15"),
    ("COVID vaccine", "coronavirus vaccine", "2020-01-05", "2021-01-03", 7, "2020-01-19"),
    ("US election 2024", "2024 presidential election", "2024-01-07", "2024-11-17", 7, "2024-11-03"),
]
FED = {"query": "Will the Federal Reserve cut interest rates in September 2024?", "decided": "2024-09-18"}


def topic(corpus, label, query, first, last, step, start) -> dict:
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
    used = sorted({k for _, ks in runs for k in ks}, key=lambda k: k[1])
    place = {k: i for i, k in enumerate(used)}
    return {
        "label": label,
        "query": query,
        "start": start,
        "pages": [pages[k] for k in used],
        "runs": [[cutoff, [place[k] for k in ks]] for cutoff, ks in runs],
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("corpus", type=Path)
    p.add_argument("--text", type=Path, help="where the text files are, if not next to the index")
    p.add_argument("--api", default="http://localhost:8080")
    p.add_argument("--key", default="")
    a = p.parse_args()
    corpus = Corpus(a.corpus, a.text)

    def ask(cutoff):
        body = {"query": FED["query"], "snapshot_as_of": cutoff, "max_results": 15}
        r = httpx.post(
            f"{a.api}/v1/search",
            json=body,
            headers={"authorization": f"Bearer {a.key}"} if a.key else None,
            timeout=120,
        )
        keep = ("title", "url", "date", "capture_time", "verified")
        found = {}  # one copy of a story is enough
        for x in r.raise_for_status().json()["results"]:
            found.setdefault(re.sub(r"\W", "", x["title"].lower()), {k: x[k] for k in keep})
        return list(found.values())[:5]

    months: dict[str, int] = {}
    for name, pages, _, _ in corpus.parts:
        months[name[:7]] = months.get(name[:7], 0) + pages

    def result(name):
        return json.loads((HERE / f"results/{name}.json").read_text())

    leaks = ("markets_index", "headlines_hybrid", "markets_hybrid", "markets_hybrid_no_cutoff")
    out = {
        "topics": [topic(corpus, *t) for t in TOPICS],
        "fed": FED
        | {"asked": date.today().isoformat(), "ordinary": ask(None), "asof": ask("2024-09-11T00:00:00Z")},
        "leaks": {name: result(f"leaks_{name}")["summary"] for name in leaks},
        "speed": result("speed"),
        "disk": {
            "index": sum(f.stat().st_size for f in a.corpus.glob("*.index")),
            "text": sum(f.stat().st_size for f in (a.text or a.corpus).glob("*.text.zst")),
        },
        "months": sorted(months.items()),
    }
    target = HERE.parent / "docs/data.json"
    target.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    print(target, target.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
