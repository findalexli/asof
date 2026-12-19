"""Worked examples for the launch post: the same request at several instants, run against a live server.

  1. search: one question about the 2024 US election, asked at five instants (index mode: our corpus only);
  2. fetch: a Wikipedia article the day before and the day after an event (exact revisions);
  3. fetch: a Wikipedia article that did not exist yet, then did (a product launch);
  4. search: a resolved prediction market, with the cutoff and without it (the no-cutoff run shows the leak).

Only titles, URLs, timestamps and short markers are saved (no page text).

    python eval/blog_examples.py --api http://localhost:8080 [--key-file run/api_key]
Writes eval/results/blog_examples.json.
"""

import argparse
import json
import pathlib
import re
import time

import httpx

ap = argparse.ArgumentParser()
ap.add_argument("--api", default="http://localhost:8080")
ap.add_argument("--key-file")
a = ap.parse_args()
H = {"authorization": f"Bearer {pathlib.Path(a.key_file).read_text().strip()}"} if a.key_file else {}
c = httpx.Client(base_url=a.api, headers=H, timeout=300)


def search(q, cutoff, mode="index", n=5):
    body = {"query": q, "max_results": n, "mode": mode}
    if cutoff:
        body["snapshot_as_of"] = cutoff
    t = time.monotonic()
    r = c.post("/v1/search", json=body)
    r.raise_for_status()
    return {
        "query": q,
        "cutoff": cutoff,
        "mode": mode,
        "ms": int(1000 * (time.monotonic() - t)),
        "results": [
            {k: x.get(k) for k in ("title", "url", "date", "capture_time", "archive", "verified")}
            for x in r.json()["results"]
        ],
    }


def fetch(url, cutoff, markers):
    r = c.post("/v1/fetch", json={"urls": [url], "snapshot_as_of": cutoff, "format": "markdown"})
    r.raise_for_status()
    x = r.json()["results"][0]
    text = x.get("content") or ""
    first = next((ln.strip() for ln in text.splitlines() if len(ln.strip()) > 80), "")
    return {
        "url": url,
        "cutoff": cutoff,
        "status": x.get("status"),
        "archive": x.get("archive"),
        "capture_time": x.get("capture_time"),
        "title": x.get("title"),
        "chars": len(text),
        "markers": {m: len(re.findall(m, text, re.I)) for m in markers},
        "first_line_words": len(first.split()),
        "first_line_head": " ".join(first.split()[:14]),  # <15 words, for the post
    }


out = {"election": [], "wikipedia": [], "homepage": [], "market": []}
for cutoff in [
    "2024-03-15T00:00:00Z",
    "2024-07-10T00:00:00Z",
    "2024-07-25T00:00:00Z",
    "2024-11-04T00:00:00Z",
    "2024-11-08T00:00:00Z",
]:
    out["election"].append(search("who will be the next US president 2024 election", cutoff))
for cutoff in ["2024-07-21T00:00:00Z", "2024-07-23T00:00:00Z"]:
    out["wikipedia"].append(
        fetch(
            "https://en.wikipedia.org/wiki/Joe_Biden_2024_presidential_campaign",
            cutoff,
            ["On July 21", "withdrew from", "endorsed (Vice President )?(Kamala )?Harris"],
        )
    )
for cutoff in ["2022-11-29T00:00:00Z", "2022-12-08T00:00:00Z"]:
    out["homepage"].append(fetch("https://en.wikipedia.org/wiki/ChatGPT", cutoff, ["OpenAI", "chatbot"]))
mq = "Will the Federal Reserve cut interest rates in September 2024?"
out["market"].append(search(mq, "2024-09-11T00:00:00Z", mode="hybrid"))
out["market"].append(search(mq, None, mode="hybrid"))

R = pathlib.Path(__file__).with_name("results")
R.mkdir(exist_ok=True)
(R / "blog_examples.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
print(json.dumps(out, indent=1, ensure_ascii=False)[:6000])
