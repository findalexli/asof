"""Score forecasts against what happened and against the market price at the same moment.

    python forecast/score.py questions/forecastbench.jsonl questions/test.jsonl --results results/test.jsonl

The Brier score is the squared distance from the outcome: 0 is perfect and always saying 50% scores 0.25. Repeated
answers are scored one by one and averaged, then the dates of a question, then the questions. Forecasters are compared
on the same questions, dates and moments.

The 95% intervals come from drawing whole stories again, because questions about one election are right or wrong
together. Drawing the days on which questions settled is the check on that, and the wider one is the one to quote.
"""

import argparse
import json
import random
import statistics
from datetime import date, datetime
from pathlib import Path

DRAWS = 4000
PAIRS = [("search", "memory"), ("search", "market"), ("memory", "market"), ("both", "market")]


def brier(p: float, outcome: int) -> float:
    return (p - outcome) ** 2


def mean(values) -> float:
    values = list(values)
    return sum(values) / len(values)


def interval(values: list[float], groups: list[str]) -> list[float]:
    """95% interval of the mean of values, drawing whole groups with replacement."""
    sums = {}
    for v, g in zip(values, groups, strict=True):
        s, n = sums.get(g, (0, 0))
        sums[g] = (s + v, n + 1)
    pairs, rng, means = list(sums.values()), random.Random(0), []
    for _ in range(DRAWS):
        drawn = rng.choices(pairs, k=len(pairs))
        means.append(sum(s for s, _ in drawn) / sum(n for _, n in drawn))
    means.sort()
    return [round(means[int(DRAWS * q)], 6) for q in (0.025, 0.975)]


def flips(values: list[float], groups: list[str]) -> float:
    """How often the mean would be this far from 0 if the sign of every group's sum were a coin toss."""
    sums = {}
    for v, g in zip(values, groups, strict=True):
        sums[g] = sums.get(g, 0) + v
    size, rng = abs(sum(sums.values())), random.Random(0)
    far = sum(abs(sum(s * rng.choice((-1, 1)) for s in sums.values())) >= size - 1e-12 for _ in range(DRAWS))
    return round((far + 1) / (DRAWS + 1), 4)


def summary(values: list[float], rows: list[dict]) -> dict:
    out = {"brier": round(mean(values), 6), "interval": interval(values, [r["topic"] for r in rows])}
    return out | {"interval by day": interval(values, [r["day"] for r in rows])}


def table(rows: list[dict]) -> dict:
    """Rows are questions, with the mean loss of each forecaster."""
    if not rows:
        return {"questions": 0}
    who = list(rows[0]["loss"])
    out = {"questions": len(rows), "stories": len({r["topic"] for r in rows})}
    for w in who:
        out[w] = summary([r["loss"][w] for r in rows], rows)
    for a, b in PAIRS:
        if a in who and b in who:
            gaps = [r["loss"][a] - r["loss"][b] for r in rows]
            out[f"{a} minus {b}"] = summary(gaps, rows) | {"chance": flips(gaps, [r["topic"] for r in rows])}
    return out


def calibration(given: list[tuple[float, int]]) -> list[dict]:
    """How often events happened, by the probability they were given."""
    bins = [[x for x in given if min(int(x[0] * 5), 4) == i] for i in range(5)]
    return [
        {"said": round(mean(p for p, _ in b), 3), "happened": round(mean(o for _, o in b), 3), "n": len(b)}
        for b in bins
        if b
    ]


def collect(questions: list[dict], results: list[dict]) -> tuple[list[dict], dict]:
    """One row per settled question and date that every forecaster answered, and what is missing."""
    given = {}
    for r in results:
        arm = "search" if r["search"] else "memory"
        given.setdefault((r["id"], r["at"]), {}).setdefault(arm, []).append(r["probability"])
    who = [w for w in ("memory", "search") if any(w in g for g in given.values())]
    rows, missing = [], {"not settled": 0, "no market price": 0, "not answered": 0}
    for q in questions:
        for i, x in enumerate(q["ask"]):
            assert not q["settled"] or x["at"] < q["settled"], f"asked after the answer: {q['id']}"
            answers = given.get((q["id"], x["at"]), {})
            if q["outcome"] is None:
                missing["not settled"] += 1
            elif x["market"] is None:
                missing["no market price"] += 1
            elif any(w not in answers for w in who):
                missing["not answered"] += 1
            else:
                said = {w: answers[w] for w in who} | {"market": [x["market"]]}
                if "search" in who:
                    said["both"] = [(p + x["market"]) / 2 for p in answers["search"]]
                loss = {w: mean(brier(p, q["outcome"]) for p in ps) for w, ps in said.items()}
                ahead = (date.fromisoformat(q["ends"][:10]) - date.fromisoformat(x["at"][:10])).days
                rows.append(
                    {"id": q["id"], "topic": q["topic"], "day": q["settled"][:10], "date": i, "ahead": ahead}
                )
                rows[-1] |= {
                    "volume": q.get("volume"),
                    "opened": q["opened"][:10],
                    "outcome": q["outcome"],
                    "said": said,
                    "loss": loss,
                }
    return rows, missing


