"""Drop jobs that don't match the titles and locations you want."""

from __future__ import annotations

import re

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


def location_ok(job: Job, profile: dict) -> bool:
    places = [p for p in (profile.get("locations") or []) if p.lower() != "remote"]
    remote_ok = profile.get("remote_ok", True)
    if job.remote and remote_ok:
        return True
    if not job.location.strip():
        return True  # unknown location: keep it and let the user decide
    if not places:
        return True
    return any(_has_phrase(job.location, p) for p in places)


def keep(job: Job, profile: dict) -> bool:
    return title_ok(job, profile) and location_ok(job, profile)
