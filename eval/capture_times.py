"""Is the start of the next news file a safe capture time for Atlantic pages?

ccnews2024plus has the exact time each page was saved. For pages in both datasets, this compares that time
with the one ingest/atlantic.py assigns.

    python eval/capture_times.py 2026-08
"""

import json
import sys
from pathlib import Path

from asof._engine import url_key
from asof.ingest import atlantic, ccnews2024plus


def main(month: str):
    exact: dict[str, list[int]] = {}
    for url, _, saved, _ in ccnews2024plus.rows(month, 1):
        exact.setdefault(url_key(url), []).append(saved)
    late = []
    for url, _, assigned, _ in atlantic.rows(month, 8):
        for saved in exact.get(url_key(url), []):
            if abs(assigned - saved) < 3 * 86400:  # otherwise it is another visit to the same page
                late.append(assigned - saved)
    late.sort()
    out = {
        "month": month,
        "pages": len(late),
        "assigned_too_early": sum(x < 0 for x in late),
        "earliest_hours": round(late[0] / 3600, 1),
        "median_hours_late": round(late[len(late) // 2] / 3600, 1),
    }
    (Path(__file__).parent / "results/capture_times.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main(sys.argv[1])
