"""The Wayback Machine and Arquivo.pt, which share a replay protocol.

Neither archive's own redirects are followed: asked for a capture it cannot replay, the Wayback Machine
answers with a redirect to the nearest one, which can be later than the cutoff.
"""

import json
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

from ..net import Http, HttpError
from ..times import from_ts14, to_ts14
from . import ArchiveError, Body, Capture, usable

REPLAY = re.compile(r"/(\d{14})(?:id_)?/(.+)$")


class Replay:
    name: str
    replay: str

    def __init__(self, http: Http):
        self.http = http

    async def rows(self, url: str, cutoff: datetime, ok_only: bool) -> list[tuple[str, str, int]]:
        """(timestamp, url, status), newest first."""
        raise NotImplementedError

    async def latest(self, url: str, cutoff: datetime, ok_only: bool = False) -> Capture | None:
        try:
            rows = await self.rows(url, cutoff, ok_only)
        except (HttpError, ValueError) as e:
            raise ArchiveError(f"{self.name}: {e}") from e
        for ts, original, status in rows:
            if from_ts14(ts) <= cutoff and usable(status, ok_only):
                capture = Capture(self.name, original, from_ts14(ts), status, at=(ts,))
                return capture if status < 300 else await self._with_target(capture)
        return None

    async def _get(self, capture: Capture):
        url = self.replay.format(ts=capture.at[0], url=quote(capture.url, safe=":/?&=%#;,+@!$~*()"))
        try:
            return await self.http.get(url)
        except HttpError as e:
            raise ArchiveError(f"{self.name}: {e}") from e

    async def _with_target(self, capture: Capture) -> Capture:
        location = (await self._get(capture)).headers.get("location", "")
        archived = REPLAY.search(location)
        if not location or (archived and archived[1] > capture.at[0]):
            raise ArchiveError(f"{self.name} no longer replays the redirect from {capture.at[0]}")
        target = archived[2] if archived else location
        return Capture(self.name, capture.url, capture.time, capture.status, target, capture.at)

    async def read(self, capture: Capture) -> Body:
        r = await self._get(capture)
        served = r.headers.get("memento-datetime")
        if r.is_redirect or not served or parsedate_to_datetime(served) > capture.time:
            raise ArchiveError(f"{self.name} no longer replays the copy from {capture.at[0]}")
        return Body(r.content, r.headers.get("content-type", ""))


class Wayback(Replay):
    name = "wayback"
    replay = "https://web.archive.org/web/{ts}id_/{url}"

    async def rows(self, url, cutoff, ok_only):
        params = {"url": url, "to": to_ts14(cutoff), "limit": "-25", "output": "json"}
        params["fl"] = "timestamp,original,statuscode,digest"
        if ok_only:
            params["filter"] = "statuscode:2.."
        r = await self.http.get("https://web.archive.org/cdx/search/cdx", ok=(403,), params=params)
        if r.status_code == 403 or not r.text.strip():  # 403: the site asked to be excluded
            return []
        found = r.json()[1:]
        # A revisit record has status "-" and repeats an earlier capture, which may have been a redirect.
        status = {digest: int(code) for _, _, code, digest in found if code.isdigit()}
        rows = [(ts, original, status[digest]) for ts, original, _, digest in found if digest in status]
        return sorted(rows, reverse=True)


class Arquivo(Replay):
    name = "arquivo"
    replay = "https://arquivo.pt/noFrame/replay/{ts}id_/{url}"

    async def rows(self, url, cutoff, ok_only):
        params = {"url": url, "to": to_ts14(cutoff), "output": "json", "sort": "reverse", "limit": "25"}
        r = await self.http.get("https://arquivo.pt/wayback/cdx", ok=(403, 404), params=params)
        found = [json.loads(line) for line in r.text.splitlines()] if r.status_code == 200 else []
        return [(x["timestamp"], x["url"], int(x["status"])) for x in found if x.get("status", "").isdigit()]
