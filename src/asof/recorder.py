"""Forward recorder: our own timestamped captures, for sites public archives don't cover.

Some major publishers block Common Crawl and are excluded from the Wayback Machine (e.g. The
Guardian, verified 2026-12), so the only way to answer "as of" questions about them is to
capture them ourselves, continuously, from now on. Two feeds:

  * seeds: URLs re-captured every N minutes (front pages, section pages, feeds);
  * GDELT: every 15 minutes, new article URLs from GDELT's event export, captured once.

Captures are stored as source "asof" with capture_ts = fetch time; robots.txt is honoured.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from .archives.base import urlkey
from .config import Settings
from .extract import extract
from .http import Http, HttpError
from .netguard import BlockedURL, check_url
from .store import Store
from .timeutil import to_epoch, utcnow

log = logging.getLogger(__name__)
GDELT_LAST = "http://data.gdeltproject.org/gdeltv2/lastupdate.txt"


class Robots:
    def __init__(self, http: Http, agent: str):
        self.http = http
        self.agent = agent
        self.cache: dict[str, tuple[float, RobotFileParser | None]] = {}

    async def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        hit = self.cache.get(origin)
        if not hit or time.time() - hit[0] > 86400:
            rp: RobotFileParser | None = RobotFileParser()
            try:
                resp = await self.http.get(origin + "/robots.txt", retries=1, ok_statuses=(401, 403, 404, 410))
                if resp.status_code in (401, 403):
                    rp.disallow_all = True
                elif resp.status_code >= 400:
                    rp = None  # no robots.txt: everything allowed
                else:
                    rp.parse(resp.text.splitlines())
            except HttpError:
                rp = None
            self.cache[origin] = hit = (time.time(), rp)
        rp = hit[1]
        return True if rp is None else rp.can_fetch(self.agent, url)


class Recorder:
    def __init__(
        self,
        s: Settings,
        http: Http,
        store: Store,
        seeds_file: Path | None,
        gdelt: bool,
        concurrency: int = 32,
        seed_interval_min: int = 60,
    ):
        self.s = s
        self.http = http
        self.store = store
        self.seeds_file = seeds_file
        self.gdelt = gdelt
        self.queue: asyncio.Queue[tuple[str, bool]] = asyncio.Queue(maxsize=200_000)
        self.concurrency = concurrency
        self.seed_interval = seed_interval_min * 60
        self.robots = Robots(http, s.user_agent.split("/")[0])
        self.stats = {"captured": 0, "skipped_robots": 0, "errors": 0, "dupes": 0}
        self._gdelt_last = ""

    async def run(self) -> None:
        workers = [asyncio.create_task(self._worker()) for _ in range(self.concurrency)]
        tasks = [asyncio.create_task(self._seed_loop())]
        if self.gdelt:
            tasks.append(asyncio.create_task(self._gdelt_loop()))
        tasks.append(asyncio.create_task(self._report_loop()))
        await asyncio.gather(*tasks, *workers)

    async def _report_loop(self):
        while True:
            await asyncio.sleep(60)
            log.info("recorder: %s queue=%d", self.stats, self.queue.qsize())

    async def _seed_loop(self) -> None:
        while True:
            if self.seeds_file and self.seeds_file.exists():
                for line in self.seeds_file.read_text().splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        await self.queue.put((line, True))
            await asyncio.sleep(self.seed_interval)

    async def _gdelt_loop(self) -> None:
        while True:
            try:
                txt = (await self.http.get(GDELT_LAST, retries=2)).text
                export = next((l.split()[-1] for l in txt.splitlines() if l.endswith(".export.CSV.zip")), None)
                if export and export != self._gdelt_last:
                    self._gdelt_last = export
                    data = (await self.http.get(export, retries=2)).content
                    urls = _gdelt_urls(data)
                    log.info("gdelt: %d new article urls", len(urls))
                    for u in urls:
                        if self.queue.full():
                            break
                        await self.queue.put((u, False))
            except Exception as e:
                log.warning("gdelt feed error: %r", e)
            await asyncio.sleep(300)

    async def _worker(self) -> None:
        while True:
            url, recapture = await self.queue.get()
            try:
                await self.capture(url, recapture)
            except Exception as e:
                self.stats["errors"] += 1
                log.debug("capture failed %s: %r", url, e)
            finally:
                self.queue.task_done()

    async def capture(self, url: str, recapture: bool) -> int | None:
        key = urlkey(url)
        if not recapture:
            existing = await self.store.run(self.store.latest_version, key, to_epoch(utcnow()))
            if existing is not None:
                self.stats["dupes"] += 1
                return None
        if not await self.robots.allowed(url):
            self.stats["skipped_robots"] += 1
            return None
        try:
            await check_url(url)
            resp = await self.http.get(url, retries=1, max_bytes=self.s.max_payload_bytes)
            hops = 0
            while 300 <= resp.status_code < 400 and hops < self.s.max_redirects and resp.headers.get("location"):
                nxt = str(resp.next_request.url) if resp.next_request else resp.headers["location"]
                await check_url(nxt)
                resp = await self.http.get(nxt, retries=1, max_bytes=self.s.max_payload_bytes)
                hops += 1
        except BlockedURL:
            self.stats["errors"] += 1
            return None
        now = utcnow()  # stamped after the body arrived
        if resp.status_code != 200:
            self.stats["errors"] += 1
            return None
        final = str(resp.url)
        ct = resp.headers.get("content-type", "")
        ex = await asyncio.to_thread(extract, resp.content, ct.split(";")[0], final, now, ct, True)
        if not ex.text or len(ex.text) < 100:
            return None
        doc_id = await self.store.run(
            self.store.insert_doc,
            url=final,
            urlkey=urlkey(final),
            host=urlsplit(final).hostname,
            source="asof",
            capture_ts=to_epoch(now),
            status=200,
            mime=ct.split(";")[0],
            digest=None,
            title=ex.title,
            published_ts=to_epoch(ex.published),
            lang=ex.lang,
            kind=ex.kind,
            text=ex.text,
            markdown=ex.markdown,
            raw=resp.content if self.s.store_raw else None,
        )
        if urlkey(final) != key:  # record the redirect source too, so the original URL resolves
            await self.store.run(
                self.store.insert_doc,
                url=url,
                urlkey=key,
                host=urlsplit(url).hostname,
                source="asof",
                capture_ts=to_epoch(now),
                status=200,
                mime=ct.split(";")[0],
                digest=None,
                title=ex.title,
                published_ts=to_epoch(ex.published),
                lang=ex.lang,
                kind=ex.kind,
                text=ex.text,
                markdown=ex.markdown,
                raw=None,
            )
        self.stats["captured"] += 1
        return doc_id


def _gdelt_urls(zipped: bytes) -> list[str]:
    out, seen = [], set()
    with zipfile.ZipFile(io.BytesIO(zipped)) as z:
        name = z.namelist()[0]
        with z.open(name) as f:
            for row in csv.reader(io.TextIOWrapper(f, "utf-8", errors="replace"), delimiter="\t"):
                if not row:
                    continue
                u = row[-1].strip()
                if u.startswith("http") and u not in seen:
                    seen.add(u)
                    out.append(u)
    return out
