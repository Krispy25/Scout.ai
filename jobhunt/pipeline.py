"""The steps the CLI (and later the dashboard) run: fetch, score, deep-score."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from . import db, filters, render, scoring, tailor
from . import resume_struct as rs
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


# ---------- tailoring (step 4) ----------

def _slug(s: str, n: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:n].rstrip("-") or "job"


def resume_json_path(cfg: dict) -> Path:
    return Path(cfg.get("resume_json") or Path(cfg["database"]).parent / "resume.json")


def load_structured_resume(cfg: dict) -> dict:
    """resume.json next to config.yaml; created from your resume the first time."""
    from .resume import load_resume
    return rs.load_or_create(load_resume(cfg["resume"]), resume_json_path(cfg))


def tailor_job(conn, cfg: dict, job_id: str, ollama: Ollama | None = None, pdf: bool = True) -> dict:
    """Tailor your resume for one job and write the files. Returns what was made."""
    row = db.get(conn, job_id)
    if row is None:
        raise ValueError(f"No job with id {job_id}")
    job = _as_dict(row)
    resume = load_structured_resume(cfg)
    tcfg = cfg.get("tailor") or {}
    model = tcfg.get("model") or (cfg.get("deep") or {}).get("model", "qwen2.5:7b")
    extra = (cfg.get("scoring") or {}).get("extra_skills") or None
    use_model = ollama if tcfg.get("reword", True) else None
    result = tailor.tailor(resume, job, ollama=use_model, model=model, extra=extra)

    out_root = Path(cfg.get("output") or Path(cfg["database"]).parent / "applications")
    folder = out_root / f"{_slug(job['company'], 20)}-{_slug(job['title'])}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "resume.json").write_text(json.dumps(result.resume, indent=2, ensure_ascii=False), encoding="utf-8")
    (folder / "changes.md").write_text(tailor.changes_markdown(result, job), encoding="utf-8")
    (folder / "job.txt").write_text(f"{job['title']} at {job['company']}\n{row['url']}\n\n{job['description']}",
                                    encoding="utf-8")

    tex_name = "resume.tex"
    if str(cfg.get("resume", "")).lower().endswith(".tex") and tcfg.get("keep_my_template", True):
        # your own template: only bullet text is swapped
        src = Path(cfg["resume"]).read_text(encoding="utf-8", errors="ignore")
        reps = {c.before: c.after for c in result.changes if c.where.startswith("bullet b")}
        tex, missing = render.patch_user_tex(src, reps)
        if missing:
            log.warning("%d reworded bullets weren't found in your .tex and were left as they were", len(missing))
    else:
        tex = render.to_tex(result.resume)
    tex_path = folder / tex_name
    tex_path.write_text(tex, encoding="utf-8")

    pdf_path, pdf_problem = None, None
    if pdf:
        try:
            pdf_path = render.compile_pdf(tex_path)
            if pdf_path is None:
                pdf_problem = "Tectonic isn't installed, so only the .tex was made. Install: brew install tectonic"
        except Exception as e:  # keep the .tex even if LaTeX fails
            pdf_problem = str(e)
    db.save_tailored(conn, row["id"], str(folder))
    return {
        "folder": str(folder),
        "tex": str(tex_path),
        "pdf": str(pdf_path) if pdf_path else None,
        "pdf_problem": pdf_problem,
        "result": result,
    }
