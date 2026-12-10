"""The steps the CLI (and later the dashboard) run: fetch, score, deep-score."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from . import db, filters, scoring
from .deep import deep_score
from .llm import Ollama
from .models import Job
from .sources import fetch_all

log = logging.getLogger(__name__)


@dataclass
class FetchReport:
    fetched: int
    kept: int
    new: int
    closed: int
    skipped_boards: list[str]


def fetch(conn, cfg: dict, client=None) -> FetchReport:
    jobs, skipped = fetch_all(cfg["sources"], client=client)
    kept: list[Job] = []
    seen: set[str] = set()
    for j in jobs:
        if j.id in seen:
            continue
        seen.add(j.id)
        if filters.keep(j, cfg["profile"]):
            kept.append(j)
    new = db.upsert_jobs(conn, kept)
    boards = {(j.source, j.company) for j in jobs}
    closed = db.mark_closed(conn, {j.id for j in kept}, boards)
    return FetchReport(len(jobs), len(kept), new, closed, skipped)


def _as_dict(row) -> dict:
    return {
        "title": row["title"],
        "company": row["company"],
        "description": row["description"] or "",
        "location": row["location"] or "",
        "remote": bool(row["remote"]),
    }


def score(conn, cfg: dict, resume: str, rescore_all: bool = False, ollama: Ollama | None = None) -> tuple[int, str]:
    """Score unscored jobs (or all active jobs). Returns (count, backend used).

    TF-IDF needs the whole set of jobs to weigh rare words, so it always sees
    every active job, even when only new ones get saved.
    """
    rows = db.active(conn) if rescore_all else db.unscored(conn)
    if not rows:
        return 0, "-"
    corpus = [f"{r['title']}\n{r['description']}" for r in db.active(conn)]
    matcher = scoring.pick_matcher(cfg, corpus, ollama)
    sc = cfg.get("scoring") or {}
    results = scoring.score_jobs(
        resume,
        [_as_dict(r) for r in rows],
        cfg["profile"],
        weights=sc.get("weights"),
        matcher=matcher,
        extra_skills=sc.get("extra_skills") or None,
    )
    for row, res in zip(rows, results):
        db.save_score(conn, row["id"], res.score, res.details)
    conn.commit()
    return len(rows), matcher.name


def deep(conn, cfg: dict, resume: str, ollama: Ollama, top_n: int | None = None, on_job=None) -> tuple[int, str | None]:
    """Deep-score the shortlist. Returns (count, problem or None)."""
    dcfg = cfg.get("deep") or {}
    model = dcfg.get("model", "qwen2.5:7b")
    n = top_n or int(dcfg.get("top_n", 20))
    if not ollama.available():
        return 0, "Ollama isn't running. Install it from ollama.com, then run: ollama serve"
    if not ollama.has_model(model):
        return 0, f"Model {model} isn't downloaded. Run: ollama pull {model}"
    done = 0
    for row in db.shortlist_for_deep(conn, n):
        try:
            s, details = deep_score(ollama, model, resume, _as_dict(row))
        except Exception as e:  # one bad reply shouldn't stop the batch
            log.warning("Deep score failed for %s: %s", row["id"], e)
            continue
        db.save_deep(conn, row["id"], s, details)
        done += 1
        if on_job:
            on_job(row, s)
    return done, None
