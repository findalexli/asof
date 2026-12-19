"""Validate guard.head_date (publication date from the top of the stored text) on Atlantic CC-NEWS docs.

Random docs by id (source='ccnews-atl'). Reference: the date written in the URL (published_ts, set at ingest only
when the URL carries /YYYY/MM/DD/ or YYYY-MM-DD). Reports coverage on all sampled docs, and agreement with the URL
date (same day, within 1 day, within 7 days) on docs that have one.

    ASOF_DATA_DIR=... python eval/text_dates.py --n 5000 --seed 0 [--show 20]
Writes eval/results/text_dates_<pick>_<head_chars>.json.
"""

import argparse
import datetime as dt
import json
import pathlib
import random
import sqlite3

from asof.config import get_settings
from asof.guard import head_date
from asof.store import Store

ap = argparse.ArgumentParser()
ap.add_argument("--n", type=int, default=5000)
ap.add_argument("--seed", type=int, default=0)
ap.add_argument("--show", type=int, default=0, help="print this many disagreements (URL date vs text date)")
ap.add_argument("--pick", default="latest", choices=["latest", "first"])
ap.add_argument("--head-chars", type=int, default=1200)
a = ap.parse_args()
R = pathlib.Path(__file__).with_name("results")
s = get_settings()
st = Store(s.db_path, s.blobs)
c = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
lo, hi = c.execute("SELECT min(id), max(id) FROM docs WHERE source='ccnews-atl'").fetchone()
rng = random.Random(a.seed)
ids: list[int] = []
while len(ids) < a.n:
    i = rng.randint(lo, hi)
    r = c.execute("SELECT source FROM docs WHERE id=?", (i,)).fetchone()
    if r and r[0] == "ccnews-atl" and i not in ids:
        ids.append(i)
rows = st.get_docs(ids)
n = found = with_url = agree0 = agree1 = agree7 = found_url = 0
lag_days, shown = [], 0
for i in ids:
    d = rows.get(i)
    if d is None:
        continue
    n += 1
    cap = dt.datetime.fromtimestamp(d.capture_ts, dt.UTC)
    hd = head_date(st.text(d), cap, a.head_chars, a.pick)
    found += hd is not None
    if hd is not None:
        lag_days.append((cap - hd).days)
    if d.published_ts is None:
        continue
    with_url += 1
    if hd is None:
        continue
    found_url += 1
    diff = abs((hd - dt.datetime.fromtimestamp(d.published_ts, dt.UTC)).days)
    agree0 += diff == 0
    agree1 += diff <= 1
    agree7 += diff <= 7
    if diff > 1 and shown < a.show:
        shown += 1
        print(
            f"URL {dt.datetime.utcfromtimestamp(d.published_ts):%Y-%m-%d} text {hd:%Y-%m-%d} cap {cap:%Y-%m-%d} {d.url[:100]}"
        )
lag_days.sort()
q = lambda p: lag_days[int(p * (len(lag_days) - 1))] if lag_days else None  # noqa: E731
out = {
    "args": vars(a),
    "n": n,
    "text_date_found": found,
    "text_date_found_pct": round(100 * found / n, 1),
    "url_date_present": with_url,
    "url_date_pct": round(100 * with_url / n, 1),
    "any_date_pct": None,
    "on_url_dated": {
        "n": with_url,
        "text_date_found": found_url,
        "same_day": agree0,
        "within_1d": agree1,
        "within_7d": agree7,
        "within_1d_pct_of_found": round(100 * agree1 / max(1, found_url), 1),
    },
    "capture_minus_text_date_days": {"p50": q(0.5), "p90": q(0.9), "p99": q(0.99)},
}
# Coverage if we use URL date first, else text date.
both = sum(
    1
    for i in ids
    if i in rows
    and (
        rows[i].published_ts is not None
        or head_date(st.text(rows[i]), dt.datetime.fromtimestamp(rows[i].capture_ts, dt.UTC), a.head_chars, a.pick)
        is not None
    )
)
out["any_date_pct"] = round(100 * both / n, 1)
(R / f"text_dates_{a.pick}_{a.head_chars}.json").write_text(json.dumps(out, indent=1))
print(json.dumps(out, indent=1))