def smoothed(questions: list[dict], days: int) -> tuple[list[dict], int]:
    """The questions with each market price averaged over the days before, and how many prices that changed."""
    out, changed = [], 0
    for q in questions:
        asked = []
        for x in q["ask"]:
            end = datetime.fromisoformat(x["at"]).timestamp()
            prices = [p for t, p in q.get("curve") or [] if end - days * 86_400 <= t <= end]
            if prices and x["market"] is not None:
                x, changed = x | {"market": mean(prices)}, changed + 1
            asked.append(x)
        out.append(q | {"ask": asked})
    return out, changed


def by_question(rows: list[dict]) -> list[dict]:
    """The dates of each question averaged."""
    found = {}
    for r in rows:
        found.setdefault(r["id"], []).append(r)
    return [
        rs[0] | {"loss": {w: mean(r["loss"][w] for r in rs) for w in rs[0]["loss"]}} for rs in found.values()
    ]


def after_the_end(questions: list[dict], results: list[dict]) -> dict | None:
    """Answers from memory once a question was over. A model that knows what happened does far better than 0.25."""
    known = {q["id"]: q for q in questions if q["outcome"] is not None}
    late = [r for r in results if not r["search"] and r["id"] in known and r["at"] > known[r["id"]]["ends"]]
    rows = [known[r["id"]] | {"day": known[r["id"]]["settled"][:10]} for r in late]
    return late and summary(
        [brier(r["probability"], q["outcome"]) for r, q in zip(late, rows, strict=True)], rows
    )


def effort(rows: list[dict], results: list[dict]) -> dict:
    """What an answer with search took on average, and how far repeated answers lie apart."""
    found = [r for r in results if r["search"]]
    spreads = [statistics.stdev(r["said"]["search"]) for r in rows if len(r["said"]["search"]) > 1]
    return {
        "answers": len(found),
        "searches": round(mean(len(r["searches"]) for r in found), 1),
        "pages opened": round(mean(len(r["opened"]) for r in found), 1),
        "dollars": round(mean(r["dollars"] for r in found), 2),
        "asked again": len(spreads),
        "standard deviation, median": spreads and round(statistics.median(spreads), 3),
        "standard deviation, largest": spreads and round(max(spreads), 3),
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("questions", type=Path, nargs="+")
    p.add_argument("--results", type=Path, required=True)
    p.add_argument("--out", type=Path, help="write the summary here as JSON")
    a = p.parse_args()
    questions = [json.loads(line) for f in a.questions for line in f.read_text().splitlines()]
    results = [json.loads(line) for line in a.results.read_text().splitlines()]
    rows, missing = collect(questions, results)

    first = [r for r in rows if r["date"] == 0]
    out = {"main: every question, its dates averaged": table(by_question(rows)), "missing": missing}
    known = [r for r in rows if r["volume"] is not None]
    out["traded for $5,000 or more"] = table(by_question([r for r in known if r["volume"] >= 5000]))
    out["traded for less"] = table(by_question([r for r in known if r["volume"] < 5000]))
    unsure = [r for r in rows if 0.05 <= r["said"]["market"][0] <= 0.95]
    out["dates with the market between 5% and 95%"] = table(by_question(unsure))
    out["first date"] = table(first)
    last = max(r["date"] for r in rows)
    whole = {r["id"] for r in rows if r["date"] == last}  # the same questions at every date
    for i in range(last + 1) if last else ():
        out[f"date {i + 1}, questions open at every date"] = table(
            [r for r in rows if r["date"] == i and r["id"] in whole]
        )
    if last and "search" in rows[0]["loss"]:
        pairs = [[r for r in rows if r["id"] == i and r["date"] in (0, last)] for i in sorted(whole)]
        gain = lambda r: r["loss"]["search"] - r["loss"]["memory"]  # noqa: E731
        change = [gain(late) - gain(early) for early, late in pairs]
        starts = [early for early, _ in pairs]
        out["search minus memory, change from the first date to the last"] = summary(change, starts)
    for days, name in ((1, "a day"), (7, "a week")):
        # Added after the results were known: does the market's score hang on the price of one moment?
        calmer, changed = smoothed(questions, days)
        scores = table(by_question(collect(calmer, results)[0]))
        out[f"market price averaged over {name}"] = {"prices averaged": changed} | scores
    near = lambda low, high: [r for r in first if low <= r["said"]["market"][0] <= high]  # noqa: E731
    out["first date, market between 20% and 80%"] = table(near(0.2, 0.8))
    out["first date, opened before November 2026"] = table([r for r in first if r["opened"] < "2026-11-01"])
    out["first date, opened since"] = table([r for r in first if r["opened"] >= "2026-11-01"])
    out["yes"] = round(mean(r["outcome"] for r in first), 3)
    out["calibration, all dates"] = {
        w: calibration([(p, r["outcome"]) for r in rows for p in r["said"][w]]) for w in rows[0]["said"]
    }
    if "search" in rows[0]["said"]:
        out["an answer with search"] = effort(rows, results)
    if after := after_the_end(questions, results):
        out["memory, asked after the end"] = after
    text = json.dumps(out, indent=1)
    if a.out:
        a.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
