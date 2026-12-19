"""Recompute Perplexity metric 1 (share of returned pages with a publication date) on saved leak_eval results,
using the dates now in the store (after `asof.ingest.pubdates apply`). Same pages, same queries; only the date
lookup changes. A page's date = guard.row_date (stored published_ts, else head_date) of the exact stored version.

    python eval/redate_pages.py eval/results/polymarket_index_asof_n100_s1_full_norerank.json [...]
Writes eval/results/redate_pages.json.
"""

import datetime as dt
import json
import math
import pathlib
import sys

from asof.archives.base import urlkey
from asof.config import get_settings
from asof.guard import row_date
from asof.store import Store

R = pathlib.Path(__file__).with_name("results")
_s = get_settings()
st = Store(_s.db_path, _s.blobs)


def wilson(k, n, z=1.96):
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    m = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(100 * (m - h), 2), round(100 * (m + h), 2)]


out = {}
for f in sys.argv[1:]:
    r = json.load(open(f))
    pages = [p for row in r["rows"] for p in row["results"]]
    before = sum(1 for p in pages if p["date"])
    after = 0
    missing = 0
    by_src = {}
    for p in pages:
        cap = int(dt.datetime.fromisoformat(p["capture_time"].replace("Z", "+00:00")).timestamp())
        row = st.find_doc(urlkey(p["url"]), p["archive"], cap)
        if row is None:
            missing += 1
            has = bool(p["date"])
        else:
            has = row_date(row, st.text(row)) is not None
        after += has
        s = by_src.setdefault(p["archive"], [0, 0])
        s[0] += 1
        s[1] += has
    out[pathlib.Path(f).name] = {
        "pages": len(pages),
        "with_date_before_pct": round(100 * before / len(pages), 2),
        "with_date_after_pct": round(100 * after / len(pages), 2),
        "after_ci95": wilson(after, len(pages)),
        "pages_not_found_in_store": missing,
        "by_archive_after_pct": {k: {"pages": v[0], "pct": round(100 * v[1] / v[0], 1)} for k, v in by_src.items()},
    }
(R / "redate_pages.json").write_text(json.dumps(out, indent=1))
print(json.dumps(out, indent=1))
