"""Dates written in a page's text: a second check on the archive's timestamp, and a publication date for
pages stored without one."""

import re
from datetime import UTC, datetime, timedelta

MONTH = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
# "INovember 4, 2019": extraction sometimes glues a byline to the date.
DATES = [
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?!\d)"), "ymd"),
    (
        re.compile(rf"(?:\b|(?<=[A-Z])){MONTH}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*,?\s+(\d{{4}})\b", re.I),
        "mdy",
    ),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{MONTH}\.?\s*,?\s*(\d{{4}})\b", re.I), "dmy"),
]
DATELINE = re.compile(rf"(?:^|\n|, |— |- ){MONTH}\.?\s+(\d{{1,2}})\b(?!\s*,?\s*\d)", re.I)
AGO = re.compile(r"\b(\d{1,2})\s+(minute|min|hour|day)s?\s+ago\b", re.I)
PLANNED = re.compile(
    r"\b(will|scheduled|expected|due|upcoming|planned|until|deadline|by|on or before|ends?|expires?)\b", re.I
)
SETTLED = re.compile(
    r"\b(resolved\s*[·|:\-]?\s*(yes|no)?|market (has )?(closed|resolved)|final (score|result)s?)\b", re.I
)


def _date(y, m, d) -> datetime | None:
    try:
        month = int(m) if m.isdigit() else MONTHS.index(m[:3].lower()) + 1
        date = datetime(int(y), month, int(d), tzinfo=UTC)
    except ValueError:
        return None
    return date if 1990 <= date.year <= 2100 else None


def dates_in(text: str) -> list[tuple[int, str, datetime]]:
    """(position, matched text, date) for every full calendar date, in reading order."""
    found = []
    for pattern, order in DATES:
        for match in pattern.finditer(text):
            date = _date(*(match[order.index(part) + 1] for part in "ymd"))
            if date:
                found.append((match.start(), match[0], date))
    return sorted(found)


def later_dates(text: str, cutoff: datetime, slack: timedelta = timedelta(days=2)) -> dict:
    """Dates after the cutoff, split into reported ones and ones the text describes as still to come."""
    reported, planned = [], 0
    for at, words, date in dates_in(text[:200_000]):
        if date > cutoff + slack:
            if PLANNED.search(text[max(0, at - 60) : at]):
                planned += 1
            else:
                reported.append(words)
    return {"later_dates": reported[:5], "future_mentions": planned, "suspicious": len(reported) >= 2}


def reads_as_later(text: str, cutoff: datetime) -> bool:
    """Whether text whose timestamp we cannot check mentions anything after the cutoff or a final outcome."""
    found = later_dates(text, cutoff, slack=timedelta(0))
    return bool(found["later_dates"] or found["future_mentions"] or SETTLED.search(text))


def date_from_text(text: str, saved: datetime) -> datetime | None:
    """The publication date near the top of an article: the newest date there that is not after the capture,
    since older ones usually belong to related stories."""
    latest = saved + timedelta(days=1)
    found = [date for _, _, date in dates_in(text[:1200]) if date <= latest]
    if found:
        return max(found)
    dateline = DATELINE.search(text[:300])  # "New Delhi, Jan 24 (PTI)"
    if dateline:
        date = _date(str(saved.year), dateline[1], dateline[2])
        if date and date > latest:
            date = _date(str(saved.year - 1), dateline[1], dateline[2])
        return date
    ago = AGO.search(text[:600])
    if ago:
        unit = {"m": "minutes", "h": "hours", "d": "days"}[ago[2][0].lower()]
        date = saved - timedelta(**{unit: int(ago[1])})
        return date.replace(hour=0, minute=0, second=0, microsecond=0)
    return None
