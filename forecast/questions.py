"""Pick settled Polymarket questions by a rule that uses only what was known when each question was asked.

    python forecast/questions.py --ends 2026-11-15:2026-12-24 --days 14,3 --not-before 2026-11-01 > questions/clean.jsonl

With --open it picks questions that nobody can answer yet, asked as of last midnight. Later, --update looks up which
of them have settled.

    python forecast/questions.py --open --ends 2027-01-05:2027-02-28 > questions/open.jsonl
    python forecast/questions.py --update questions/open.jsonl

A market is taken if it was scheduled to end in the window, was open on the first forecast date with a price between
5% and 95%, and settled as a clean Yes or No. Each event gives one question, the one the market was least sure about,
and at most four questions share a topic and an end date, so that one election night does not decide the score.

Left out: prices of assets, matches, weather and counts of posts, about which news has little to say, and releases of
Claude models, because a Claude model knows its own version.
"""

import argparse
import json
import random
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

GAMMA, DATA = "https://gamma-api.polymarket.com", "https://data-api.polymarket.com/v2"
SKIP_TAGS = re.compile(
    r"sports|esports|games|nfl|crypto|weather|stocks|up or down|hit price|tweet|mentions|finance updown|commodities"
    r"|box office|pre-market|token|airdrop|app store|youtube|spotify|forex|equities",
    re.I,
)
SKIP_TITLES = re.compile(
    r"\bvs\.? |price of|close above|how many|# of|largest company|market cap|FDV|posts|claude|fable", re.I
)
BROAD = {
    "Politics",
    "Elections",
    "World",
    "Geopolitics",
    "World Elections",
    "Global Elections",
    "Trump",
    "Tech",
}
BROAD |= {
    "Culture",
    "Recurring",
    "Economy",
    "Main Election",
    "Finance",
    "Business",
    "Military",
    "Macro Indicators",
}
COUNTRIES = {
    "Taiwan",
    "Spain",
    "Iran",
    "Ukraine",
    "Russia",
    "Israel",
    "Australia",
    "Switzerland",
    "Japan",
    "China",
}
http = httpx.Client(timeout=60, transport=httpx.HTTPTransport(local_address="0.0.0.0", retries=4))


def get(url: str, **params):
    r = http.get(url, params=params)
    r.raise_for_status()
    return r.json()


def moment(text: str) -> datetime:
    """Polymarket writes times in several ways, among them 2026-12-09 21:01:52.958043+00."""
    return datetime.fromisoformat(re.sub(r"\+00$", "+00:00", text.replace("Z", "+00:00"))).astimezone(UTC)


def markets(day: date, least_volume: int, closed: bool) -> list[dict]:
    """Yes/No markets scheduled to end on a day."""
    found, page = [], 0
    while page < 20:
        batch = get(
            f"{GAMMA}/markets",
            closed=str(closed).lower(),
            end_date_min=f"{day}T00:00:00Z",
            end_date_max=f"{day}T23:59:59Z",
            volume_num_min=least_volume,
            order="createdAt",
            ascending="true",
            limit=100,
            offset=100 * page,
        )
        found += batch
        page += 1
        if len(batch) < 100:
            break
    return [m for m in found if json.loads(m.get("outcomes") or "[]") == ["Yes", "No"] and m.get("events")]


def price(token: str, at: datetime) -> float | None:
    """The last price before a moment. (A range of prices would end with the settled one.)"""
    points = get(f"{DATA}/prices-history", token_id=token, as_of=int(at.timestamp()))["data"]
    return points[-1]["price"] if points and at.timestamp() - points[-1]["timestamp"] < 3 * 86400 else None


def curve(token: str, until: datetime) -> list[list]:
    """[day, price] twice a day, for drawing."""
    points = get(f"{DATA}/prices-history", token_id=token, interval="max")["data"][:-1]
    return [[p["timestamp"], p["price"]] for p in points if p["timestamp"] < until.timestamp()]


def topic(m: dict, tags: list[str]) -> str:
    """The most telling tag, a country if there is one, with the end date."""
    subject = next((t for t in tags if t in COUNTRIES), None) or next(
        (t for t in tags if t not in BROAD), "Other"
    )
    return f"{subject} {moment(m['endDate']).date()}"


