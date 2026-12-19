from prometheus_client import Counter, Histogram

HTTP_REQUESTS = Counter("asof_upstream_requests_total", "Upstream HTTP requests", ["host", "status"])
FETCH_RESULTS = Counter("asof_fetch_results_total", "As-of fetch outcomes", ["status", "archive"])
SEARCH_LATENCY = Histogram(
    "asof_search_seconds", "Search latency", ["mode"], buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32)
)
FETCH_LATENCY = Histogram("asof_fetch_seconds", "Fetch latency per URL", buckets=(0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32))
LEAK_DROPS = Counter("asof_leak_guard_drops_total", "Results dropped by the leak guard", ["reason"])
INDEXED_DOCS = Counter("asof_indexed_docs_total", "Documents written to the full-text index")
