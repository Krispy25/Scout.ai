"""The Job record every source is normalized into."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class Job:
    source: str          # greenhouse | lever | ashby | adzuna | usajobs | jobspy
    company: str         # board name, e.g. "stripe"
    source_id: str       # the job's id on that board
    title: str
    location: str
    url: str             # posting page
    apply_url: str       # application form (often same as url)
    description: str     # plain text
    posted_at: str = ""  # ISO 8601 if the board gives one
    remote: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def id(self) -> str:
        # company is a board name for Greenhouse/Lever/Ashby ("stripe"), or a
        # display name from a search site ("Stripe, Inc."): keep ids URL-safe
        company = re.sub(r"[^a-z0-9]+", "-", self.company.lower()).strip("-") or "unknown"
        sid = re.sub(r"[^A-Za-z0-9._-]+", "-", str(self.source_id)).strip("-")
        return f"{self.source}:{company}:{sid}"
