"""Pick settled Polymarket questions by a rule that uses only what was known when each question was asked.

    python forecast/questions.py --ends 2026-11-15:2026-12-24 --days 14,7,3 --not-before 2026-11-01 \\
        --except questions/clean.jsonl questions/forecastbench.jsonl > questions/test.jsonl

A market that has not settled although its end has passed is kept, with no outcome yet: leaving it out would favour
events that came early. With --open it picks questions that nobody can answer yet, asked as of last midnight. Later, --update looks up which
of them have settled.

    python forecast/questions.py --open --ends 2027-01-05:2027-02-28 > questions/open.jsonl
    python forecast/questions.py --update questions/open.jsonl

A market is taken if it was scheduled to end in the window, was open on the first forecast date with a price between
5% and 95%, and did not settle half and half. Each event gives one question, the one the market was least sure about,
and at most four questions share a story and an end date, so that one election night does not decide the score.

Left out: prices of assets, matches, weather and counts of posts, about which news has little to say, and releases of
Claude models, because a Claude model knows its own version.
"""

import argparse
import json
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

GAMMA, DATA = "https://gamma-api.polymarket.com", "https://data-api.polymarket.com/v2"
SKIP_TAGS = re.compile(
    r"sports|esports|games|\bnfl\b|crypto|weather|stocks|up or down|hit price|tweet|mentions|finance updown|commodities"
    r"|box office|pre-market|token|airdrop|app store|youtube|spotify|forex|equities",
    re.I,
)
SKIP_TITLES = re.compile(
    r"\bvs\.? |price of|close above|close price|gas prices|how many|# of|largest company|market cap|FDV|posts|claude"
    r"|fable|yield (hit|dip)|\((low|high)\)|dip to|\breach \$",
    re.I,
)
# Questions that one course of events decides together. They are counted as one when the uncertainty is worked out.
# The first line that fits a question or its event gives its story; without one, the event is its own story.
STORIES = {
    "Spanish election": r"spain|spanish|PSOE",
    "Taiwanese elections": r"taiwan|taipei|kuomintang|keelung|hsinchu|chiayi|miaoli|kaohsiung|lienchiang|changhua|penghu"
    r"|hualien|taichung|tainan|taitung|taoyuan|yilan|yunlin",
    "Victorian election": r"victorian? (state|legislative|parliament)",
    "US midterms": r"midterm|house control|senate (race|election)|u\.s\. house districts|house runoff",
    "Swiss votes": r"switzerland",
    "Bank of Russia": r"bank of russia",
    "Canadian economy": r"canada.{1,3}s? (annual inflation|GDP|november|.*unemployment)|bank of canada",
    "British economy": r"UK annual inflation|bank of england",
    "South Korean economy": r"south korea's",
    "US economy": r"\bCPI\b|\bPCE\b|inflation|\bfed\b|federal (reserve|funds)|payrolls|unemployment rate|JOLTS|\bISM\b|UMich"
    r"|consumer sentiment|dozen eggs",
    "War in Ukraine": r"ukrain|kyiv|moscow|crimean|bilytske|bilozerske|kostyantynivka|dobropillia|zelensk",
    "Russia and NATO": r"russian (drone|diplomat|missile)|blames russia",
    "War with Iran": r"\biran|hormuz|riyadh|centcom|aircraft carrier|\buss\b|kuwait|saudi|houthi|yemen|oil pipeline",
    "Israel and its neighbours": r"israel|hezbollah|netanyahu|ben gurion",
    "Trump's insults": r"trump publicly insult",
    "OpenAI models": r"\b(gpt|chatgpt)\b|openai reports",
    "Google models": r"\bgemini\b",
    "Alibaba models": r"\bqwen\b",
    "xAI models": r"\bgrok\b",
    "Meta models": r"\bmuse\b",
    "DeepSeek models": r"deepseek",
    "GPU rental prices": r"gpu rental",
    "AI rankings": r"\bAI (lab|model|agent lab)\b|chinese AI|arena|best (image|text)",
    "Values of private companies": r"valuation|private company|private market",
    "Google searches of the year": r"most searched|year in search|searched person",
    "Golden Globes": r"golden globes",
    "CMA Awards": r"cma awards",
    "Miss Universe": r"miss universe",
    "The Voice": r"the voice",
    "Christmas charts": r"billboard|#1 hit",
    "Avengers: Doomsday": r"avengers: doomsday",
    "Dune: Part Three": r"dune: part three",
    "Cloudflare": r"cloudflare",
    "GitHub": r"github",
    "GTA VI": r"\bgta\b",
    "Nvidia": r"nvidia",
    "Micron": r"micron",
    "Walmart": r"walmart",
    "Ship traffic": r"ship traffic",
}
turn = threading.Lock()
http = httpx.Client(timeout=60, transport=httpx.HTTPTransport(local_address="0.0.0.0", retries=4))


