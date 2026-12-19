"""Leak guard: cheap, explainable checks that a returned document does not post-date the cutoff.

Hard guarantees (enforced in fetcher/index, not here): capture time <= cutoff for every byte served.
This module adds *content* signals for archive errors and mis-stamped captures:
  * explicit calendar dates in the text that are later than the cutoff (beyond a slack window);
  * a detected publication date later than the cutoff.
Future-dated mentions can be legitimate ("the runoff on 25 October"), so by default signals are
annotations; `strict` mode drops documents whose signals exceed a threshold.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

_MONTHS = {
    m: i + 1
    for i, ms in enumerate(
        [
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ]
    )
    for m in ms
}
_MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_PATTERNS = [
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:[T ]\d{2}:\d{2})?\b"),  # ISO
    re.compile(rf"\b{_MON}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.I),  # Month D, YYYY
    re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MON}\.?,?\s+(\d{{4}})\b", re.I),  # D Month YYYY
]
# head_date only: same three shapes, tolerant of glued bylines ("INovember 4, 2019") and "20 August , 2022".
_HEAD_PATTERNS = [
    _PATTERNS[0],
    re.compile(rf"(?:\b|(?<=[A-Z])){_MON}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*,?\s+(\d{{4}})\b", re.I),
    re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MON}\.?\s*,?\s*(\d{{4}})\b", re.I),
]
_DATELINE = re.compile(
    rf"(?:^|\n|, |— |- ){_MON}\.?\s+(\d{{1,2}})\b(?!\s*,?\s*\d)", re.I
)  # line start or after "City, "
_AGO = re.compile(r"\b(\d{1,3})\s+(minutes?|mins?|hours?|days?)\s+ago\b", re.I)
# Phrases that usually describe the future rather than report it.
_FUTURE_CUES = re.compile(
    r"\b(will|scheduled|expected|due|upcoming|planned|until|deadline|by|on or before|ends?|expires?)\b", re.I
)


# Outcome markers: text that reports a settled result (prediction markets, scores). Used for
# provider-supplied text, whose capture time we cannot verify.
OUTCOME_MARKERS = re.compile(
    r"\b(resolved\s*[·|:\-]?\s*(yes|no)?|market (has )?(closed|resolved)|final (score|result)s?)\b", re.I
)


@dataclass
class LeakReport:
    later_dates: list[str] = field(default_factory=list)  # dates after cutoff found in reporting context
    future_mentions: int = 0  # dates after cutoff in forward-looking context
    published_after_cutoff: bool = False

    @property
    def suspicious(self) -> bool:
        return self.published_after_cutoff or len(self.later_dates) >= 2

    def as_dict(self) -> dict:
        return {
            "later_dates": self.later_dates[:5],
            "future_mentions": self.future_mentions,
            "published_after_cutoff": self.published_after_cutoff,
            "suspicious": self.suspicious,
        }


def scan(text: str, cutoff: datetime, published: datetime | None = None, slack_days: int = 2) -> LeakReport:
    rep = LeakReport()
    limit = cutoff + timedelta(days=slack_days)
    if published and published > limit:
        rep.published_after_cutoff = True
    if not text:
        return rep
    sample = text[:200_000]
    for pat_i, pat in enumerate(_PATTERNS):
        for m in pat.finditer(sample):
            dt = _to_date(pat_i, m.groups())
            if dt is None or dt <= limit:
                continue
            ctx = sample[max(0, m.start() - 60) : m.start()]
            if _FUTURE_CUES.search(ctx):
                rep.future_mentions += 1
            else:
                rep.later_dates.append(m.group(0))
    return rep


def head_date(text: str, capture: datetime, head_chars: int = 1200, pick: str = "latest") -> datetime | None:
    """Publication date written near the top of extracted article text (byline/dateline region), for stored text
    without page metadata (Atlantic CC-NEWS Markdown). Candidates: explicit calendar dates in the head that are not
    after the capture (+1 day for time zones). pick="latest" takes the newest candidate (older dates in the head are
    mostly related-story links and captions), "first" the earliest-positioned. Validated in eval/text_dates.py."""
    if not text:
        return None
    head = text[:head_chars]
    limit = capture + timedelta(days=1)
    cands = []
    for pat_i, pat in enumerate(_HEAD_PATTERNS):
        for m in pat.finditer(head):
            d = _to_date(pat_i, m.groups())
            if d is not None and d <= limit:
                cands.append((m.start(), d))
    if not cands:
        # Year-less dateline at the very top ("New Delhi, Jan 24 (PTI)"): the year is the capture's, or the one
        # before if that would be after the capture. Then relative bylines ("3 hours ago").
        m = _DATELINE.search(head[:300])
        if m:
            try:
                d = datetime(capture.year, _month(m.group(1)), int(m.group(2)), tzinfo=UTC)
                return d if d <= limit else d.replace(year=capture.year - 1)
            except ValueError:
                pass
        m = _AGO.search(head[:600])
        if m:
            n, unit = int(m.group(1)), m.group(2).lower()
            delta = (
                timedelta(minutes=n)
                if unit.startswith("min")
                else timedelta(hours=n)
                if unit.startswith("hour")
                else timedelta(days=n)
            )
            if delta <= timedelta(days=30):
                d = capture - delta
                return datetime(d.year, d.month, d.day, tzinfo=UTC)
        return None
    return max(cands, key=lambda x: x[1])[1] if pick == "latest" else min(cands)[1]


def _month(s: str) -> int:
    s = s.lower().rstrip(".")
    return _MONTHS.get(s) or _MONTHS[s[:3]]


def _to_date(kind: int, g: tuple) -> datetime | None:
    try:
        if kind == 0:
            y, mo, d = int(g[0]), int(g[1]), int(g[2])
        elif kind == 1:
            mo, d, y = _month(g[0]), int(g[1]), int(g[2])
        else:
            d, mo, y = int(g[0]), _month(g[1]), int(g[2])
        if not (1990 <= y <= 2100):
            return None
        return datetime(y, mo, d, tzinfo=UTC)
    except (KeyError, ValueError):
        return None


def row_date(row, text: str) -> datetime | None:
    """Publication date of a stored doc: its stored date (page metadata or URL), a wiki revision's own time, else the
    date written at the top of its text (head_date). Never the capture time for ordinary pages."""
    if row.published_ts is not None:
        return datetime.fromtimestamp(row.published_ts, UTC)
    cap = datetime.fromtimestamp(row.capture_ts, UTC)
    if row.kind == "wiki":
        return cap
    return head_date(text, cap)


# Stored text of these sources is Markdown made by the dataset's extractor; the rows say text/html (ingest default).
_MARKDOWN_SOURCES = {"ccnews-atl"}


def row_mime(row) -> str | None:
    return "text/markdown" if row.source in _MARKDOWN_SOURCES else row.mime
