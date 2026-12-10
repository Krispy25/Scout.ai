"""The Job record every source is normalized into."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Job:
    source: str          # greenhouse | lever | ashby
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
        return f"{self.source}:{self.company}:{self.source_id}"
