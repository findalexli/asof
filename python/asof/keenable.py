"""Keenable, the live search engine behind hybrid mode. It can search its own index as of a date.

Its dates are not proof: it can date a page by the first visit and return text from a later one. Its text
is therefore checked for later dates before use, and marked unverified in results.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from .net import Http


@dataclass
class Found:
    url: str
    title: str | None
    text: str
    saved: datetime
    published: datetime | None = None


async def keenable(http: Http, key: str | None, query: str, cutoff: datetime | None) -> list[Found]:
    body = {"query": query}
    if cutoff:
        body["query_time"] = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
    url = "https://api.keenable.ai/v1/search" + ("" if key else "/public")
    headers = {"X-API-Key": key} if key else {"X-Keenable-Title": "asof"}
    r = await http.client.post(url, json=body, headers=headers)
    r.raise_for_status()
    found = []
    for x in r.json().get("results", []):
        text = "\n".join(filter(None, (x.get("description"), x.get("snippet"))))
        saved = time(x.get("acquired_at"))
        if text and saved:
            found.append(Found(x["url"], x.get("title"), text, saved, time(x.get("published_at"))))
    return found


def time(text: str | None) -> datetime | None:
    t = datetime.fromisoformat(text) if text else None
    return t.replace(tzinfo=UTC) if t and not t.tzinfo else t
