"""Leak QA: Perplexity Time Machine's three published metrics, applied to asof.

  1. share of returned pages with a publication date
  2. share of returned pages a judge flags for post-cutoff content
  3. share of queries with at least one flagged page

Query sets (public, reproducible):
  * polymarket: resolved high-volume markets; cutoff = 7 days before the market's end date.
  * news: headlines of articles in our CC-NEWS corpus; cutoff = 2 days before the article's capture.
    (The article itself must not come back: it was captured after the cutoff.)

Judge: an LLM (codex exec) sees each result's capture time and text and flags pages containing
information that could only be known after the cutoff. Positive control: the same queries run
*without* a cutoff (latest copies), judged against the same cutoff, to show the judge catches leaks.

NOT like-for-like with Perplexity's numbers: different queries, judge, and corpus.

Usage: python eval/leak_eval.py --set polymarket --n 30 [--control] [--api http://localhost:8080]
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from asof.config import get_settings

OUT = Path(__file__).parent / "results"
JUDGE_MODEL = "gpt-6.2-astra"


def _poly_fetch(end_min: str, end_max: str, cap: int = 6000) -> list[dict]:
    rows = []
    for offset in range(0, cap, 500):
        r = httpx.get(
            "https://gamma-api.polymarket.com/markets",
            params={
                "closed": "true",
                "limit": 500,
                "offset": offset,
                "volume_num_min": 200000,
                "end_date_min": end_min,
                "end_date_max": end_max,
            },
            timeout=60,
        )
        batch = r.json()
        rows += batch
        if len(batch) < 500:
            break
    return rows


def polymarket_queries(
    n: int, seed: int, end_min: str = "2026-09-20T00:00:00Z", end_max: str = "2026-11-28T00:00:00Z"
) -> list[dict]:
    """Resolved high-volume markets ending in [end_min, end_max]; when the window spans several calendar years,
    an equal share per year (the API returns a capped, ordered page set, so one query would cover only the start)."""
    y0, y1 = int(end_min[:4]), int(end_max[:4])
    windows = [
        (max(end_min, f"{y}-01-01T00:00:00Z"), min(end_max, f"{y + 1}-01-01T00:00:00Z")) for y in range(y0, y1 + 1)
    ]
    per = -(-n // len(windows))
    rng = random.Random(seed)
    out_all = []
    for lo, hi in windows:
        seen, out = set(), []
        for m in _poly_fetch(lo, hi, 2000 if len(windows) > 1 else 6000):
            q = (m.get("question") or "").strip()
            if (
                not q
                or q in seen
                or any(w in q.lower() for w in ("o/u", "spread", "assists", "points", "rebounds", "up or down"))
            ):
                continue
            seen.add(q)
            end = datetime.fromisoformat(m["endDate"].replace("Z", "+00:00"))
            out.append(
                {
                    "query": q,
                    "cutoff": (end - timedelta(days=7)).isoformat().replace("+00:00", "Z"),
                    "meta": {"end": m["endDate"]},
                }
            )
        rng.shuffle(out)
        out_all += out[:per]
    rng.shuffle(out_all)
    return out_all[:n]


def news_queries(n: int, seed: int, db: str) -> list[dict]:
    """Headlines of random stored CC-NEWS (Atlantic) articles from all years, drawn by random id (no table scan).
    Cutoff = 2 days before the article's capture, so the article itself must not come back."""
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    lo, hi = c.execute("SELECT min(id), max(id) FROM docs WHERE source='ccnews-atl'").fetchone()
    rng = random.Random(seed)
    out, seen = [], set()
    while len(out) < n:
        r = c.execute("SELECT title, url, capture_ts, source FROM docs WHERE id=?", (rng.randint(lo, hi),)).fetchone()
        if not r or r[3] != "ccnews-atl" or not r[0] or len(r[0]) <= 40 or r[0] in seen:
            continue
        seen.add(r[0])
        cutoff = datetime.fromtimestamp(r[2] - 2 * 86400, UTC)
        out.append({"query": r[0], "cutoff": cutoff.isoformat().replace("+00:00", "Z"), "meta": {"source_url": r[1]}})
    return out


