"""SQLite storage for jobs and their scores."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .models import Job

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    company       TEXT NOT NULL,
    title         TEXT NOT NULL,
    location      TEXT,
    remote        INTEGER DEFAULT 0,
    url           TEXT,
    apply_url     TEXT,
    description   TEXT,
    posted_at     TEXT,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    active        INTEGER DEFAULT 1,
    score         REAL,
    score_details TEXT,
    deep_score    REAL,
    deep_details  TEXT,
    status        TEXT DEFAULT 'new'   -- new | saved | applied | hidden
);
CREATE INDEX IF NOT EXISTS idx_jobs_score ON jobs(score DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_seen ON jobs(first_seen DESC);

-- one row per job you tailored a resume for or applied to
CREATE TABLE IF NOT EXISTS applications (
    job_id        TEXT PRIMARY KEY REFERENCES jobs(id),
    folder        TEXT,              -- where the tailored files are
    tailored_at   TEXT,
    approved      INTEGER DEFAULT 0, -- you reviewed the tailored resume
    state         TEXT DEFAULT 'tailored',  -- tailored | queued | filled | submitted | failed
    note          TEXT,
    applied_at    TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def upsert_jobs(conn: sqlite3.Connection, jobs: list[Job]) -> int:
    """Insert new jobs, refresh existing ones. Returns how many were new.

    A job whose description changed gets its scores cleared so it is re-scored.
    """
    now = _now()
    new = 0
    for j in jobs:
        row = conn.execute("SELECT description FROM jobs WHERE id = ?", (j.id,)).fetchone()
        if row is None:
            conn.execute(
                """INSERT INTO jobs (id, source, company, title, location, remote, url, apply_url,
                   description, posted_at, first_seen, last_seen)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (j.id, j.source, j.company, j.title, j.location, int(j.remote), j.url,
                 j.apply_url, j.description, j.posted_at, now, now),
            )
            new += 1
        else:
            changed = row["description"] != j.description
            conn.execute(
                """UPDATE jobs SET title=?, location=?, remote=?, url=?, apply_url=?, description=?,
                   posted_at=?, last_seen=?, active=1
                   {reset} WHERE id=?""".format(
                    reset=", score=NULL, score_details=NULL, deep_score=NULL, deep_details=NULL"
                    if changed else ""
                ),
                (j.title, j.location, int(j.remote), j.url, j.apply_url, j.description,
                 j.posted_at, now, j.id),
            )
    conn.commit()
    return new


def mark_closed(conn: sqlite3.Connection, seen_ids: set[str], boards: set[tuple[str, str]]) -> int:
    """Jobs from boards we just fetched that no longer appear are marked inactive."""
    closed = 0
    for source, company in boards:
        rows = conn.execute(
            "SELECT id FROM jobs WHERE source=? AND company=? AND active=1", (source, company)
        ).fetchall()
        for r in rows:
            if r["id"] not in seen_ids:
                conn.execute("UPDATE jobs SET active=0 WHERE id=?", (r["id"],))
                closed += 1
    conn.commit()
    return closed


def unscored(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM jobs WHERE active=1 AND score IS NULL").fetchall()


def active(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM jobs WHERE active=1").fetchall()


def save_score(conn: sqlite3.Connection, job_id: str, score: float, details: dict) -> None:
    conn.execute(
        "UPDATE jobs SET score=?, score_details=? WHERE id=?",
        (score, json.dumps(details), job_id),
    )


def save_deep(conn: sqlite3.Connection, job_id: str, score: float, details: dict) -> None:
    conn.execute(
        "UPDATE jobs SET deep_score=?, deep_details=? WHERE id=?",
        (score, json.dumps(details), job_id),
    )
    conn.commit()


def top(conn: sqlite3.Connection, n: int = 20, newest: bool = False) -> list[sqlite3.Row]:
    order = "first_seen DESC, score DESC" if newest else "COALESCE(deep_score, score) DESC"
    return conn.execute(
        f"""SELECT * FROM jobs WHERE active=1 AND score IS NOT NULL AND status != 'hidden'
            ORDER BY {order} LIMIT ?""",
        (n,),
    ).fetchall()


def shortlist_for_deep(conn: sqlite3.Connection, n: int) -> list[sqlite3.Row]:
    """The top-n jobs by fast score that don't have a deep score yet."""
    return conn.execute(
        """SELECT * FROM (SELECT * FROM jobs WHERE active=1 AND score IS NOT NULL
               AND status != 'hidden' ORDER BY score DESC LIMIT ?)
           WHERE deep_score IS NULL""",
        (n,),
    ).fetchall()


def get(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:  # allow a unique prefix or the board's own id
        rows = conn.execute(
            "SELECT * FROM jobs WHERE id LIKE ? OR id LIKE ?", (f"{job_id}%", f"%:{job_id}")
        ).fetchall()
        row = rows[0] if len(rows) == 1 else None
    return row


def save_tailored(conn: sqlite3.Connection, job_id: str, folder: str) -> None:
    conn.execute(
        """INSERT INTO applications (job_id, folder, tailored_at, approved, state)
           VALUES (?, ?, ?, 0, 'tailored')
           ON CONFLICT(job_id) DO UPDATE SET folder=excluded.folder,
               tailored_at=excluded.tailored_at, approved=0""",
        (job_id, folder, _now()),
    )
    conn.commit()


def application(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM applications WHERE job_id=?", (job_id,)).fetchone()


def set_status(conn: sqlite3.Connection, job_id: str, status: str) -> None:
    if status not in ("new", "saved", "applied", "hidden"):
        raise ValueError(f"unknown status {status!r}")
    conn.execute("UPDATE jobs SET status=? WHERE id=?", (status, job_id))
    conn.commit()
