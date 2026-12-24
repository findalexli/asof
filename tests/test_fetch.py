"""Fetch against fake archives: nothing saved after the cutoff may come back, by any route."""

from datetime import UTC, datetime, timedelta

import pytest
from asof.archives import ArchiveError, Body, Capture, urlkey, usable
from asof.cache import Cache
from asof.fetch import Fetcher
from asof.net import BlockedURL, check_public
from asof.times import CutoffError, parse_cutoff

T = datetime(2026, 10, 1, 12, tzinfo=UTC)


def ago(**kw):
    return T - timedelta(**kw)


def html(text):
    return f"<html><head><title>t</title></head><body><article><p>{text}. {'More words here. ' * 30}</p></article></body></html>"


class FakeArchive:
    def __init__(self, name, copies, broken=False):
        """copies: {url: [(time, body or redirect target)]}"""
        self.name, self.broken = name, broken
        self.copies = {urlkey(u): (u, c) for u, c in copies.items()}

    async def latest(self, url, cutoff, ok_only=False):
        if self.broken:
            raise ArchiveError(f"{self.name} is down")
        original, copies = self.copies.get(urlkey(url), (url, []))
        found = [
            Capture(
                self.name,
                original,
                t,
                301 if x.startswith("http") else 200,
                x if x.startswith("http") else None,
            )
            for t, x in copies
            if t <= cutoff and usable(301 if x.startswith("http") else 200, ok_only)
        ]
        return max(found, key=lambda c: c.time, default=None)

    async def read(self, capture):
        _, copies = self.copies[urlkey(capture.url)]
        return Body(html(dict(copies)[capture.time]).encode())


@pytest.fixture
def fetch(tmp_path):
    async def run(url, *archives, fast=False):
        return await Fetcher(None, archives, Cache(tmp_path / "cache.db")).fetch(url, T, fast)

    return run


async def test_a_copy_saved_after_the_cutoff_is_never_used(fetch):
    copies = {"https://x.com/a": [(ago(days=3), "before the vote"), (ago(minutes=-1), "after the vote")]}
    r = await fetch("https://x.com/a", FakeArchive("wayback", copies))
    assert r.status == "ok" and "before the vote" in r.content and r.capture_time < "2026-10-01T12"
    only_later = {"https://x.com/b": [(ago(minutes=-1), "after")]}
    assert (await fetch("https://x.com/b", FakeArchive("wayback", only_later))).status == "no_content"


async def test_a_redirect_target_is_resolved_against_the_cutoff_too(fetch):
    copies = {
        "https://x.com/old": [(ago(minutes=5), "https://x.com/news")],
        "https://x.com/news": [(ago(hours=2), "earlier front page"), (ago(minutes=-1), "later front page")],
    }
    r = await fetch("https://x.com/old", FakeArchive("wayback", copies))
    assert "earlier front page" in r.content and r.redirects == ["https://x.com/news"]


async def test_a_redirect_to_itself_falls_back_to_the_last_page_with_content(fetch):
    copies = {"https://x.com/p": [(ago(days=9), "the page"), (ago(days=1), "https://www.x.com/p")]}
    assert "the page" in (await fetch("http://x.com/p", FakeArchive("commoncrawl", copies))).content


async def test_the_newest_copy_across_archives_wins(fetch):
    a = FakeArchive("commoncrawl", {"https://x.com": [(ago(days=30), "older copy")]})
    b = FakeArchive("wayback", {"https://x.com": [(ago(days=2), "newer copy")]})
    assert (await fetch("https://x.com", a, b)).archive == "wayback"
    assert (await fetch("https://x.com", a, b, fast=True)).archive == "commoncrawl"


async def test_an_archive_that_is_down_is_an_error_not_an_absence(fetch):
    down, empty = FakeArchive("wayback", {}, broken=True), FakeArchive("commoncrawl", {})
    assert (await fetch("https://x.com", down, empty)).status == "error"
    assert (await fetch("https://x.com", empty)).status == "no_content"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://localhost:8080/",
        "http://user:pw@example.com/",
        "file:///etc/passwd",
    ],
)
async def test_live_fetch_refuses_private_addresses(url):
    with pytest.raises(BlockedURL):
        await check_public(url)


def test_cutoffs():
    assert parse_cutoff("2026-10-01T02:00:00+02:00") == datetime(2026, 10, 1, tzinfo=UTC)
    for bad in ("2026-10-01T00:00:00", "yesterday", (datetime.now(UTC) + timedelta(days=1)).isoformat()):
        with pytest.raises(CutoffError):
            parse_cutoff(bad)
