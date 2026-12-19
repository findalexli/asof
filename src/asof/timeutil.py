from __future__ import annotations

from datetime import UTC, datetime


class CutoffError(ValueError):
    pass


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_cutoff(value: str | datetime | None, *, max_lookback_days: int | None = None) -> datetime | None:
    """Parse a snapshot_as_of value. Requires an explicit timezone; rejects the future."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = value.strip()
        if s.endswith("Z") or s.endswith("z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError as e:
            raise CutoffError(f"snapshot_as_of must be an RFC 3339 timestamp: {value!r}") from e
    if dt.tzinfo is None:
        raise CutoffError("snapshot_as_of must include a timezone (e.g. 2026-10-01T00:00:00Z)")
    dt = dt.astimezone(UTC)
    now = utcnow()
    if dt > now:
        raise CutoffError("snapshot_as_of cannot be in the future")
    if max_lookback_days is not None and (now - dt).days > max_lookback_days:
        raise CutoffError(f"snapshot_as_of cannot be more than {max_lookback_days} days ago")
    return dt


def to_ts14(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y%m%d%H%M%S")


def from_ts14(ts: str) -> datetime:
    ts = (ts + "00000000000000")[:14]
    return datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=UTC)


def to_epoch(dt: datetime | None) -> int | None:
    return None if dt is None else int(dt.timestamp())


def from_epoch(t: int | None) -> datetime | None:
    return None if t is None else datetime.fromtimestamp(t, UTC)


def iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
