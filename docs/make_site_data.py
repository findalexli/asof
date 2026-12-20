"""Collect the numbers the project site (docs/index.html) shows into docs/data.json.

Every value comes from a committed file in eval/results/. Run: python docs/make_site_data.py
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "eval/results"

# Perplexity Time Machine launch post (2026-11-25), as reported on its own query sets.
PPLX = {
    "flag": {"Prediction markets": 0.44, "News": 0.21},
    "qflag": {"Prediction markets": 3.8, "News": 2.0},
    "dated": {"Prediction markets": 99.5, "News": 99.0},
}
RUNS = {
    "Prediction markets": "polymarket_index_asof_n100_s1_full_norerank.json",
    "News": "news_hybrid_asof_n100_s1_full.json",
}
CONTROL = "polymarket_hybrid_control_n30_s1_full.json"


def load(name):
    return json.loads((RES / name).read_text())


def slim(results):
    keep = ("title", "url", "date", "capture_time", "archive", "verified")
    return [{k: r.get(k) for k in keep} for r in results]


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


def main():
    ex = load("blog_examples.json")
    redate = load("redate_pages.json")

    metrics = {}
    for name, f in RUNS.items():
        m = load(f)["metrics"]
        d = redate[f]
        metrics[name] = {
            "flag": [m["pct_pages_flagged"], *m["pct_pages_flagged_ci95"], m["pages"]],
            "qflag": [m["pct_queries_with_flag"], *m["pct_queries_with_flag_ci95"], m["queries"]],
            "dated": [d["with_date_after_pct"], *d["after_ci95"], d["pages"]],
            "dated_before": d.get("with_date_before_pct"),
        }
    c = load(CONTROL)["metrics"]
    control = {"flag": c["pct_pages_flagged"], "qflag": c["pct_queries_with_flag"], "queries": c["queries"]}

    months = {}
    for row in load("corpus_months.json"):
        months.setdefault(row["month"], {})[row["source"]] = row["docs"]

    rev = load("blog_revisions.json")
    out = {
        "market": [{"cutoff": r["cutoff"], "mode": r["mode"], "results": slim(r["results"])} for r in ex["market"]],
        "election": [{"cutoff": r["cutoff"], "mode": r["mode"], "results": slim(r["results"])} for r in ex["election"]],
        "election_query": ex["election"][0]["query"],
        "market_query": ex["market"][0]["query"],
        "fetch": [
            {k: r[k] for k in ("url", "cutoff", "status", "capture_time", "chars", "markers")}
            for r in ex["homepage"] + ex["wikipedia"]
        ],
        "revisions": {"title": rev["title"], "list": [[r["ts"], r["size"]] for r in rev["revisions"]]},
        "metrics": metrics,
        "pplx": PPLX,
        "control": control,
        "corpus": [[m, s.get("ccnews-atl", 0), s.get("ccnews-hf", 0)] for m, s in sorted(months.items())],
    }
    out["scrub"] = scrub()
    (ROOT / "docs/data.json").write_text(json.dumps(out, separators=(",", ":")))
    print("wrote docs/data.json", len(json.dumps(out)), "bytes")


if __name__ == "__main__":
    main()
