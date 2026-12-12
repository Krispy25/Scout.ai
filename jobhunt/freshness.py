"""Only jobs posted recently: the max_posted_days setting (default 90).

Every source goes through filters.keep, which asks too_old() here, so no
source slips past it. Boards give dates in many shapes (ISO, a bare date,
"2026-12-02 10:00:00", unix seconds or milliseconds, RFC 2822); parse_posted
reads them all.

A job with no posted date can't be judged at fetch time, so it is kept. Once
Scout has known it for longer than the limit (first_seen), db.retire_old takes
it off the list like any other old job.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

DEFAULT_DAYS = 90


def _now() -> datetime:          # tests pin this
    return datetime.now(timezone.utc)


def max_days(profile: dict | None) -> int:
    """profile.max_posted_days; 0 means no limit."""
    raw = (profile or {}).get("max_posted_days", DEFAULT_DAYS)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_DAYS


def parse_posted(value) -> datetime | None:
    """A posted date in any shape the sources use, as an aware datetime, or None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        t = value
    elif isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        n = float(value)
        if n <= 0:
            return None
        t = datetime.fromtimestamp(n / 1000 if n > 1e11 else n, tz=timezone.utc)
    else:
        s = str(value).strip()
        if s.lower() in ("none", "nan", "nat", "null"):
            return None
        try:
            t = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            try:
                t = parsedate_to_datetime(s)
            except (TypeError, ValueError, IndexError):
                return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def is_old(when: datetime | None, days: int, now: datetime | None = None) -> bool:
    if not days or when is None:
        return False
    return when < (now or _now()) - timedelta(days=days)


def too_old(posted_at, days: int, now: datetime | None = None) -> bool:
    """True only when the job has a posted date and it's past the limit."""
    return is_old(parse_posted(posted_at), days, now)
