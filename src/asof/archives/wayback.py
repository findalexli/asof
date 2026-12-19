"""Internet Archive Wayback Machine source (CDX API + raw `id_` replay).

Leak notes (verified against live Wayback behaviour, 2026-12):
* `warc/revisit` rows (statuscode "-") inherit the status of the earlier record with the same
  digest; that can be a 301, so revisits are resolved through the digest, never assumed 200.
* `to=YYYYMMDD` is inclusive of the whole day; we always pass 14 digits and re-check client-side.
* Requesting an archived 3xx capture makes Wayback answer 302 -> "found capture at <ts>", which can
  be a capture *after* the cutoff. We never follow Wayback redirects; the caller re-resolves targets.
"""

from __future__ import annotations

import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

from ..http import Http, HttpError
from ..timeutil import from_ts14, to_ts14
from .base import ArchiveError, Capture, Snapshot

CDX = "https://web.archive.org/cdx/search/cdx"
_REPLAY_RE = re.compile(r"^https?://web\.archive\.org/web/(\d{1,14})(?:[a-z_]{0,4}_)?/(.+)$")


class WaybackSource:
    name = "wayback"

    def __init__(self, http: Http, max_bytes: int):
        self.http = http
        self.max_bytes = max_bytes

    def handles(self, url: str) -> bool:
        return True

    async def captures(self, url: str, cutoff: datetime, limit: int = 25, ok_only: bool = False) -> list[Capture]:
        params = {
            "url": url,
            "to": to_ts14(cutoff),
            "limit": str(-limit),
            "output": "json",
            "fl": "timestamp,original,statuscode,mimetype,digest",
        }
        if ok_only:
            params["filter"] = "statuscode:2.."
        try:
            resp = await self.http.get(CDX, params=params, ok_statuses=(403,))
        except HttpError as e:
            raise ArchiveError(f"wayback cdx: {e}") from e
        if resp.status_code == 403:  # site excluded from the Wayback Machine: no captures here
            return []
        text = resp.text.strip()
        if not text:
            return []
        rows = resp.json()
        caps: list[Capture] = []
        digest_status = {r[4]: int(r[2]) for r in rows[1:] if r[2].isdigit()}
        for row in rows[1:]:
            ts, orig, status, mime, digest = row
            t = from_ts14(ts)
            if t > cutoff:
                continue
            st: int | None
            if status.isdigit():
                st = int(status)
            elif mime == "warc/revisit" and digest in digest_status:
                st = digest_status[digest]
            else:
                continue
            caps.append(Capture("wayback", orig, t, st, mime, digest, locator=(ts,)))
        caps.sort(key=lambda c: c.ts, reverse=True)
        return caps

    async def latest(self, url: str, cutoff: datetime, ok_only: bool = False) -> Capture | None:
        for c in await self.captures(url, cutoff, ok_only=ok_only):
            if c.status is None:
                continue
            if 200 <= c.status < 300 or (not ok_only and 300 <= c.status < 400):
                return c
        return None

    async def first_seen(self, url: str) -> datetime | None:
        try:
            resp = await self.http.get(CDX, params={"url": url, "limit": "1", "fl": "timestamp"})
        except HttpError:
            return None
        line = resp.text.strip().splitlines()
        return from_ts14(line[0].strip()) if line else None

    async def fetch(self, cap: Capture) -> Snapshot:
        ts = cap.locator[0] if cap.locator else to_ts14(cap.ts)
        replay = f"https://web.archive.org/web/{ts}id_/{quote(cap.url, safe=':/?&=%#;,+@!$~*()')}"
        try:
            resp = await self.http.get(replay, ok_statuses=(403, 404, 410, 451), max_bytes=self.max_bytes)
        except HttpError as e:
            raise ArchiveError(f"wayback replay: {e}") from e

        headers = {k.lower(): v for k, v in resp.headers.items()}
        # Original (archived) headers are exposed as x-archive-orig-*; surface them unprefixed.
        orig = {k[len("x-archive-orig-") :]: v for k, v in headers.items() if k.startswith("x-archive-orig-")}
        orig["content-type"] = headers.get("content-type", orig.get("content-type", ""))

        if 300 <= resp.status_code < 400:
            loc = headers.get("location", "")
            m = _REPLAY_RE.match(loc)
            target = m.group(2) if m else loc
            target_ts = m.group(1) if m else None
            if cap.status is not None and 300 <= cap.status < 400:
                # Archived redirect: hand back only the *target URL*; the caller re-resolves it
                # against the cutoff (Wayback's chosen target capture may post-date the cutoff).
                orig["location"] = target
                return Snapshot(cap, cap.status, orig, b"")
            # The exact capture is not replayable and Wayback points at another capture of
            # the same URL; report it so the caller can decide (it may be after the cutoff).
            orig["location"] = target
            if target_ts:
                orig["x-asof-alt-ts"] = target_ts
            return Snapshot(cap, 399, orig, b"")

        mdt = headers.get("memento-datetime")
        if mdt:
            served = parsedate_to_datetime(mdt)
            if served > cap.ts:
                raise ArchiveError(f"wayback served {served} for capture {cap.ts}")
        return Snapshot(
            cap,
            resp.status_code if cap.status is None else cap.status,
            orig,
            resp.content,
            truncated=len(resp.content) >= self.max_bytes,
        )
