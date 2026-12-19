"""Offline tests for the as-of guarantees (no network)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from asof.archives.base import Capture, Snapshot, urlkey
from asof.archives.commoncrawl import ClusterIndex
from asof.config import Settings
from asof.fetcher import Fetcher
from asof.guard import scan
from asof.http import Http
from asof.index import Index
from asof.store import Store
from asof.timeutil import CutoffError, parse_cutoff, to_epoch

UTC = UTC
T = datetime(2026, 10, 1, 23, 50, tzinfo=UTC)
HTML = b"<html><head><title>%s</title></head><body><article><p>%s</p></article></body></html>"


def page(title: str, body: str) -> bytes:
    return HTML % (title.encode(), (body + " ").encode() * 40)


class FakeSource:
    """In-memory archive: url -> list of (ts, status, location|None, body)."""

    def __init__(self, name: str, data: dict[str, list[tuple]]):
        self.name = name
        self.data = {urlkey(u): (u, caps) for u, caps in data.items()}
        self.fetched: list[Capture] = []

    def handles(self, url):
        return True

    async def latest(self, url, cutoff, ok_only=False):
        u, caps = self.data.get(urlkey(url), (url, []))
        best = None
        for ts, status, loc, _ in caps:
            if ts > cutoff:
                continue
            if ok_only and not 200 <= status < 300:
                continue
            if best is None or ts > best.ts:
                best = Capture(self.name, u, ts, status, "text/html", None, loc)
        return best

    async def fetch(self, cap):
        self.fetched.append(cap)
        _, caps = self.data[urlkey(cap.url)]
        for ts, status, loc, body in caps:
            if ts == cap.ts:
                return Snapshot(cap, status, {"content-type": "text/html", **({"location": loc} if loc else {})}, body)
        raise AssertionError("fetch of unknown capture")


@pytest.fixture
def env(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, sources=["cc", "wayback"], discovery=[])
    for p in (s.blobs, s.cc_dir, s.index_path):
        p.mkdir(parents=True, exist_ok=True)
    store = Store(s.db_path, s.blobs)
    return s, store


def make_fetcher(s, store, sources):
    f = Fetcher(s, Http("test", 5), store)
    f.sources = {src.name: src for src in sources}
    return f


# ---- cutoff parsing ------------------------------------------------------------------------
def test_cutoff_requires_timezone():
    with pytest.raises(CutoffError):
        parse_cutoff("2026-10-01T00:00:00")
    with pytest.raises(CutoffError):
        parse_cutoff((datetime.now(UTC) + timedelta(days=1)).isoformat())
    assert parse_cutoff("2026-10-01T02:00:00+02:00") == datetime(2026, 10, 1, tzinfo=UTC)
    with pytest.raises(CutoffError):
        parse_cutoff("2020-01-01T00:00:00Z", max_lookback_days=365)


# ---- fetcher invariants --------------------------------------------------------------------
async def test_never_returns_capture_after_cutoff(env):
    s, store = env
    src = FakeSource(
        "wayback",
        {
            "https://ex.com/a": [
                (T - timedelta(days=3), 200, None, page("old", "before the vote")),
                (T + timedelta(minutes=1), 200, None, page("new", "after the vote result")),
            ]
        },
    )
    f = make_fetcher(s, store, [src])
    r = await f.fetch("https://ex.com/a", T)
    assert r.status == "ok" and r.capture_time <= T and "before the vote" in r.text
    assert all(c.ts <= T for c in src.fetched)


async def test_redirect_reresolved_against_cutoff(env):
    """Archived 301 at t1 -> target; target's only post-cutoff capture must NOT be served."""
    s, store = env
    src = FakeSource(
        "wayback",
        {
            "http://ex.com/old-news": [(T - timedelta(minutes=5), 301, "https://ex.com/news", b"")],
            "https://ex.com/news": [
                (T - timedelta(minutes=20), 200, None, page("news", "earlier front page")),
                (T + timedelta(minutes=1), 200, None, page("news", "LEAKED later front page")),
            ],
        },
    )
    f = make_fetcher(s, store, [src])
    r = await f.fetch("http://ex.com/old-news", T)
    assert r.status == "ok"
    assert "earlier front page" in r.text and "LEAKED" not in r.text
    assert r.capture_time == T - timedelta(minutes=20)
    assert r.redirects == ["https://ex.com/news"]


