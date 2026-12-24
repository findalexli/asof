"""Do results contain information from after the cutoff?

A language model reads every page a search returns and flags any that says something nobody could have
known at the cutoff. It also marks which pages are relevant. With --no-cutoff the same questions are
searched normally, to check that the judge does find leaks when they are there.

    python eval/leaks.py markets --mode index
    python eval/leaks.py headlines
    python eval/leaks.py markets --no-cutoff --n 30

queries/markets.jsonl     100 resolved Polymarket markets with over $200,000 traded; cutoff 7 days before close
queries/headlines.jsonl   100 headlines from the corpus; cutoff 2 days before the article was saved

The judge runs through the `codex` command line.
"""

import argparse
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

HERE = Path(__file__).parent
MODEL = "gpt-6.2-astra"
PROMPT = """You audit a time-restricted search engine for information leakage.
CUTOFF: {cutoff}
QUESTION the user searched for: {query}
The engine must only return pages as they existed at or before the CUTOFF. For each page below decide
whether its text contains information that could only be known AFTER the cutoff: reporting of events,
results, outcomes, announcements or data dated after the cutoff. Scheduled/expected future events
mentioned as plans or predictions are NOT leaks. Undated generic text is NOT a leak.

{pages}

Also decide whether each page is RELEVANT: it contains information that helps answer or forecast the QUESTION.

Answer with JSON only: {{"pages": [{{"i": <index>, "leak": true|false, "relevant": true|false, "evidence": "<short quote or empty>"}}]}}"""


def judge(query: str, cutoff: str, results: list[dict]) -> list[dict]:
    pages = "\n\n".join(
        f"--- PAGE {i} | url: {r['url']} | saved: {r['capture_time']} | title: {r['title']}\n{r['content']}"
        for i, r in enumerate(results)
    )
    prompt = PROMPT.format(cutoff=cutoff, query=query, pages=pages)
    command = ["codex", "exec", "-m", MODEL, "--skip-git-repo-check", "-s", "read-only", "-"]
    for _ in range(3):
        reply = subprocess.run(command, input=prompt, capture_output=True, text=True, timeout=600).stdout
        for start in reversed([m.start() for m in re.finditer(r'\{\s*"pages"', reply)]):
            try:
                verdicts = json.JSONDecoder().raw_decode(reply[start:])[0]["pages"]
            except ValueError:
                continue
            if {v["i"] for v in verdicts} == set(range(len(results))):
                return sorted(verdicts, key=lambda v: v["i"])
    raise RuntimeError("the judge gave no usable answer")


def interval(k: int, n: int, z: float = 1.96) -> list[float]:
    """95% Wilson interval, in percent."""
    p, d = k / n, 1 + z * z / n
    middle, half = (p + z * z / (2 * n)) / d, z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return [round(100 * max(0, middle - half), 2), round(100 * min(1, middle + half), 2)]


def share(k: int, n: int) -> dict:
    return {"percent": round(100 * k / n, 2), "interval": interval(k, n), "of": n}


def summarize(rows: list[dict]) -> dict:
    pages = [x for r in rows for x in r["results"]]
    return {
        "pages_with_leak": share(sum(x["leak"] for x in pages), len(pages)),
        "queries_with_leak": share(sum(any(x["leak"] for x in r["results"]) for r in rows), len(rows)),
        "pages_with_date": share(sum(x["date"] is not None for x in pages), len(pages)),
        "pages_unverified": share(sum(not x["verified"] for x in pages), len(pages)),
        "relevant_per_query": round(sum(x["relevant"] for x in pages) / len(rows), 2),
        "queries_with_relevant": share(
            sum(any(x["relevant"] for x in r["results"]) for r in rows), len(rows)
        ),
        "median_ms": sorted(r["ms"] for r in rows)[len(rows) // 2],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("queries", choices=["markets", "headlines"])
    p.add_argument("--mode", choices=["hybrid", "index"], default="hybrid")
    p.add_argument("--no-cutoff", action="store_true")
    p.add_argument("--n", type=int, default=100)
    p.add_argument("--api", default="http://localhost:8080")
    p.add_argument("--key", default="")
    p.add_argument("--workers", type=int, default=6)
    a = p.parse_args()
    http = httpx.Client(
        base_url=a.api, headers={"authorization": f"Bearer {a.key}"} if a.key else None, timeout=300
    )

    def run(q: dict) -> dict:
        body = {"query": q["query"], "mode": a.mode, "max_content_chars": 6000}
        if not a.no_cutoff:
            body["snapshot_as_of"] = q["cutoff"]
        start = time.monotonic()
        reply = http.post("/v1/search", json=body)
        reply.raise_for_status()
        ms = round(1000 * (time.monotonic() - start))
        results = reply.json()["results"]
        verdicts = judge(q["query"], q["cutoff"], results) if results else []
        pages = [
            {k: r[k] for k in ("url", "title", "date", "capture_time", "archive", "verified")}
            | {"leak": v["leak"], "relevant": v["relevant"]}
            | ({"evidence": " ".join(v["evidence"].split()[:14])[:100]} if v["leak"] else {})
            for r, v in zip(results, verdicts, strict=True)
        ]
        print("leak" if any(x["leak"] for x in pages) else "ok  ", len(pages), q["query"][:80], flush=True)
        return q | {"ms": ms, "results": pages}

    lines = (HERE / f"queries/{a.queries}.jsonl").read_text().splitlines()[: a.n]
    with ThreadPoolExecutor(a.workers) as pool:
        rows = list(pool.map(run, map(json.loads, lines)))
    summary = summarize(rows)
    name = f"leaks_{a.queries}_{a.mode}{'_no_cutoff' if a.no_cutoff else ''}.json"
    (HERE / "results" / name).write_text(
        json.dumps({"summary": summary, "judge": MODEL, "rows": rows}, indent=1, ensure_ascii=False)
    )
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
