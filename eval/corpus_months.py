"""Documents per capture month and source, and the share with a publication date: the corpus-coverage figure.

    python eval/corpus_months.py        # uses the configured store; one full scan (minutes at 200M rows)
Writes eval/results/corpus_months.json.
"""

import json
import pathlib
import sqlite3

from asof.config import get_settings

R = pathlib.Path(__file__).with_name("results")
c = sqlite3.connect(f"file:{get_settings().db_path}?mode=ro", uri=True)
rows = c.execute(
    "SELECT strftime('%Y-%m', capture_ts, 'unixepoch') AS m, source, COUNT(*), COUNT(published_ts) "
    "FROM docs WHERE source IN ('ccnews-atl', 'ccnews-hf') GROUP BY m, source ORDER BY m"
).fetchall()
out = [{"month": m, "source": s, "docs": n, "dated": d} for m, s, n, d in rows]
R.mkdir(exist_ok=True)
(R / "corpus_months.json").write_text(json.dumps(out, indent=1))
print(len(out), "rows")
