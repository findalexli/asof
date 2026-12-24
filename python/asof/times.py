from datetime import UTC, datetime


class CutoffError(ValueError):
    pass


def parse_cutoff(value: str | None) -> datetime:
    """A snapshot_as_of value as a UTC datetime; None means now."""
    now = datetime.now(UTC)
    if value is None:
        return now
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        raise CutoffError(f"snapshot_as_of must be an RFC 3339 time, got {value!r}") from None
    if t.tzinfo is None:
        raise CutoffError("snapshot_as_of needs a time zone, e.g. 2026-10-01T00:00:00Z")
    if t > now:
        raise CutoffError("snapshot_as_of cannot be in the future")
    return t.astimezone(UTC)


def iso(t: datetime | int | None) -> str | None:
    if t is None:
        return None
    if isinstance(t, int):
        t = datetime.fromtimestamp(t, UTC)
    return t.astimezone(UTC).isoformat().replace("+00:00", "Z")


def to_ts14(t: datetime) -> str:
    """The 14-digit timestamps web archives use."""
    return t.astimezone(UTC).strftime("%Y%m%d%H%M%S")


def from_ts14(ts: str) -> datetime:
    return datetime.strptime(ts.ljust(14, "0"), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