def update(file: Path) -> None:
    rows = [json.loads(line) for line in file.read_text().splitlines()]
    for r in rows:
        m = get(f"{GAMMA}/markets/{r['id']}")
        if r["outcome"] is None and m["closed"] and sorted(json.loads(m["outcomePrices"])) == ["0", "1"]:
            settled = moment(m["closedTime"])
            r |= {"outcome": int(json.loads(m["outcomePrices"])[0]), "settled": settled.isoformat()}
            r["curve"] = curve(json.loads(m["clobTokenIds"])[0], settled)
            print("yes" if r["outcome"] else "no ", r["question"])
    file.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    print(sum(r["outcome"] is not None for r in rows), "of", len(rows), "settled")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--open", action="store_true", help="questions that have not settled")
    p.add_argument("--update", metavar="FILE", help="fill in the outcomes of questions picked with --open")
    p.add_argument("--ends", help="first and last scheduled end, 2026-11-15:2026-12-24")
    p.add_argument("--days", default="14,3", help="forecast this many days before the scheduled end")
    p.add_argument("--not-before", default="2000-01-01", help="no forecast date before this one")
    p.add_argument("--volume", type=int, default=50_000, help="least dollars traded")
    p.add_argument("--sample", type=int, help="keep a random so many")
    p.add_argument("--per-topic", type=int, default=4, help="most questions with the same topic and end date")
    a = p.parse_args()
    if a.update:
        return update(Path(a.update))
    if not a.ends:
        p.error("--ends is needed")
    midnight = datetime.combine(datetime.now(UTC), datetime.min.time(), UTC)
    first, last = (date.fromisoformat(d) for d in a.ends.split(":"))
    days = [int(d) for d in a.days.split(",")]
    start = datetime.fromisoformat(a.not_before).replace(tzinfo=UTC)

    def dates(m: dict) -> list[datetime]:
        """Midnights, UTC, at which the question was still open."""
        if a.open:
            return [midnight]
        end = datetime.combine(moment(m["endDate"]), datetime.min.time(), UTC)
        asked = [end - timedelta(days=d) for d in sorted(days, reverse=True)]
        return [t for t in asked if moment(m["createdAt"]) < t < moment(m["closedTime"])]

    def usable(m: dict) -> bool:
        if a.open:
            return m["acceptingOrders"] and moment(m["createdAt"]) < midnight
        clean = sorted(json.loads(m.get("outcomePrices") or "[]")) == ["0", "1"]
        asked = clean and m.get("closedTime") and dates(m)
        first = moment(m["endDate"]).date() - timedelta(days=max(days))
        return bool(asked) and asked[0] >= start and asked[0].date() == first

    with ThreadPoolExecutor(6) as pool:
        window = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        found = [
            m for ms in pool.map(lambda d: markets(d, a.volume, not a.open), window) for m in ms if usable(m)
        ]
        found = [m for m in found if not SKIP_TITLES.search(m["question"] + " " + m["events"][0]["title"])]
        events = sorted({m["events"][0]["id"] for m in found})
        details = pool.map(lambda e: get(f"{GAMMA}/events/{e}"), events)
        tags = {e: [t["label"] for t in d.get("tags") or []] for e, d in zip(events, details, strict=True)}
        found = [m for m in found if not any(SKIP_TAGS.search(t) for t in tags[m["events"][0]["id"]])]
        before = pool.map(lambda m: price(json.loads(m["clobTokenIds"])[0], dates(m)[0]), found)
        found = [(m, x) for m, x in zip(found, before, strict=True) if x is not None and 0.05 <= x <= 0.95]
        best, topics = {}, Counter()
        for m, _ in sorted(found, key=lambda mx: (abs(mx[1] - 0.5), mx[0]["id"])):
            event = m["events"][0]["id"]
            if event not in best and topics[topic(m, tags[event])] < a.per_topic:
                topics[topic(m, tags[event])] += 1
                best[event] = m

        chosen = sorted(best.values(), key=lambda m: m["id"])
        if a.sample and a.sample < len(chosen):
            chosen = random.Random(0).sample(chosen, a.sample)

        def row(m: dict) -> dict:
            token = json.loads(m["clobTokenIds"])[0]
            settled = None if a.open else moment(m["closedTime"])
            return {
                "id": m["id"],
                "question": m["question"],
                "rules": m["description"],
                "event": m["events"][0]["title"],
                "tags": tags[m["events"][0]["id"]],
                "topic": topic(m, tags[m["events"][0]["id"]]),
                "opened": moment(m["createdAt"]).isoformat(),
                "ends": moment(m["endDate"]).isoformat(),
                "settled": settled and settled.isoformat(),
                "volume": round(m["volumeNum"]),
                "url": f"https://polymarket.com/event/{m['events'][0]['slug']}",
                "outcome": None if a.open else int(json.loads(m["outcomePrices"])[0]),
                "ask": [{"at": t.isoformat(), "market": price(token, t)} for t in dates(m)],
                "curve": curve(token, settled or midnight),
            }

        rows = list(pool.map(row, chosen))
    for r in sorted(rows, key=lambda r: (r["ends"], r["id"])):
        print(json.dumps(r, ensure_ascii=False))
    print(len(rows), "questions", file=sys.stderr)


if __name__ == "__main__":
    main()