async def test_self_redirect_falls_back_to_2xx_capture(env):
    s, store = env
    src = FakeSource(
        "cc",
        {
            "https://ex.com/p": [
                (T - timedelta(days=10), 200, None, page("p", "good copy")),
                (T - timedelta(days=1), 301, "https://ex.com/p", b""),
            ]
        },
    )
    f = make_fetcher(s, store, [src])
    r = await f.fetch("https://ex.com/p", T)
    assert r.status == "ok" and "good copy" in r.text


async def test_newest_capture_across_archives_wins(env):
    s, store = env
    a = FakeSource("cc", {"https://ex.com/x": [(T - timedelta(days=30), 200, None, page("x", "cc copy"))]})
    b = FakeSource("wayback", {"https://ex.com/x": [(T - timedelta(days=2), 200, None, page("x", "wayback copy"))]})
    f = make_fetcher(s, store, [a, b])
    r = await f.fetch("https://ex.com/x", T)
    assert r.archive == "wayback" and "wayback copy" in r.text


async def test_no_capture_before_cutoff(env):
    s, store = env
    src = FakeSource("wayback", {"https://ex.com/new": [(T + timedelta(days=1), 200, None, page("n", "future"))]})
    f = make_fetcher(s, store, [src])
    r = await f.fetch("https://ex.com/new", T)
    assert r.status == "no_content" and r.content is None


# ---- index + version swap ------------------------------------------------------------------
def test_index_respects_cutoff_and_version_swap(env):
    s, store = env
    idx = Index(s.index_path, writable=True)

    def add(ts, text):
        store.insert_doc(
            url="https://ex.com/story",
            urlkey=urlkey("https://ex.com/story"),
            host="ex.com",
            source="cc",
            capture_ts=to_epoch(ts),
            status=200,
            mime="text/html",
            digest=None,
            title="Election story",
            published_ts=None,
            lang="en",
            kind="html",
            text=text,
            markdown=None,
            raw=None,
        )

    add(T - timedelta(days=5), "candidates prepare for the runoff election")
    add(T - timedelta(days=1), "runoff election campaign final week polls tight")
    add(T + timedelta(days=2), "runoff election winner declared Lula wins")
    assert idx.drain(store, 10_000) == 3
    idx.index.reload()
    hits = idx.search("runoff winner", to_epoch(T))
    rows = store.get_docs([d for _, d in hits])
    assert hits and all(rows[d].capture_ts <= to_epoch(T) for _, d in hits)
    latest = store.latest_version(urlkey("https://ex.com/story"), to_epoch(T))
    assert "final week" in store.text(latest)
    assert idx.search("winner declared", to_epoch(T + timedelta(days=3)))
    assert idx.search("runoff_winner", to_epoch(T))  # "_" must not become a phrase query (no positions)


# ---- v2 storage: packs, hashed keys, legacy refs -------------------------------------------
def test_store_packs_roundtrip_and_dedup(env):
    s, store = env
    store.packs.train_dict(
        [f"sample article number {i} about markets and rates".encode() * 20 for i in range(400)], size=4096
    )
    rows = [
        {
            "url": f"https://ex.com/a{i}",
            "urlkey": urlkey(f"https://ex.com/a{i}"),
            "source": "ccnews-hf",
            "capture_ts": 1_700_000_000 + i,
            "digest": "t:" + "ab" * 20,
            "title": f"T{i}",
            "text": f"body {i} " * 50,
        }
        for i in range(300)
    ]
    assert store.insert_many([dict(r) for r in rows]) == 300
    assert store.insert_many([dict(r) for r in rows]) == 0  # (ukh, capture_ts, source) dedup
    d = store.latest_version(urlkey("https://ex.com/a7"), 1_800_000_000)
    assert d.url == "https://ex.com/a7" and d.host == "ex.com" and isinstance(d.text_key, int)
    assert store.text(d) == "body 7 " * 50
    assert store.latest_digests([urlkey("https://ex.com/a7")])[urlkey("https://ex.com/a7")][1] == "t:" + "ab" * 20
    legacy = store.blobs.put(b"old layout text")  # v1 refs (blob file keys) still read
    assert store.get_bytes(legacy) == b"old layout text"


