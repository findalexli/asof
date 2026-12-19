"""Revision history of one Wikipedia article around an event (for the launch post's mechanism figure).

Every revision is a version with its own timestamp; an as-of fetch must return the newest one saved at or before
the cutoff. Source: the public MediaWiki API (timestamps and sizes only, no text).

    python eval/blog_revisions.py
Writes eval/results/blog_revisions.json.
"""

import json
import pathlib

import httpx

TITLE = "Joe_Biden_2024_presidential_campaign"
START, END = "2024-07-18T00:00:00Z", "2024-07-24T00:00:00Z"
params = {
    "action": "query",
    "prop": "revisions",
    "titles": TITLE,
    "rvprop": "ids|timestamp|size",
    "rvstart": START,
    "rvend": END,
    "rvdir": "newer",
    "rvlimit": "max",
    "format": "json",
    "formatversion": "2",
}
revs = []
with httpx.Client(headers={"user-agent": "open-timetravel-eval/0.1"}, timeout=60) as c:
    while True:
        d = c.get("https://en.wikipedia.org/w/api.php", params=params).json()
        revs += d["query"]["pages"][0].get("revisions", [])
        if "continue" not in d:
            break
        params.update(d["continue"])
out = {
    "title": TITLE,
    "start": START,
    "end": END,
    "revisions": [{"ts": r["timestamp"], "size": r["size"]} for r in revs],
}
R = pathlib.Path(__file__).with_name("results")
(R / "blog_revisions.json").write_text(json.dumps(out, indent=1))
print(len(revs), "revisions", revs[0]["timestamp"] if revs else "", revs[-1]["timestamp"] if revs else "")
