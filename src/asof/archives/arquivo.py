"""Arquivo.pt source (pywb CDX + raw `id_` replay). Arquivo also serves a historical full-text
search API (see discovery), so it is the one public archive that offers *search* bounded by a date.

Same leak rules as Wayback: capture chosen by CDX `to=` + client-side check, `memento-datetime`
verified, redirects handed back to the fetcher for re-resolution against the cutoff.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

from ..http import Http, HttpError
from ..timeutil import from_ts14, to_ts14
from .base import ArchiveError, Capture, Snapshot

CDX = "https://arquivo.pt/wayback/cdx"
_REPLAY_RE = re.compile(r"^https?://arquivo\.pt/noFrame/replay/(\d{1,14})(?:[a-z_]{0,4}_)?/(.+)$")


class ArquivoSource:
    name = "arquivo"

    def __init__(self, http: Http, max_bytes: int):
        self.http = http
        self.max_bytes = max_bytes

    def handles(self, url: str) -> bool:
        return True

    async def latest(self, url: str, cutoff: datetime, ok_only: bool = False) -> Capture | None:
        params = {"url": url, "to": to_ts14(cutoff), "output": "json", "sort": "reverse", "limit": "25"}
        try:
            resp = await self.http.get(CDX, params=params, ok_statuses=(403, 404))
        except HttpError as e:
            raise ArchiveError(f"arquivo cdx: {e}") from e
        if resp.status_code >= 400:
            return None
        for line in resp.text.splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not str(rec.get("status", "")).isdigit():
                continue
            ts, status = from_ts14(rec["timestamp"]), int(rec["status"])
            if ts > cutoff:
                continue
            if 200 <= status < 300 or (not ok_only and 300 <= status < 400):
                return Capture(
                    "arquivo",
                    rec.get("url", url),
                    ts,
                    status,
                    rec.get("mime"),
                    rec.get("digest"),
                    None,
                    locator=(rec["timestamp"],),
                )
        return None

    async def fetch(self, cap: Capture) -> Snapshot:
        ts = cap.locator[0] if cap.locator else to_ts14(cap.ts)
        replay = f"https://arquivo.pt/noFrame/replay/{ts}id_/{quote(cap.url, safe=':/?&=%#;,+@!$~*()')}"
        try:
            resp = await self.http.get(replay, ok_statuses=(403, 404, 410), max_bytes=self.max_bytes)
        except HttpError as e:
            raise ArchiveError(f"arquivo replay: {e}") from e
        headers = {k.lower(): v for k, v in resp.headers.items()}
        if 300 <= resp.status_code < 400:
            m = _REPLAY_RE.match(headers.get("location", ""))
            target = m.group(2) if m else headers.get("location", "")
            out = {"location": target}
            if cap.status is not None and 300 <= cap.status < 400:
                return Snapshot(cap, cap.status, out, b"")
            if m:
                out["x-asof-alt-ts"] = m.group(1)
            return Snapshot(cap, 399, out, b"")
        mdt = headers.get("memento-datetime")
        if mdt and parsedate_to_datetime(mdt) > cap.ts:
            raise ArchiveError(f"arquivo served {mdt} for capture {cap.ts}")
        return Snapshot(
            cap, cap.status or resp.status_code, headers, resp.content, truncated=len(resp.content) >= self.max_bytes
        )
