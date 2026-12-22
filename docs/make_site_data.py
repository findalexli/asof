"""Collect what the project site (docs/index.html) shows into docs/data.json.

Every value comes from a committed file in eval/results/. Run: python docs/make_site_data.py
"""

import json
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "eval/results"

# Perplexity Time Machine launch post (2026-11-25), lowest and highest of its query sets.
REPORTED = {"pages": [0.21, 0.44], "queries": [2.0, 3.8]}
TOPICS = {  # label: cutoff shown first
    "OpenAI's CEO": "2023-11-17",
    "Russia and Ukraine": "2022-02-22",
    "Fed rate cut": "2024-09-15",
    "COVID vaccine": "2020-01-19",
    "US election 2024": "2024-11-03",
}
LEAKS = {
    "markets_index": "polymarket_index_asof_n100_s1_full_norerank.json",
    "markets_hybrid": "polymarket_hybrid_asof_n100_s1_full.json",
    "headlines_hybrid": "news_hybrid_asof_n100_s1_full.json",
    "markets_hybrid_no_cutoff": "polymarket_hybrid_control_n30_s1_full.json",
}


def load(name):
    return json.loads((RES / name).read_text())


def unix(t):
    return int(datetime.fromisoformat(t).timestamp())


def scrub():
    """Results at many cutoffs (eval/scrub_grid.py), pages deduplicated; repeated titles in one run kept once."""
    pages, idx, queries = [], {}, {}
    for line in (RES / "scrub_grid.jsonl").read_text().splitlines():
        r = json.loads(line)
        ids, seen = [], set()
        for p in r["results"]:
            key = re.sub(r"\W", "", (p["title"] or "").lower())
            if key in seen:
                continue
            seen.add(key)
            if p["url"] not in idx:
                idx[p["url"]] = len(pages)
                pages.append({k: p[k] for k in ("title", "url", "capture_time", "date", "archive")})
            ids.append(idx[p["url"]])
        q = queries.setdefault(r["q"], {"q": r["q"], "label": r["label"], "runs": []})
        q["runs"].append({"cutoff": r["cutoff"], "ids": ids})
    for q in queries.values():
        q["runs"].sort(key=lambda x: x["cutoff"])
    return {"pages": pages, "queries": list(queries.values())}


def topic(label, start, pages, query):
    ids = sorted({i for r in query["runs"] for i in r["ids"]}, key=lambda i: pages[i]["capture_time"])
    place = {i: n for n, i in enumerate(ids)}
    return {
        "label": label.replace("'", "\u2019"),
        "query": query["q"],
        "start": start,
        "pages": [
            {"title": pages[i]["title"], "url": pages[i]["url"], "saved": unix(pages[i]["capture_time"])} for i in ids
        ],
        "runs": [[unix(r["cutoff"]), [place[i] for i in r["ids"]]] for r in query["runs"]],
    }


def leaks(name):
    m = load(name)["metrics"]

    def share(key, of):
        return {"percent": m[key], "interval": m[key + "_ci95"], "of": m[of]}

    return {
        "pages_with_leak": share("pct_pages_flagged", "pages"),
        "queries_with_leak": share("pct_queries_with_flag", "queries"),
    }


def main():
    saved = scrub()
    queries = {q["label"]: q for q in saved["queries"]}
    market = {bool(r["cutoff"]): r for r in load("blog_examples.json")["market"]}
    keep = ("title", "url", "date", "capture_time", "verified")
    months = {}
    for row in load("corpus_months.json"):
        months[row["month"]] = months.get(row["month"], 0) + row["docs"]
    out = {
        "topics": [topic(label, start, saved["pages"], queries[label]) for label, start in TOPICS.items()],
        "fed": {
            "query": market[True]["query"],
            "decided": "2024-09-18",
            "asked": "2026-12-08",
            "ordinary": [{k: r[k] for k in keep} for r in market[False]["results"]],
            "asof": [{k: r[k] for k in keep} for r in market[True]["results"]],
        },
        "leaks": {name: leaks(f) for name, f in LEAKS.items()} | {"reported": REPORTED},
        "months": sorted(months.items()),
    }
    (ROOT / "docs/data.json").write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
