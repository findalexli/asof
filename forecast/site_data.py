"""Write docs/forecast.json, which the web page draws, from the questions and results.

    python forecast/site_data.py

It holds titles, addresses and times of news pages, never their text. A reason the model gave is refused if it repeats
twelve words in a row from anything it read.
"""

import json
import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from asof.search import headline

HERE = Path(__file__).parent
TRANSCRIPTS = Path("data/forecasts")


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def copied(why: str, transcripts: list[Path], run: int = 12) -> str | None:
    """A run of words in `why` that also stands in what the tools returned."""
    read = []
    for m in (json.loads(line) for t in transcripts for line in t.read_text().splitlines()):
        for part in m["message"]["content"] if m["type"] == "user" else []:
            if isinstance(part, dict) and part.get("type") == "tool_result":
                read += words(json.dumps(part["content"], ensure_ascii=False))
    text, said = " " + " ".join(read) + " ", words(why)
    runs = (" ".join(said[i : i + run]) for i in range(len(said) - run + 1))
    return next((r for r in runs if f" {r} " in text), None)


def pages(result: dict, after: str = "") -> list[list[str]]:
    """[title, address, saved] of what the searches showed, pages that were opened first, each story once."""
    seen, found = set(), []
    shown = [p for s in result["searches"] for p in s["pages"]]
    for p in sorted(shown, key=lambda p: p["url"] not in result["opened"]):
        title = headline(p["title"])
        key = " ".join(words(title))[:60]
        if (
            key in seen
            or p["saved"] < after
            or len(title) < 20
            or re.search(r"polymarket|kalshi|odds", title, re.I)
        ):
            continue
        seen.add(key)
        found.append([title[:140], p["url"], p["saved"]])
    return found


def closest(question: dict, found: list[list[str]], common: Counter, n: int) -> list[list[str]]:
    """The pages whose headlines share the rarest words with the question, by date. Others are left out."""
    about = {
        w for w in words(question["question"] + " " + question["event"]) if common[w] < common.total() / 2000
    }
    shared = {p[1]: sum(1 / common[w] for w in about & set(words(p[0]))) for p in found}
    best = sorted((p for p in found if shared[p[1]]), key=lambda p: -shared[p[1]])
    return sorted(best[:n], key=lambda p: p[2])


def day(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).date().isoformat()


def earlier(day: str, days: int) -> str:
    return (date.fromisoformat(day) - timedelta(days=days)).isoformat()


def score(name: str) -> dict:
    """A summary written by score.py, with the wider of its two intervals."""

    def widest(x):
        if not isinstance(x, dict):
            return x
        x = {k: widest(v) for k, v in x.items()}
        if by_day := x.pop("interval by day", None):
            x["interval"] = max(x["interval"], by_day, key=lambda i: i[1] - i[0])
        return x

    return widest(json.loads((HERE / f"results/{name}_summary.json").read_text()))


def main() -> None:
    questions = [q for q in lines(HERE / "questions/test.jsonl") if q["outcome"] is not None]
    results = {}
    for r in lines(HERE / "results/test.jsonl"):
        results.setdefault((r["id"], r["at"], r["search"]), r)  # the first run
    titles = {p["title"] for r in results.values() if r["search"] for s in r["searches"] for p in s["pages"]}
    common = Counter(w for title in titles for w in set(words(title)))
    out = []
    for q in questions:
        asked = []
        for x in q["ask"]:
            news, memory = (results.get((q["id"], x["at"], s)) for s in (True, False))
            if not news or not memory:
                continue
            kept = list(TRANSCRIPTS.glob(f"{q['id']}-{x['at'][:10]}-search*.jsonl"))
            assert kept, f"no transcript for {q['question']}"
            stolen = copied(news["why"], kept)
            asked.append(
                {
                    "at": x["at"][:10],
                    "market": x["market"],
                    "news": news["probability"],
                    "memory": memory["probability"],
                    "why": None if stolen else news["why"],
                    "shown": len({p["url"] for s in news["searches"] for p in s["pages"]}),
                    "pages": pages(news),
                }
            )
            if stolen:
                print("left out a reason that repeats its source:", q["question"][:60], "|", stolen)
        if not asked:
            continue
        first = asked[0]
        recent = [p for p in first["pages"] if p[2] >= q["opened"][:10]] or first["pages"]
        later = pages(results[q["id"], q["ask"][1]["at"], True], first["at"]) if len(asked) > 1 else []
        first["pages"], asked[1:] = (
            closest(q, recent if len(recent) > 9 else first["pages"], common, 6),
            [a | {"pages": []} for a in asked[1:]],
        )
        start = first["at"]
        out.append(
            {k: q[k] for k in ("id", "question", "event", "outcome", "url")}
            | {"ends": q["ends"][:10], "settled": q["settled"][:10], "asked": asked}
            | {"later": closest(q, later, common, 3)}
            | {"curve": [[t, round(p, 3)] for t, p in q["curve"] if day(t) >= earlier(start, 21)]}
        )
    scores = {n: score(n) for n in ("test", "dates", "remembered")}
    opened = {r["id"]: r for r in lines(HERE / "results/open.jsonl")}
    for i, r in opened.items():
        assert not copied(r["why"], list(TRANSCRIPTS.glob(f"{i}-{r['at'][:10]}-search*.jsonl"))), r["why"]
    sealed = [
        {k: q[k] for k in ("question", "url", "outcome")}
        | {"ends": q["ends"][:10], "at": q["ask"][0]["at"][:10], "market": q["ask"][0]["market"]}
        | {"news": opened[q["id"]]["probability"], "why": opened[q["id"]]["why"]}
        for q in lines(HERE / "questions/open.jsonl")
        if q["id"] in opened
    ]
    data = {"questions": out, "scores": scores, "sealed": sealed}
    target = HERE.parent / "docs/forecast.json"
    target.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
    hosts = {urlsplit(p[1]).netloc for q in out for p in q["asked"][0]["pages"]}
    print(
        len(out),
        "questions,",
        len(sealed),
        "open,",
        len(hosts),
        "news sites,",
        target.stat().st_size >> 10,
        "KB",
    )


if __name__ == "__main__":
    main()
