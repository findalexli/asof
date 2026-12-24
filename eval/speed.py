"""How long does the engine take to find and read the top results?

    python eval/speed.py data/corpus

Each query of queries/markets.jsonl runs at its own cutoff. The first pass reads from disk; the second has
what it needs in memory.
"""

import json
import sys
import time
from datetime import datetime
from pathlib import Path

from asof._engine import Corpus

HERE = Path(__file__).parent


def summary(ms: list[float]) -> dict:
    ms.sort()
    return {
        "median_ms": round(ms[len(ms) // 2], 1),
        "p90_ms": round(ms[len(ms) * 9 // 10], 1),
        "queries": len(ms),
    }


def main():
    start = time.perf_counter()
    corpus = Corpus(sys.argv[1])
    out = {"pages": len(corpus), "open_ms": round(1000 * (time.perf_counter() - start))}
    queries = [json.loads(x) for x in (HERE / "queries/markets.jsonl").read_text().splitlines()]
    for run in ("first run", "second run"):
        times = []
        for q in queries:
            t = int(datetime.fromisoformat(q["cutoff"]).timestamp())
            start = time.perf_counter()
            corpus.search(q["query"], t, 10, per_site=2)
            times.append(1000 * (time.perf_counter() - start))
        out[run] = summary(times)
    (HERE / "results/speed.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
