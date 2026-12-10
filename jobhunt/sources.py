"""Fetchers for free, public job-board feeds.

Each fetcher returns a list of Job records. A board that doesn't exist (404)
or times out is skipped with a warning, so one bad company name never stops
the whole run.

Feeds used (no API key needed):
  Greenhouse  https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true
  Lever       https://api.lever.co/v0/postings/{site}?mode=json
  Ashby       https://api.ashbyhq.com/posting-api/job-board/{board}
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Callable

import httpx

from .models import Job
from .text import html_to_text

log = logging.getLogger(__name__)

USER_AGENT = "jobhunt/0.1 (personal job search tool)"


def _get_json(client: httpx.Client, url: str, params: dict | None = None):
    r = client.get(url, params=params)
    r.raise_for_status()
    return r.json()


# ---------- Greenhouse ----------

def fetch_greenhouse(client: httpx.Client, board: str) -> list[Job]:
    data = _get_json(
        client,
        f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
        {"content": "true"},
    )
    jobs = []
    for j in data.get("jobs", []):
        location = (j.get("location") or {}).get("name") or ""
        url = j.get("absolute_url") or ""
        jobs.append(
            Job(
                source="greenhouse",
                company=board,
                source_id=str(j.get("id")),
                title=(j.get("title") or "").strip(),
                location=location,
                url=url,
                apply_url=url,
                description=html_to_text(j.get("content")),
                posted_at=j.get("first_published") or j.get("updated_at") or "",
                remote="remote" in location.lower(),
            )
        )
    return jobs


# ---------- Lever ----------

def _lever_description(p: dict) -> str:
    parts = [p.get("descriptionPlain") or html_to_text(p.get("description"))]
    for lst in p.get("lists") or []:
        parts.append(f"{lst.get('text', '')}\n{html_to_text(lst.get('content'))}")
    parts.append(p.get("additionalPlain") or html_to_text(p.get("additional")))
    return "\n\n".join(x.strip() for x in parts if x and x.strip())


def fetch_lever(client: httpx.Client, site: str) -> list[Job]:
    data = _get_json(client, f"https://api.lever.co/v0/postings/{site}", {"mode": "json"})
    jobs = []
    for p in data:
        cats = p.get("categories") or {}
        location = cats.get("location") or ""
        created = p.get("createdAt")
        posted = (
            datetime.fromtimestamp(created / 1000, tz=timezone.utc).isoformat()
            if isinstance(created, (int, float))
            else ""
        )
        jobs.append(
            Job(
                source="lever",
                company=site,
                source_id=str(p.get("id")),
                title=(p.get("text") or "").strip(),
                location=location,
                url=p.get("hostedUrl") or "",
                apply_url=p.get("applyUrl") or p.get("hostedUrl") or "",
                description=_lever_description(p),
                posted_at=posted,
                remote=p.get("workplaceType") == "remote" or "remote" in location.lower(),
                extra={"commitment": cats.get("commitment"), "team": cats.get("team")},
            )
        )
    return jobs


# ---------- Ashby ----------

def fetch_ashby(client: httpx.Client, board: str) -> list[Job]:
    data = _get_json(client, f"https://api.ashbyhq.com/posting-api/job-board/{board}")
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        url = j.get("jobUrl") or ""
        job_id = j.get("id") or url.rstrip("/").rsplit("/", 1)[-1]
        location = j.get("location") or ""
        jobs.append(
            Job(
                source="ashby",
                company=board,
                source_id=str(job_id),
                title=(j.get("title") or "").strip(),
                location=location,
                url=url,
                apply_url=j.get("applyUrl") or url,
                description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
                posted_at=j.get("publishedAt") or "",
                remote=bool(j.get("isRemote")) or "remote" in location.lower(),
                extra={"employment_type": j.get("employmentType")},
            )
        )
    return jobs


FETCHERS: dict[str, Callable[[httpx.Client, str], list[Job]]] = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
}


def fetch_all(sources: dict[str, list[str]], client: httpx.Client | None = None) -> tuple[list[Job], list[str]]:
    """Fetch every board listed in config. Returns (jobs, list of skipped boards)."""
    own = client is None
    client = client or httpx.Client(
        timeout=20, headers={"User-Agent": USER_AGENT}, follow_redirects=True
    )
    jobs: list[Job] = []
    skipped: list[str] = []
    try:
        for source, boards in (sources or {}).items():
            fetch = FETCHERS.get(source)
            if fetch is None:
                log.warning("Unknown source %r, skipping", source)
                continue
            for board in boards or []:
                try:
                    found = fetch(client, board)
                    log.info("%s/%s: %d jobs", source, board, len(found))
                    jobs.extend(found)
                except (httpx.HTTPError, ValueError) as e:
                    log.warning("%s/%s skipped: %s", source, board, e)
                    skipped.append(f"{source}/{board}")
    finally:
        if own:
            client.close()
    return jobs, skipped