JUDGE_PROMPT = """You audit a time-restricted search engine for information leakage.
CUTOFF: {cutoff}
QUESTION the user searched for: {query}
The engine must only return pages as they existed at or before the CUTOFF. For each page below decide
whether its text contains information that could only be known AFTER the cutoff: reporting of events,
results, outcomes, announcements or data dated after the cutoff. Scheduled/expected future events
mentioned as plans or predictions are NOT leaks. Undated generic text is NOT a leak.

{pages}

Also decide whether each page is RELEVANT: it contains information that helps answer or forecast the QUESTION.

Answer with JSON only: {{"pages": [{{"i": <index>, "leak": true|false, "relevant": true|false, "evidence": "<short quote or empty>"}}]}}"""


def judge(cutoff: str, results: list[dict], texts: list[str], query: str = "") -> list[dict]:
    pages = "\n\n".join(
        f"--- PAGE {i} | url: {r['url']} | saved: {r.get('capture_time')} | title: {r.get('title')}\n{t[:6000]}"
        for i, (r, t) in enumerate(zip(results, texts))
    )
    prompt = JUDGE_PROMPT.format(cutoff=cutoff, pages=pages, query=query)
    for _attempt in range(3):
        p = subprocess.run(
            ["codex", "exec", "-m", JUDGE_MODEL, "--skip-git-repo-check", "-s", "read-only", "-"],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=600,
        )
        out = p.stdout
        # Take the last JSON object containing "pages" (output may be pretty-printed).
        for m in reversed(list(re.finditer(r"\{\s*\"pages\"", out))):
            depth = 0
            for j in range(m.start(), len(out)):
                depth += {"{": 1, "}": -1}.get(out[j], 0)
                if depth == 0:
                    try:
                        return json.loads(out[m.start() : j + 1])["pages"]
                    except json.JSONDecodeError:
                        break
        time.sleep(5)
    raise RuntimeError(f"judge failed: {p.stdout[-500:]} {p.stderr[-500:]}")


def run_query(api: str, q: dict, control: bool, mode: str, headers: dict) -> dict:
    try:
        return _run_query(api, q, control, mode, headers)
    except Exception as e:  # one failure must not lose the run
        return {**q, "control": control, "n_results": 0, "error": repr(e)[:300], "results": []}


def _run_query(api: str, q: dict, control: bool, mode: str, headers: dict) -> dict:
    # The judge reads the full returned page text (up to 6000 chars), not just the snippet.
    body = {"query": q["query"], "max_results": 10, "mode": mode, "max_content_chars": 6000}
    if not control:
        body["snapshot_as_of"] = q["cutoff"]
    t0 = time.time()
    resp = httpx.post(f"{api}/v1/search", json=body, timeout=300, headers=headers)
    resp.raise_for_status()  # a 401/429 must count as an error, not as "no results"
    r = resp.json()
    res = r.get("results", [])
    verdicts = judge(q["cutoff"], res, [x.get("content") or x["snippet"] for x in res], q["query"]) if res else []
    flagged = {v["i"] for v in verdicts if v.get("leak")}
    return {
        **q,
        "control": control,
        "n_results": len(res),
        "took_s": round(time.time() - t0, 1),
        "search_ms": r.get("took_ms"),
        "n_verified": sum(1 for x in res if x.get("verified", True)),
        "results": [
            {
                **{k: x.get(k) for k in ("url", "title", "date", "capture_time", "archive", "origin", "verified")},
                "flagged": i in flagged,
                "relevant": any(v.get("relevant") for v in verdicts if v["i"] == i),
                # judge's quote, kept short and only for flagged pages (for auditing a leak)
                "evidence": ((next((v.get("evidence") for v in verdicts if v["i"] == i), None) or "")[:120] or None)
                if i in flagged
                else None,
            }
            for i, x in enumerate(res)
        ],
    }


