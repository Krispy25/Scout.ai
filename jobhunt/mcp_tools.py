"""What Scout lets Claude do, through the optional MCP server (mcp_server.py).

Claude is the brain: it reads jobs and the resume, writes careful reviews and
the tailored wording. Scout is the hands: it fetches and fast-scores jobs,
checks Claude's rewrites for anything invented, builds the PDF, keeps
everything in the local database, and fills applications in the dashboard.

Plain Python so it's easy to test without MCP installed.
"""

from __future__ import annotations

import functools
import json
import os
import threading
from urllib.parse import quote

from . import db, pipeline
from . import resume_struct as rs
from .llm import Ollama
from .resume import load_resume

STATUSES = ("new", "saved", "applied", "hidden")
MAX_DESCRIPTION = 15000


def _locked(fn):
    """One call at a time: the MCP server may run calls on different threads."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


def _summary(row) -> dict:
    d = json.loads(row["score_details"] or "{}")
    keys = row.keys()
    return {
        "id": row["id"],
        "title": row["title"],
        "company": row["company"],
        "location": row["location"],
        "remote": bool(row["remote"]),
        "fast_score": row["score"],
        "review_score": row["deep_score"],
        "status": row["status"],
        "first_seen": row["first_seen"],
        "missing_required": d.get("missing_required", []),
        "tailored": bool(row["tailored_folder"]) if "tailored_folder" in keys else None,
        "url": row["url"],
    }


class ScoutTools:
    def __init__(self, cfg: dict, conn=None, ollama: Ollama | None = None, client=None):
        self.cfg = cfg
        self.conn = conn or db.connect(cfg["database"])
        self.ollama = ollama
        self.client = client  # httpx client for fetching; None = the real network
        self._lock = threading.RLock()

    def _row(self, job_id: str):
        row = db.get(self.conn, job_id)
        if row is None:
            raise ValueError(f"No job with id {job_id!r}. Use search_jobs to see job ids.")
        return row

    def dashboard_url(self, path: str = "") -> str:
        port = os.environ.get("SCOUT_PORT") or (self.cfg.get("server") or {}).get("port") or 8765
        return f"http://localhost:{port}{path}"

    @_locked
    def refresh_jobs(self) -> dict:
        rep = pipeline.fetch(self.conn, self.cfg, client=self.client)
        resume = load_resume(self.cfg["resume"])
        scored, backend = pipeline.score(self.conn, self.cfg, resume, ollama=self.ollama)
        return {
            "fetched": rep.fetched,
            "matching_titles_and_locations": rep.kept,
            "new": rep.new,
            "closed": rep.closed,
            "scored": scored,
            "scoring_backend": backend,
            "skipped_boards": rep.skipped_boards,
        }

    @_locked
    def search_jobs(self, text: str = "", min_score: float = 0, status: str = "",
                    remote_only: bool = False, sort: str = "score", limit: int = 20) -> list[dict]:
        if status and status not in STATUSES:
            raise ValueError(f"status must be empty or one of {', '.join(STATUSES)}")
        if sort not in ("score", "new", "posted"):
            raise ValueError("sort must be score, new or posted")
        rows = db.search(self.conn, min_score=float(min_score), status=status or None, text=text,
                         remote_only=remote_only, sort=sort, limit=max(1, min(int(limit), 100)))
        return [_summary(r) for r in rows]

    @_locked
    def get_job(self, job_id: str) -> dict:
        row = self._row(job_id)
        out = _summary(row)
        desc = row["description"] or ""
        out["description"] = desc if len(desc) <= MAX_DESCRIPTION else desc[:MAX_DESCRIPTION] + "\n[...trimmed]"
        out["apply_url"] = row["apply_url"]
        out["posted_at"] = row["posted_at"]
        out["fast_score_breakdown"] = json.loads(row["score_details"] or "{}")
        out["review"] = json.loads(row["deep_details"] or "null")
        app = db.application(self.conn, row["id"])
        out["application"] = dict(app) if app else None
        out["open_in_scout"] = self.dashboard_url(f"/job/{quote(row['id'], safe=':')}")
        return out

    @_locked
    def get_profile(self) -> dict:
        p = self.cfg.get("profile") or {}
        resume = pipeline.load_structured_resume(self.cfg)
        return {
            "resume_text": rs.to_text(resume) or load_resume(self.cfg["resume"]),
            "bullets_by_id": rs.bullets(resume),
            "summary": resume.get("summary") or "",
            "target_titles": p.get("target_titles", []),
            "locations": p.get("locations", []),
            "remote_ok": p.get("remote_ok", True),
            "level": p.get("level"),
            "years_experience": p.get("years_experience"),
        }

    @_locked
    def save_review(self, job_id: str, score: float, verdict: str, strengths: list[str] | None = None,
                    gaps: list[str] | None = None, highlight: list[str] | None = None) -> dict:
        row = self._row(job_id)
        score = float(score)
        if not 0 <= score <= 100:
            raise ValueError("score must be between 0 and 100")
        details = {
            "model": "claude",
            "verdict": str(verdict)[:400],
            "strengths": [str(x) for x in (strengths or [])][:4],
            "gaps": [str(x) for x in (gaps or [])][:4],
            "highlight": [str(x) for x in (highlight or [])][:3],
        }
        db.save_deep(self.conn, row["id"], score, details)
        return {"saved": True, "id": row["id"], "review_score": score}

    @_locked
    def set_job_status(self, job_id: str, status: str) -> dict:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        row = self._row(job_id)
        db.set_status(self.conn, row["id"], status)
        return {"id": row["id"], "status": status}

    @_locked
    def tailor_resume(self, job_id: str, bullet_rewrites: dict[str, str] | None = None,
                      summary: str | None = None, pdf: bool = True) -> dict:
        row = self._row(job_id)
        rewrites = {"summary": summary, "bullets": bullet_rewrites or {}}
        made = pipeline.tailor_job(self.conn, self.cfg, row["id"], pdf=pdf, rewrites=rewrites)
        res = made["result"]
        return {
            "folder": made["folder"],
            "pdf": made["pdf"],
            "tex": made["tex"],
            "pdf_problem": made["pdf_problem"],
            "changes_applied": len(res.changes),
            "blocked_rewrites": [{"where": c.where, "tried": c.after, "why": c.why} for c in res.rejected],
            "gaps_not_added": res.gaps,
            "review_in_scout": self.dashboard_url(f"/job/{quote(row['id'], safe=':')}"),
        }