# ---- common crawl cluster index ------------------------------------------------------------
def test_cluster_idx_block_selection(tmp_path):
    p = tmp_path / "cluster.idx"
    p.write_text(
        "com,a)/ 20260101000000\tcdx-00000.gz\t0\t100\t1\n"
        "com,example)/news 20260101000000\tcdx-00000.gz\t100\t100\t2\n"
        "com,example)/news 20260301000000\tcdx-00000.gz\t200\t100\t3\n"
        "com,zzz)/ 20260101000000\tcdx-00001.gz\t0\t100\t4\n"
    )
    idx = ClusterIndex("X", p)
    blocks = idx.blocks_for("com,example)/news")
    offs = [(f, o) for f, o, _ in blocks]
    assert ("cdx-00000.gz", 0) in offs and ("cdx-00000.gz", 100) in offs and ("cdx-00000.gz", 200) in offs
    assert ("cdx-00001.gz", 0) not in offs
    assert idx.blocks_for("com,example)/newsroom")[0][1] in (100, 200)


# ---- leak guard ----------------------------------------------------------------------------
def test_guard_flags_post_cutoff_reporting():
    rep = scan("Results: On 27 October 2026 the court ruled. Then on November 3, 2026 it was appealed.", T)
    assert rep.suspicious and len(rep.later_dates) == 2
    rep2 = scan("The runoff will be held on 25 October 2026.", T)
    assert not rep2.suspicious and rep2.future_mentions == 1
    assert scan("x", T, published=T + timedelta(days=5)).published_after_cutoff


def test_store_concurrent_writes(env):
    """Regression: shared zstd compressor across threads segfaulted the API."""
    from concurrent.futures import ThreadPoolExecutor

    s, store = env

    def put(i):
        return store.insert_doc(
            url=f"https://ex.com/{i}",
            urlkey=urlkey(f"https://ex.com/{i}"),
            host="ex.com",
            source="cc",
            capture_ts=1_700_000_000 + i,
            status=200,
            mime="text/html",
            digest=None,
            title="t",
            published_ts=None,
            lang="en",
            kind="html",
            text=("word %d " % i) * 5000,
            markdown=("# md %d " % i) * 5000,
            raw=None,
        )

    with ThreadPoolExecutor(16) as ex:
        ids = list(ex.map(put, range(400)))
    assert len(set(ids)) == 400
    rows = store.get_docs(ids[:5])
    assert all(store.text(r).startswith("word") for r in rows.values())


async def test_ssrf_guard_blocks_internal_targets():
    from asof.netguard import BlockedURL, check_url

    for bad in [
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/",
        "http://[::1]/",
        "file:///etc/passwd",
        "http://user:pw@example.com/",
        "http://localhost:8080/",
    ]:
        with pytest.raises(BlockedURL):
            await check_url(bad)


def test_provider_text_with_later_dates_is_untrusted():
    """Keenable-style result: stamped before the cutoff, text shows a later resolution."""
    rep = scan(
        "Will X win the 2026 Ballon d'Or? Status | Resolution date ... Resolved | October 31, 2026",
        datetime(2026, 10, 20, tzinfo=UTC),
        None,
        slack_days=0,
    )
    assert rep.later_dates or rep.future_mentions


def test_outcome_markers():
    from asof.guard import OUTCOME_MARKERS

    assert OUTCOME_MARKERS.search("Will X win? Resolved · No Geopolitics")
    assert not OUTCOME_MARKERS.search("The market opens Monday")