def get(url: str, **params):
    with turn:
        time.sleep(1 / 30)  # Polymarket turns away a faster stream of requests
    r = http.get(url, params=params)
    r.raise_for_status()
    return r.json()


def moment(text: str) -> datetime:
    """Polymarket writes times in several ways, among them 2026-12-09 21:01:52.958043+00."""
    return datetime.fromisoformat(re.sub(r"\+00$", "+00:00", text.replace("Z", "+00:00"))).astimezone(UTC)


def markets(day: date, least_volume: int, closed: bool, opened_by: datetime) -> list[dict]:
    """Yes/No markets scheduled to end on a day, oldest first, up to those opened by a given moment."""
    found = []
    for page in range(21):  # the most the service gives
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
        if len(batch) < 100 or moment(batch[-1]["createdAt"]) >= opened_by:
            break
    else:
        print(f"{day}: more than {len(found)} markets, the newest are missing", file=sys.stderr)
    return [m for m in found if json.loads(m.get("outcomes") or "[]") == ["Yes", "No"] and m.get("events")]


def price(token: str, at: datetime) -> float | None:
    """The last price before a moment. (A range of prices would end with the settled one.)"""
    points = get(f"{DATA}/prices-history", token_id=token, as_of=int(at.timestamp()))["data"]
    return points[-1]["price"] if points and at.timestamp() - points[-1]["timestamp"] < 3 * 86400 else None


def curve(token: str, until: datetime) -> list[list]:
    """[day, price] twice a day, for drawing."""
    points = get(f"{DATA}/prices-history", token_id=token, interval="max")["data"][:-1]
    return [[p["timestamp"], p["price"]] for p in points if p["timestamp"] < until.timestamp()]


def story(question: str, event: str) -> str:
    return next((s for s, words in STORIES.items() if re.search(words, f"{question} {event}", re.I)), event)


def skipped(question: str, event: str, tags: list[str]) -> bool:
    return bool(SKIP_TITLES.search(f"{question} {event}")) or any(SKIP_TAGS.search(t) for t in tags)


def pick(candidates: list[dict], others: list[dict], most: int) -> list[dict]:
    """One question per event, the least sure one, and at most `most` per story and end date. None from the others."""
    taken = {r["url"] for r in others}
    count = Counter((r["topic"], r["ends"][:10]) for r in others)
    chosen = []
    for r in sorted(candidates, key=lambda r: (abs(r["ask"][0]["market"] - 0.5), r["id"])):
        same = (r["topic"], r["ends"][:10])
        if r["url"] not in taken and count[same] < most and 0.05 <= r["ask"][0]["market"] <= 0.95:
            taken.add(r["url"])
            count[same] += 1
            chosen.append(r)
    return sorted(chosen, key=lambda r: (r["ends"], r["id"]))


def load(files: list[Path]) -> list[dict]:
    return [json.loads(line) for f in files for line in f.read_text().splitlines()]


