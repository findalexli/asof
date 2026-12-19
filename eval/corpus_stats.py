"""Corpus summary of a store: documents, capture-time range and share with a publication date, per source.

One full scan of the docs table (minutes at 200M rows).

    python eval/corpus_stats.py        # uses the configured store ($ASOF_DATA_DIR)
Writes eval/results/corpus_stats.json.
"""

import datetime as dt
import json
import pathlib
import sqlite3

from asof.config import get_settings

R = pathlib.Path(__file__).with_name("results")
c = sqlite3.connect(f"file:{get_settings().db_path}?mode=ro", uri=True)
rows = c.execute(
    "SELECT source, COUNT(*), MIN(capture_ts), MAX(capture_ts), COUNT(published_ts) FROM docs GROUP BY source"
).fetchall()


def day(ts):
    return dt.datetime.fromtimestamp(ts, dt.UTC).date().isoformat() if ts else None


out = {
    "sources": {
        s: {
            "docs": n,
            "first_capture": day(lo),
            "last_capture": day(hi),
            "pct_with_published_date": round(100 * p / n, 1),
        }
        for s, n, lo, hi, p in rows
    },
    "total_docs": sum(r[1] for r in rows),
}
R.mkdir(exist_ok=True)
(R / "corpus_stats.json").write_text(json.dumps(out, indent=1))
print(json.dumps(out, indent=1))
