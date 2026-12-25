"""Take market questions from ForecastBench, whose authors drew them before anybody knew the outcomes.

    python forecast/forecastbench.py FOLDER --except questions/clean.jsonl > questions/forecastbench.jsonl

FOLDER holds, for each round, the question set <date>-llm.json from github.com/forecastingresearch/forecastbench-datasets
and a folder <date> with the round's "always 0.5" file from the processed forecast sets on forecastbench.org, which
carries the prices and outcomes. The data is licensed CC BY-SA 4.0, and so is the file this writes.

A question is asked as of 00:00 UTC on the day the round was due, against the market price at that moment. The price
that ForecastBench prints with a question is older and is dropped. The rules for picking are those of questions.py.
"""

import argparse
import json
import re
from pathlib import Path

from questions import GAMMA, get, load, pick, skipped, story

# The same events as in the pilot questions, on another exchange or in another form.
IN_PILOT = re.compile(
    r"^(KXFED|KXCBDECISION|KXCBDSWISS|KXCPIYOY|KXCPI-|KXTAIPEI|KXNEWTAIPEI|KXVOTESPAIN|KXGROUNDSTOP|KXSPACEXSTARSHIP"
    r"|46325$)|in the next three decisions"
)
# Titles say this on Polymarket through tags, which ForecastBench does not carry.
SKIP = re.compile(
    r"rotten tomatoes|crude oil|bitcoin|ethereum|solana|\bXRP\b|temperature|championship|APT price", re.I
)


def event(q: dict) -> tuple[str, str]:
    """Title and address of the event a question belongs to."""
    if q["source"] == "polymarket":
        for closed in ("true", "false"):
            if found := get(f"{GAMMA}/markets", condition_ids=q["id"], closed=closed):
                e = found[0]["events"][0]
                return e["title"], f"https://polymarket.com/event/{e['slug']}"
    return q["question"].split(" [Yes:")[0], q["url"]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", type=Path)
    p.add_argument("--rounds", nargs="+", default=["2026-11-08", "2026-11-22", "2026-12-06"])
    p.add_argument(
        "--last-end", default="2026-12-24", help="latest scheduled end, as written before the round"
    )
    p.add_argument(
        "--except", type=Path, nargs="*", default=[], dest="others", help="leave out the events in these"
    )
    p.add_argument("--per-story", type=int, default=4, help="most questions with the same story and end date")
    a = p.parse_args()
    found = {}
    for day in a.rounds:
        (prices,) = (a.folder / day).glob("*always-0.5.json")
        known = {r["id"]: r for r in json.loads(prices.read_text())["forecasts"]}
        for q in json.loads((a.folder / f"{day}-llm.json").read_text())["questions"]:
            r = known.get(q["id"])
            if (
                q["source"] not in ("polymarket", "kalshi", "metaculus")
                or q["market_info_close_datetime"][:10] > a.last_end
                or IN_PILOT.search(q["id"])
                or IN_PILOT.search(q["question"])
                or not r
                or r["market_value_on_due_date_minus_one"]
                is None  # that day's last price: midnight as the round starts
                or r["resolved"]
                and r["resolved_to"] not in (0, 1)
            ):
                continue
            ask = {"at": f"{day}T00:00:00+00:00", "market": r["market_value_on_due_date_minus_one"]}
            if q["id"] in found:
                found[q["id"]]["ask"].append(ask)
                continue
            title, url = event(q)
            if SKIP.search(q["question"]) or skipped(q["question"], title, []):
                continue
            found[q["id"]] = {
                "id": q["id"],
                "question": q["question"],
                "rules": q["market_info_resolution_criteria"],
                "event": title,
                "topic": story(q["question"], title),
                "opened": q["market_info_open_datetime"],
                "ends": q["market_info_close_datetime"],
                "settled": r["resolution_date"] if r["resolved"] else None,
                "source": f"ForecastBench, from {q['source'].capitalize()}",
                "url": url,
                "outcome": int(r["resolved_to"]) if r["resolved"] else None,
                "ask": [ask],
            }
    for r in pick(list(found.values()), load(a.others), a.per_story):
        print(json.dumps(r, ensure_ascii=False))


if __name__ == "__main__":
    main()