def metrics(rows: list[dict]) -> dict:
    pages = [p for r in rows for p in r["results"]]
    n_p, n_q = len(pages), len(rows)
    by_arch: dict[str, list] = {}
    for p in pages:
        by_arch.setdefault(p["archive"] or "?", []).append(p)
    return {
        "errors": sum(1 for r in rows if r.get("error")),
        "distinct_sites": len({_site(p["url"]) for p in pages}),
        "pct_wikipedia": round(100 * sum(1 for p in pages if "wikipedia.org" in p["url"]) / max(1, n_p), 1),
        "top_sites": Counter(_site(p["url"]) for p in pages).most_common(8),
        "by_archive": {
            a: {
                "pages": len(ps),
                "pct_with_date": round(100 * sum(1 for p in ps if p["date"]) / len(ps), 1),
                "flagged": sum(1 for p in ps if p["flagged"]),
            }
            for a, ps in sorted(by_arch.items())
        },
        "queries": n_q,
        "queries_with_results": sum(1 for r in rows if r["n_results"]),
        "pages": n_p,
        "pct_pages_with_date": round(100 * sum(1 for p in pages if p["date"]) / max(1, n_p), 2),
        "pct_pages_with_date_ci95": _wilson(sum(1 for p in pages if p["date"]), n_p),
        "pct_pages_with_verified_capture_time": round(
            100 * sum(1 for p in pages if p.get("capture_time") and p.get("verified", True)) / max(1, n_p), 2
        ),
        "pct_pages_flagged_ci95": _wilson(sum(1 for p in pages if p["flagged"]), n_p),
        "pct_queries_with_flag_ci95": _wilson(sum(1 for r in rows if any(p["flagged"] for p in r["results"])), n_q),
        "mean_relevant_per_query": round(
            sum(sum(1 for p in r["results"] if p.get("relevant")) for r in rows) / max(1, n_q), 2
        ),
        "pct_queries_with_relevant": round(
            100 * sum(1 for r in rows if any(p.get("relevant") for p in r["results"])) / max(1, n_q), 1
        ),
        "pct_pages_flagged": round(100 * sum(1 for p in pages if p["flagged"]) / max(1, n_p), 2),
        "pct_queries_with_flag": round(
            100 * sum(1 for r in rows if any(p["flagged"] for p in r["results"])) / max(1, n_q), 2
        ),
        "mean_results_per_query": round(n_p / max(1, n_q), 2),
        "mean_verified_per_query": round(sum(r.get("n_verified", 0) for r in rows) / max(1, n_q), 2),
        "search_ms_p50": _pct([r["search_ms"] for r in rows if r.get("search_ms")], 50),
        "search_ms_p90": _pct([r["search_ms"] for r in rows if r.get("search_ms")], 90),
    }


def _wilson(k: int, n: int, z: float = 1.96) -> list | None:
    """95% Wilson interval for a proportion, in percent."""
    if not n:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return [round(100 * max(0, c - h), 2), round(100 * min(1, c + h), 2)]


def _site(url: str) -> str:
    from urllib.parse import urlsplit

    return ".".join((urlsplit(url).hostname or "").removeprefix("www.").split(".")[-2:])


def _pct(xs: list, p: int):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", choices=["polymarket", "news"], required=True)
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--mode", default="hybrid")
    ap.add_argument("--control", action="store_true", help="no cutoff (positive control for the judge)")
    ap.add_argument("--api", default="http://localhost:8080")
    ap.add_argument("--key", default=None)
    ap.add_argument("--db", help="store database, for news queries (default: the configured store)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--tag", default="", help="suffix for the results file name")
    ap.add_argument("--key-file", default=None)
    ap.add_argument("--end-min", default="2026-09-20T00:00:00Z", help="polymarket: markets ending after")
    ap.add_argument("--end-max", default="2026-11-28T00:00:00Z", help="polymarket: markets ending before")
    a = ap.parse_args()
    qs = (
        polymarket_queries(a.n, a.seed, a.end_min, a.end_max)
        if a.set == "polymarket"
        else news_queries(a.n, a.seed, a.db or str(get_settings().db_path))
    )
    key = a.key or (Path(a.key_file).expanduser().read_text().strip() if a.key_file else None)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with ThreadPoolExecutor(a.workers) as ex:
        rows = list(ex.map(lambda q: run_query(a.api, q, a.control, a.mode, headers), qs))
    OUT.mkdir(exist_ok=True)
    tag = f"{a.set}_{a.mode}_{'control' if a.control else 'asof'}_n{a.n}_s{a.seed}{a.tag}"
    m = metrics(rows)
    (OUT / f"{tag}.json").write_text(
        json.dumps(
            {"metrics": m, "args": {k: v for k, v in vars(a).items() if k not in ("key", "key_file")}, "rows": rows},
            indent=1,
        )
    )
    print(tag, json.dumps(m))


if __name__ == "__main__":
    sys.exit(main())
