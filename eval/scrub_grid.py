"""Run a few queries at many cutoffs against a live server, for the project site's date picker.

Index mode only (our corpus). Saves titles, URLs and timestamps, never page text.
Resumable: each finished (query, cutoff) is appended to the .jsonl and skipped on rerun.

    python eval/scrub_grid.py --api http://localhost:8092 --key-file ~/asof-data/prod_api_key
Writes eval/results/scrub_grid.jsonl.
"""

import argparse
import json
import pathlib
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import httpx

# (label, query, first cutoff, last cutoff, step in days)
GRID = [
    ("Russia and Ukraine", "Russia Ukraine invasion", "2022-02-01", "2022-03-15", 1),
    ("OpenAI's CEO", "OpenAI Sam Altman", "2023-11-01", "2023-12-15", 1),
    ("COVID vaccine", "coronavirus vaccine", "2020-01-05", "2021-01-03", 7),
    ("US election 2024", "2024 presidential election", "2024-01-07", "2024-11-17", 7),
    ("Fed rate cut", "Federal Reserve rate cut", "2024-01-07", "2024-12-29", 7),
]
KEEP = ("title", "url", "date", "capture_time", "archive")

ap = argparse.ArgumentParser()
ap.add_argument("--api", default="http://localhost:8080")
ap.add_argument("--key-file")
ap.add_argument("--workers", type=int, default=2)
ap.add_argument("--n", type=int, default=8)
a = ap.parse_args()
H = {"authorization": f"Bearer {pathlib.Path(a.key_file).expanduser().read_text().strip()}"} if a.key_file else {}
OUT = pathlib.Path(__file__).parent / "results/scrub_grid.jsonl"

done = set()
if OUT.exists():
    for line in OUT.read_text().splitlines():
        r = json.loads(line)
        done.add((r["q"], r["cutoff"]))

jobs = []
for label, q, d0, d1, step in GRID:
    d, end = date.fromisoformat(d0), date.fromisoformat(d1)
    while d <= end:
        cutoff = f"{d.isoformat()}T00:00:00Z"
        if (q, cutoff) not in done:
            jobs.append((label, q, cutoff))
        d += timedelta(days=step)
print(f"{len(jobs)} searches to run", flush=True)


def run(job):
    label, q, cutoff = job
    t = time.monotonic()
    try:
        with httpx.Client(base_url=a.api, headers=H, timeout=180) as c:
            r = c.post("/v1/search", json={"query": q, "snapshot_as_of": cutoff, "mode": "index", "max_results": a.n})
            r.raise_for_status()
    except httpx.HTTPError as e:  # rerun the script to retry the ones that failed
        print("failed", q, cutoff, type(e).__name__, flush=True)
        return None
    res = [{k: x.get(k) for k in KEEP} for x in r.json()["results"]]
    return {"label": label, "q": q, "cutoff": cutoff, "ms": int(1000 * (time.monotonic() - t)), "results": res}


with ThreadPoolExecutor(a.workers) as ex, OUT.open("a") as f:
    for i, rec in enumerate(ex.map(run, jobs), 1):
        if rec is None:
            continue
        f.write(json.dumps(rec) + "\n")
        f.flush()
        print(i, rec["q"], rec["cutoff"][:10], rec["ms"], "ms", len(rec["results"]), flush=True)
