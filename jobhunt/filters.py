"""Drop jobs that don't match the titles and locations you want."""

from __future__ import annotations

import re

from . import freshness
from .models import Job


def _has_phrase(text: str, phrase: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase.lower())}(?![a-z0-9])", text.lower()) is not None


def title_ok(job: Job, profile: dict) -> bool:
    title = job.title
    wanted = profile.get("target_titles") or []
    excluded = profile.get("exclude_titles") or []
    if any(_has_phrase(title, x) for x in excluded):
        return False
    return not wanted or any(_has_phrase(title, x) for x in wanted)


# Remote jobs open only to people in another country ("Remote - India").
# Scout searches US jobs; a place in your own list always wins over this.
_ABROAD = re.compile(r"(?<![a-z])(?:" + "|".join([
    "canada", "mexico", "brazil", "argentina", "colombia", "chile", "peru", "costa rica", "latam",
    "uk", "united kingdom", "england", "scotland", "ireland", "germany", "france", "spain", "portugal",
    "italy", "netherlands", "belgium", "switzerland", "austria", "poland", "czech", "romania",
    "sweden", "norway", "denmark", "finland", "lithuania", "ukraine", "europe", "emea",
    "india", "singapore", "japan", "south korea", "korea", "china", "hong kong", "taiwan",
    "philippines", "indonesia", "vietnam", "thailand", "malaysia", "apac", "australia",
    "new zealand", "israel", "uae", "dubai", "saudi arabia", "turkey", "egypt", "nigeria",
    "kenya", "south africa",
    "toronto", "vancouver", "montreal", "london", "dublin", "berlin", "munich", "amsterdam",
    "paris", "madrid", "barcelona", "lisbon", "zurich", "stockholm", "warsaw", "tel aviv",
    "bangalore", "bengaluru", "hyderabad", "mumbai", "pune", "tokyo", "seoul", "sydney",
    "melbourne", "sao paulo", "mexico city",
]) + r")(?![a-z])")
_HOME = re.compile(r"(?<![a-z])(?:us|usa|u\.s\.|united states|americas|north america|anywhere|global|worldwide)(?![a-z])")


def _only_abroad(location: str, places: list[str]) -> bool:
    """True when every place in the job's location is outside the US and none is one of yours."""
    pieces = [x for x in re.split(r"[;|/]|\bor\b", location.lower()) if x.strip()]
    def abroad(piece: str) -> bool:
        if any(_has_phrase(piece, p) for p in places) or _HOME.search(piece):
            return False
        return bool(_ABROAD.search(piece))
    return bool(pieces) and all(abroad(x) for x in pieces)


def location_ok(job: Job, profile: dict) -> bool:
    places = [p for p in (profile.get("locations") or []) if p.lower() != "remote"]
    remote_ok = profile.get("remote_ok", True)
    if job.remote and remote_ok:
        return not _only_abroad(job.location, places)
    if not job.location.strip():
        return True  # unknown location: keep it and let the user decide
    if not places:
        return True
    return any(_has_phrase(job.location, p) for p in places)


def wanted(job: Job, profile: dict) -> bool:
    """The title and place fit, whatever the job's age."""
    return title_ok(job, profile) and location_ok(job, profile)


def fresh(job: Job, profile: dict) -> bool:
    """Posted within profile.max_posted_days (default 90). No date: kept."""
    return not freshness.too_old(job.posted_at, freshness.max_days(profile))


def keep(job: Job, profile: dict) -> bool:
    return wanted(job, profile) and fresh(job, profile)
