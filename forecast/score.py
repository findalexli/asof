"""Score forecasts against what happened and against the market price at the same moment.

    python forecast/score.py questions/clean.jsonl results/clean.jsonl

The Brier score is the mean squared distance from the outcome: 0 is perfect and always saying 50% scores 0.25. The log
score punishes confident mistakes harder. Forecasters are compared on the same questions and dates, and the 95%
intervals come from drawing whole topics again, because questions about one election are right or wrong together.
"""

import argparse
import json
import math
import random
from pathlib import Path

DRAWS = 4000


def brier(p: float, outcome: int) -> float:
    return (p - outcome) ** 2


def log_score(p: float, outcome: int) -> float:
    p = min(max(p, 0.01), 0.99)
    return -math.log(p if outcome else 1 - p)


def mean(values: list[float]) -> float:
    return sum(values) / len(values)


def interval(rows: list[dict], measure) -> list[float]:
    """95% interval of a mean over rows, drawing topics with replacement."""
    topics = {}
    for r in rows:
        topics.setdefault(r["topic"], []).append(measure(r))
    groups, rng, means = [(sum(v), len(v)) for v in topics.values()], random.Random(0), []
    for _ in range(DRAWS):
        drawn = rng.choices(groups, k=len(groups))
        means.append(sum(s for s, _ in drawn) / sum(n for _, n in drawn))
    means.sort()
    return [round(means[int(DRAWS * q)], 4) for q in (0.025, 0.975)]


def calibration(rows: list[dict], who: str) -> list[dict]:
    """How often events happened, by the probability they were given."""
    bins = [[r for r in rows if i / 5 <= r[who] < (i + 1) / 5 or (i == 4 and r[who] == 1)] for i in range(5)]
    return [
        {
            "said": round(mean([r[who] for r in b]), 3),
            "happened": round(mean([r["outcome"] for r in b]), 3),
            "n": len(b),
        }
        for b in bins
        if b
    ]


def table(rows: list[dict], who: list[str]) -> dict:
    out = {"forecasts": len(rows), "questions": len({r["id"] for r in rows})}
    for w in who:
        out[w] = {
            "brier": round(mean([brier(r[w], r["outcome"]) for r in rows]), 4),
            "interval": interval(rows, lambda r, w=w: brier(r[w], r["outcome"])),
            "log": round(mean([log_score(r[w], r["outcome"]) for r in rows]), 4),
            "right_side": round(mean([(r[w] > 0.5) == bool(r["outcome"]) for r in rows]), 3),
        }
    pairs = [
        (a, b)
        for a, b in (("search", "memory"), ("search", "market"), ("memory", "market"), ("both", "market"))
    ]
    for a, b in pairs:
        if a in who and b in who:
            gap = lambda r, a=a, b=b: brier(r[a], r["outcome"]) - brier(r[b], r["outcome"])  # noqa: E731
            out[f"{a} minus {b}"] = {
                "brier": round(mean([gap(r) for r in rows]), 4),
                "interval": interval(rows, gap),
            }
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("questions", type=Path)
    p.add_argument("results", type=Path)
    p.add_argument("--out", type=Path, help="write the summary here as JSON")
    a = p.parse_args()
    questions = {q["id"]: q for q in map(json.loads, a.questions.read_text().splitlines())}
    given = {}
    for r in map(json.loads, a.results.read_text().splitlines()):
        given.setdefault((r["id"], r["at"]), {})["search" if r["search"] else "memory"] = r["probability"]

    who = [w for w in ("memory", "search") if any(w in g for g in given.values())]
    rows = []
    for q in (q for q in questions.values() if q["outcome"] is not None):
        for i, x in enumerate(q["ask"]):
            g = given.get((q["id"], x["at"]), {})
            if x["market"] is not None and all(w in g for w in who):
                rows.append({"id": q["id"], "topic": q["topic"], "outcome": q["outcome"], "date": i} | g)
                rows[-1]["market"] = x["market"]
                if "search" in g:
                    rows[-1]["both"] = (g["search"] + x["market"]) / 2
    who += ["market"] + (["both"] if "search" in who else [])
    asked = sum(len(q["ask"]) for q in questions.values())
    summary = {"asked": asked, "all": table(rows, who)}
    for i in sorted({r["date"] for r in rows}):
        summary[f"date {i + 1}"] = table([r for r in rows if r["date"] == i], who)
    unsure = [r for r in rows if 0.2 <= r["market"] <= 0.8]
    summary["market between 20% and 80%"] = table(unsure, who)
    summary["calibration"] = {w: calibration(rows, w) for w in who}
    text = json.dumps(summary, indent=1)
    if a.out:
        a.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