def update(file: Path) -> None:
    rows = [json.loads(line) for line in file.read_text().splitlines()]
    for r in rows:
        m = get(f"{GAMMA}/markets/{r['id']}")
        if r["outcome"] is None and m["closed"] and sorted(json.loads(m["outcomePrices"])) == ["0", "1"]:
            settled = moment(m["closedTime"])
            r |= {"outcome": int(json.loads(m["outcomePrices"])[0]), "settled": settled.isoformat()}
            r["curve"] = curve(json.loads(m["clobTokenIds"])[0], settled)
            r["ask"] = [x for x in r["ask"] if x["at"] < r["settled"]]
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
    p.add_argument("--volume", type=int, default=1000, help="least dollars traded, as of today")
    p.add_argument(
        "--except", type=Path, nargs="*", default=[], dest="others", help="leave out the events in these"
    )
    p.add_argument("--per-story", type=int, default=4, help="most questions with the same story and end date")
    a = p.parse_args()
    if a.update:
        return update(Path(a.update))
    if not a.ends:
        p.error("--ends is needed")
    midnight = datetime.combine(datetime.now(UTC), datetime.min.time(), UTC)
    first, last = (date.fromisoformat(d) for d in a.ends.split(":"))
    days = sorted(map(int, a.days.split(",")), reverse=True)
    start = datetime.fromisoformat(a.not_before).replace(tzinfo=UTC)

    def settled(m: dict) -> datetime | None:
        return moment(m["closedTime"]) if m.get("closedTime") else None

    def dates(m: dict) -> list[datetime]:
        """Midnights, UTC, at which the question was still open."""
        if a.open:
            return [midnight]
        end = datetime.combine(moment(m["endDate"]), datetime.min.time(), UTC)
        asked = [end - timedelta(days=d) for d in days]
        return [t for t in asked if t < (settled(m) or midnight)]

    def usable(m: dict) -> bool:
        if a.open:
            return m["acceptingOrders"] and moment(m["createdAt"]) < midnight
        halves = settled(m) and sorted(json.loads(m.get("outcomePrices") or "[]")) != ["0", "1"]
        asked = dates(m)
        return not halves and len(asked) > 0 and asked[0] >= start and moment(m["createdAt"]) < asked[0]

    def row(m: dict) -> dict:
        token, event = json.loads(m["clobTokenIds"])[0], m["events"][0]
        done = settled(m)
        return {
            "id": m["id"],
            "question": m["question"],
            "rules": m["description"],
            "event": event["title"],
            "topic": story(m["question"], event["title"]),
            "opened": moment(m["createdAt"]).isoformat(),
            "ends": moment(m["endDate"]).isoformat(),
            "settled": done and done.isoformat(),
            "volume": round(m["volumeNum"]),
            "url": f"https://polymarket.com/event/{event['slug']}",
            "outcome": int(json.loads(m["outcomePrices"])[0]) if done else None,
            "ask": [{"at": dates(m)[0].isoformat(), "market": price(token, dates(m)[0])}],
        }

    def finished(r: dict) -> dict:
        """With the later dates and the price curve, which only the chosen need."""
        m = by_id[r["id"]]
        token = json.loads(m["clobTokenIds"])[0]
        r["ask"] += [{"at": t.isoformat(), "market": price(token, t)} for t in dates(m)[1:]]
        return r | {"curve": curve(token, settled(m) or midnight)}

    with ThreadPoolExecutor(8) as pool:
        window = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        wanted = [(d, closed) for d in window for closed in ((False,) if a.open else (True, False))]
        opened_by = lambda d: midnight if a.open else moment(f"{d}T00:00:00Z") - timedelta(days=days[0])  # noqa: E731
        found = pool.map(lambda w: markets(w[0], a.volume, w[1], opened_by(w[0])), wanted)
        others = load(a.others)
        known = {r["url"].rsplit("/", 1)[-1] for r in others}
        found = [m for ms in found for m in ms if usable(m) and m["events"][0]["slug"] not in known]
        events = sorted({m["events"][0]["id"] for m in found})
        details = pool.map(lambda e: get(f"{GAMMA}/events/{e}"), events)
        tags = {e: [t["label"] for t in d.get("tags") or []] for e, d in zip(events, details, strict=True)}
        found = [
            m
            for m in found
            if not skipped(m["question"], m["events"][0]["title"], tags[m["events"][0]["id"]])
        ]
        priced = [r for r in pool.map(row, found) if r["ask"][0]["market"] is not None]
        by_id = {m["id"]: m for m in found}
        rows = list(pool.map(finished, pick(priced, others, a.per_story)))
    for r in rows:
        print(json.dumps(r, ensure_ascii=False))
    stories, pending = len({r["topic"] for r in rows}), sum(r["outcome"] is None for r in rows)
    print(f"{len(rows)} questions in {stories} stories, {pending} not settled", file=sys.stderr)


if __name__ == "__main__":
    main()
