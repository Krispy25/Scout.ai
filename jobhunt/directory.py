"""Thousands of company job boards, without typing a single company name.

Scout downloads a free public directory of companies and the Greenhouse, Lever
or Ashby board each one uses (the LastRound AI ATS Company Directory, about
10,000 companies, CC BY 4.0: https://datahub.io/lastroundai-hiring-data/lastroundai-hiring-data),
keeps a copy next to jobs.db, and refreshes it monthly.

Reading 10,000 boards every hour would be slow and rude, so each run checks a
batch of boards that are due, a few at a time:
  - a board with jobs matching your titles is checked again in 6 hours
  - a board with nothing for you, in 3 days
  - a board that's gone (404), in 30 days
Greenhouse boards are read as a light list first; full descriptions are fetched
only for jobs whose title and place match your settings.
"""

from __future__ import annotations

import csv
import io
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from . import filters
from .models import Job
from .sources import fetch_ashby, fetch_lever
from .text import html_to_text

log = logging.getLogger(__name__)

DIRECTORY_URL = ("https://datahub.io/lastroundai-hiring-data/lastroundai-hiring-data/_r/-/"
                 "ats-directory/lastroundai-ats-company-directory-2026-08.csv")
FILE = "company_directory.csv"
MAX_AGE_DAYS = 30
SOURCES = ("greenhouse", "lever", "ashby")

AGAIN_MATCHES = timedelta(hours=6)
AGAIN_NOTHING = timedelta(days=3)
AGAIN_GONE = timedelta(days=30)
AGAIN_ERROR = timedelta(hours=12)

SCHEMA = """
CREATE TABLE IF NOT EXISTS board_checks (
    source      TEXT NOT NULL,
    board       TEXT NOT NULL,
    next_check  TEXT NOT NULL,
    checked_at  TEXT,
    status      TEXT,          -- ok | gone | error
    matches     INTEGER DEFAULT 0,
    PRIMARY KEY (source, board)
);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- the directory file ----------

def parse(text: str) -> list[tuple[str, str, str]]:
    """CSV rows -> (source, board, company name). Unknown vendors are skipped."""
    out, seen = [], set()
    for row in csv.DictReader(io.StringIO(text)):
        row = {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items()}
        source = (row.get("ats_vendor") or row.get("ats") or "").lower()
        board = row.get("board_slug") or row.get("slug") or row.get("board") or ""
        if source not in SOURCES or not board:
            continue
        key = (source, board.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append((source, board, row.get("company_name") or board))
    return out


def load(client: httpx.Client, data_dir: Path, url: str | None = None) -> list[tuple[str, str, str]]:
    """The directory, downloaded when missing or a month old. A failed download keeps
    using the last copy, so Scout never loses the list."""
    path = Path(data_dir) / FILE
    fresh = path.exists() and _now() - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) \
        < timedelta(days=MAX_AGE_DAYS)
    if not fresh:
        try:
            r = client.get(url or DIRECTORY_URL, timeout=60)
            r.raise_for_status()
            if parse(r.text):            # only replace the copy with something usable
                path.write_text(r.text, encoding="utf-8")
        except httpx.HTTPError as e:
            log.warning("company directory download failed (%s); using the last copy if any", e)
    if not path.exists():
        return []
    return parse(path.read_text(encoding="utf-8", errors="ignore"))


# ---------- which boards to check now ----------

def due(conn, entries, limit: int, skip: set[tuple[str, str]] = frozenset()) -> list[tuple[str, str, str]]:
    """Boards whose turn has come: never-checked first, then the longest-waiting."""
    conn.executescript(SCHEMA)
    now = _now().isoformat()
    when = {(r["source"], r["board"].lower()): r["next_check"]
            for r in conn.execute("SELECT source, board, next_check FROM board_checks")}
    ready = []
    for source, board, name in entries:
        key = (source, board.lower())
        if key in skip:
            continue
        nxt = when.get(key)
        if nxt is None or nxt <= now:
            ready.append((nxt or "", source, board, name))
    ready.sort(key=lambda t: t[0])
    return [(s, b, n) for _, s, b, n in ready[:limit]]


def _record(conn, source: str, board: str, status: str, matches: int) -> None:
    again = {"gone": AGAIN_GONE, "error": AGAIN_ERROR}.get(status) or (AGAIN_MATCHES if matches else AGAIN_NOTHING)
    now = _now()
    conn.execute(
        """INSERT INTO board_checks (source, board, next_check, checked_at, status, matches)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(source, board) DO UPDATE SET next_check=excluded.next_check,
             checked_at=excluded.checked_at, status=excluded.status, matches=excluded.matches""",
        (source, board, (now + again).isoformat(), now.isoformat(), status, matches),
    )


# ---------- reading one board ----------

def _greenhouse_light(client: httpx.Client, board: str, profile: dict) -> list[Job]:
    """The board's list without descriptions, then descriptions only for jobs you'd want."""
    r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs")
    r.raise_for_status()
    jobs = []
    for j in r.json().get("jobs", []):
        location = (j.get("location") or {}).get("name") or ""
        url = j.get("absolute_url") or ""
        job = Job(source="greenhouse", company=board, source_id=str(j.get("id")),
                  title=(j.get("title") or "").strip(), location=location, url=url, apply_url=url,
                  description="", posted_at=j.get("first_published") or j.get("updated_at") or "",
                  remote="remote" in location.lower(), extra={"found_via": "directory"})
        if filters.keep(job, profile):
            d = client.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{j.get('id')}")
            if d.status_code == 200:
                job.description = html_to_text(d.json().get("content"))
        jobs.append(job)
    return jobs


def _read(client: httpx.Client, source: str, board: str, profile: dict) -> tuple[str, list[Job]]:
    try:
        if source == "greenhouse":
            jobs = _greenhouse_light(client, board, profile)
        else:
            jobs = (fetch_lever if source == "lever" else fetch_ashby)(client, board)
            for j in jobs:
                j.extra.setdefault("found_via", "directory")
        return "ok", jobs
    except httpx.HTTPStatusError as e:
        return ("gone" if e.response.status_code == 404 else "error"), []
    except (httpx.HTTPError, ValueError):
        return "error", []


def sweep(conn, client: httpx.Client, entries, profile: dict, per_run: int = 600, workers: int = 8,
          skip: set[tuple[str, str]] = frozenset()) -> tuple[list[Job], int]:
    """Check the boards that are due. Returns (every job on them, boards checked).
    All jobs come back (not only matches) so jobs that left a board get closed."""
    todo = due(conn, entries, per_run, skip)
    if not todo:
        return [], 0
    out: list[Job] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(lambda t: (t, _read(client, t[0], t[1], profile)), todo))
    for (source, board, _name), (status, jobs) in results:
        matches = sum(1 for j in jobs if filters.keep(j, profile))
        _record(conn, source, board, status, matches)
        out.extend(jobs)
    conn.commit()
    return out, len(todo)


def progress(conn) -> dict:
    """How far the first pass through the directory has got (for the dashboard)."""
    conn.executescript(SCHEMA)
    row = conn.execute("""SELECT COUNT(*) AS checked, SUM(status='ok') AS live,
                          SUM(matches > 0) AS with_matches FROM board_checks""").fetchone()
    return {k: row[k] or 0 for k in row.keys()}
