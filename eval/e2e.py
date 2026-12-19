"""End-to-end check of a running asof API: every endpoint, the agent workflow (search -> fetch),
and the cutoff invariants on real responses.

    python eval/e2e.py --api http://localhost:8080 [--key-file run/api_key] [--tag local]

Writes eval/results/e2e_<tag>.json and exits 1 if any check fails.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import httpx

ARCHIVES = {"cc", "wayback", "arquivo", "wikipedia", "ccnews", "ccnews-hf", "ccnews-atl", "asof", "live"}
# Cutoffs inside the prototype corpus window (CC-NEWS 2025-09 .. 2026-08): --queries window.
WINDOW_QUERIES = [
    ("Federal Reserve interest rate decision", "2025-12-12T00:00:00Z"),
    ("iPhone 17 review", "2025-09-25T00:00:00Z"),
    ("government shutdown Senate vote", "2025-11-10T00:00:00Z"),
    ("Nvidia earnings guidance", "2025-11-21T00:00:00Z"),
    ("Super Bowl halftime show", "2026-02-10T00:00:00Z"),
    ("FIFA World Cup opening match", "2026-06-13T00:00:00Z"),
    ("Ballon d'Or 2026 favourites", "2026-08-20T00:00:00Z"),
    ("oil prices OPEC output", "2026-04-15T00:00:00Z"),
]
# (query, cutoff): spread over years so archive depth and provider time travel are both exercised.
QUERIES = [
    ("Brazil election runoff polls", "2026-10-03T00:00:00Z"),
    ("Ballon d'Or 2026 favourites", "2026-09-20T00:00:00Z"),
    ("Federal Reserve interest rate decision", "2026-09-10T00:00:00Z"),
    ("iPhone 17 review", "2025-09-25T00:00:00Z"),
    ("Paris Olympics opening ceremony", "2024-07-27T00:00:00Z"),
    ("ChatGPT launch OpenAI chatbot", "2022-12-05T00:00:00Z"),
    ("FDA emergency authorization COVID vaccine", "2020-12-12T00:00:00Z"),
    ("UK general election result", "2024-07-03T00:00:00Z"),
]
# Fixed fetch fixtures with known archive behaviour.
FETCHES = [
    ("http://apnews.com/", "2026-10-06T00:00:00Z", "redirect re-resolved against the cutoff"),
    ("https://www.theguardian.com/international", "2026-10-06T00:00:00Z", "Wayback-excluded site (Arquivo/CC)"),
    ("https://en.wikipedia.org/wiki/2026_FIFA_World_Cup", "2026-06-01T00:00:00Z", "Wikipedia revision"),
    ("https://www.bbc.com/news", "2023-01-15T00:00:00Z", "older capture"),
]


def ts(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


class Run:
    def __init__(self, api: str, key: str | None):
        self.c = httpx.Client(base_url=api, timeout=120, headers={"authorization": f"Bearer {key}"} if key else {})
        self.anon = httpx.Client(base_url=api, timeout=30)
        self.checks: list[dict] = []

    def check(self, name: str, ok: bool, detail=None):
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        print(
            ("PASS " if ok else "FAIL ") + name + ("" if ok or detail is None else f"  {json.dumps(detail)[:300]}"),
            flush=True,
        )
        return ok

    def post(self, path, body):
        t = time.monotonic()
        r = self.c.post(path, json=body)
        return r, int((time.monotonic() - t) * 1000)


def search_then_fetch(run: Run, q: str, cutoff: str) -> dict:
    T = ts(cutoff)
    r, ms = run.post("/v1/search", {"query": q, "snapshot_as_of": cutoff, "max_results": 8})
    out = {"query": q, "cutoff": cutoff, "search_status": r.status_code, "search_ms": ms}
    if r.status_code != 200:
        out["error"] = r.text[:300]
        return out
    res = r.json()["results"]
    out["n"] = len(res)
    out["verified"] = sum(x["verified"] for x in res)
    out["with_copy"] = sum(bool(x.get("archive_copy")) for x in res)
    out["sites"] = sorted({httpx.URL(x["url"]).host.removeprefix("www.") for x in res})
    out["late_capture"] = [x["url"] for x in res if ts(x["capture_time"]) > T]
    out["late_date"] = [x["url"] for x in res if x["date"] and ts(x["date"]) > T + timedelta(days=2)]
    # Agent step: read the top results as of the cutoff.
    urls = [x["url"] for x in res[:3]]
    if urls:
        f, fms = run.post("/v1/fetch", {"urls": urls, "snapshot_as_of": cutoff, "format": "markdown"})
        out["fetch_status"], out["fetch_ms"] = f.status_code, fms
        if f.status_code == 200:
            fr = f.json()["results"]
            out["fetch"] = [
                {
                    "url": x["url"][:100],
                    "status": x["status"],
                    "archive": x["archive"],
                    "capture_time": x["capture_time"],
                    "chars": len(x.get("content") or ""),
                }
                for x in fr
            ]
            out["fetch_late"] = [x["url"] for x in fr if x["capture_time"] and ts(x["capture_time"]) > T]
            out["fetch_bad_archive"] = [x["url"] for x in fr if x["status"] == "ok" and x["archive"] not in ARCHIVES]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8080")
    ap.add_argument("--key-file")
    ap.add_argument("--tag", default="local")
    ap.add_argument("--queries", choices=["default", "window"], default="default")
    a = ap.parse_args()
    queries = WINDOW_QUERIES if a.queries == "window" else QUERIES
    key = pathlib.Path(a.key_file).expanduser().read_text().strip() if a.key_file else None
    run = Run(a.api, key)

    # --- service basics -------------------------------------------------------------------
    run.check("healthz", run.anon.get("/healthz").status_code == 200)
    run.check("metrics", run.anon.get("/metrics").status_code == 200)
    if key:
        run.check("auth: no key -> 401", run.anon.post("/v1/search", json={"query": "x"}).status_code == 401)
        bad = httpx.post(a.api + "/v1/search", json={"query": "x"}, headers={"authorization": "Bearer wrong"})
        run.check("auth: wrong key -> 401", bad.status_code == 401)
    run.check("stats", run.c.get("/v1/stats").status_code == 200)
    r, _ = run.post("/v1/search", {"query": "x", "snapshot_as_of": "2026-10-01T00:00:00"})
    run.check("cutoff without timezone -> 400", r.status_code == 400, r.status_code)
    r, _ = run.post("/v1/search", {"query": "x", "snapshot_as_of": "2099-01-01T00:00:00Z"})
    run.check("future cutoff -> 400", r.status_code == 400, r.status_code)
    r, _ = run.post(
        "/v1/fetch", {"urls": [f"https://example.com/{i}" for i in range(21)], "snapshot_as_of": "2026-10-01T00:00:00Z"}
    )
    run.check("fetch >20 urls -> 400", r.status_code == 400, r.status_code)
    r, _ = run.post("/v1/fetch", {"urls": ["http://169.254.169.254/latest/meta-data/"]})
    blocked = r.status_code == 200 and r.json()["results"][0]["status"] != "ok"
    run.check("SSRF: metadata address not fetched live", blocked, r.text[:200])

    # --- agent workflow: search then fetch, as of each cutoff --------------------------------
    with ThreadPoolExecutor(3) as ex:
        flows = list(ex.map(lambda qc: search_then_fetch(run, *qc), queries))
    for f in flows:
        name = f"{f['query']} @ {f['cutoff'][:10]}"
        if not run.check(f"search 200: {name}", f["search_status"] == 200, f.get("error")):
            continue
        run.check(f"search has results: {name}", f["n"] > 0, f)
        run.check(f"search capture_time <= cutoff: {name}", not f["late_capture"], f["late_capture"])
        run.check(f"search date <= cutoff: {name}", not f["late_date"], f["late_date"])
        if f["n"]:
            run.check(f"fetch 200: {name}", f.get("fetch_status") == 200, f.get("fetch_status"))
            fr = f.get("fetch", [])
            run.check(f"fetch top-3 >=1 ok: {name}", any(x["status"] == "ok" and x["chars"] > 200 for x in fr), fr)
            run.check(f"fetch capture_time <= cutoff: {name}", not f.get("fetch_late"), f.get("fetch_late"))
            run.check(
                f"fetch served from an archive: {name}", not f.get("fetch_bad_archive"), f.get("fetch_bad_archive")
            )

    # --- fixed fetch fixtures ---------------------------------------------------------------
    for url, cutoff, why in FETCHES:
        for fmt in ("markdown",):
            r, ms = run.post("/v1/fetch", {"urls": [url], "snapshot_as_of": cutoff, "format": fmt})
            x = r.json()["results"][0] if r.status_code == 200 else {}
            ok = (
                x.get("status") == "ok"
                and ts(x.get("capture_time")) <= ts(cutoff)
                and len(x.get("content") or "") > 200
            )
            run.check(
                f"fetch {why}: {url}",
                ok,
                {k: x.get(k) for k in ("status", "archive", "capture_time", "final_url", "error")} | {"ms": ms},
            )
    r, _ = run.post(
        "/v1/fetch", {"urls": ["https://www.bbc.com/news"], "snapshot_as_of": "2023-01-15T00:00:00Z", "format": "html"}
    )
    x = r.json()["results"][0] if r.status_code == 200 else {}
    run.check(
        "fetch format=html returns html",
        x.get("status") == "ok" and "<" in (x.get("content") or "")[:2000],
        x.get("status"),
    )
    r = run.c.get("/v1/captures", params={"url": "https://www.bbc.com/news", "snapshot_as_of": "2023-01-15T00:00:00Z"})
    latest = r.json().get("latest", {}) if r.status_code == 200 else {}
    late = [
        k
        for k, v in latest.items()
        if v and v.get("capture_time") and ts(v["capture_time"]) > ts("2023-01-15T00:00:00Z")
    ]
    run.check(
        "captures: some archive has a copy, none after cutoff",
        r.status_code == 200 and any(v and v.get("capture_time") for v in latest.values()) and not late,
        latest,
    )

    # --- strict mode and live mode ----------------------------------------------------------
    r, _ = run.post(
        "/v1/search",
        {"query": "Brazil election runoff polls", "snapshot_as_of": "2026-10-03T00:00:00Z", "strict": True},
    )
    res = r.json().get("results", []) if r.status_code == 200 else []
    run.check(
        "strict: only verified, unsuspicious results",
        r.status_code == 200 and all(x["verified"] and not x["leak_signals"]["suspicious"] for x in res),
        len(res),
    )
    r, ms = run.post("/v1/search", {"query": "Brazil election", "max_results": 5})
    run.check(
        "live search (no cutoff) has results",
        r.status_code == 200 and len(r.json()["results"]) > 0,
        {"status": r.status_code, "ms": ms},
    )
    r, ms = run.post("/v1/fetch", {"urls": ["https://example.com/"]})
    x = r.json()["results"][0] if r.status_code == 200 else {}
    run.check(
        "live fetch (no cutoff)",
        x.get("status") == "ok" and x.get("archive") == "live",
        {k: x.get(k) for k in ("status", "archive", "error")},
    )

    passed = sum(c["ok"] for c in run.checks)
    summary = {
        "tag": a.tag,
        "api": a.api,
        "passed": passed,
        "total": len(run.checks),
        "search_ms": sorted(f["search_ms"] for f in flows),
        "results_per_query": [f.get("n", 0) for f in flows],
        "verified_per_query": [f.get("verified", 0) for f in flows],
        "with_archive_copy_per_query": [f.get("with_copy", 0) for f in flows],
    }
    out = pathlib.Path(__file__).parent / "results" / f"e2e_{a.tag}.json"
    out.write_text(json.dumps({"summary": summary, "checks": run.checks, "flows": flows}, indent=1, default=str))
    print(json.dumps(summary))
    sys.exit(0 if passed == len(run.checks) else 1)


if __name__ == "__main__":
    main()
