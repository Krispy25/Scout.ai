"""Pass 2: a careful score for the shortlist only.

The local model reads the resume and one job side by side and lists the job's
requirements (each with a quote from the resume, or none), whether the level
and field fit, and what to highlight when tailoring. Scout turns that into the
score, counting only requirements whose quote really is in the resume. It's
slower (seconds per job), so it only runs on the top N.
"""

from __future__ import annotations

import logging

from .text import tokens

log = logging.getLogger(__name__)

SYSTEM = """You are a strict, honest technical recruiter. You compare one candidate's resume
with one job posting and judge how likely the candidate is to get an interview.
Judge only from what the resume actually says; never assume skills it doesn't show.
Reply with a single JSON object and nothing else."""

PROMPT = """JOB TITLE: {title}
COMPANY: {company}
LOCATION: {location}

JOB DESCRIPTION:
{description}

RESUME:
{resume}

Answer in the order of the keys below.
Return JSON with exactly these keys, in this order:
{{
  "requirements": [{{"need": "<one required qualification from the job, short>", "evidence": "<the exact words from the RESUME that show it, or \\"\\" if the resume does not show it>"}}],
  "level": "<'fits' if the job's seniority and years asked suit this candidate, 'stretch' if a bit above, 'too senior' if far above>",
  "field": "<'same' if the resume's work is in this job's field, 'near' if related, 'different' if not>",
  "strengths": ["<up to 4 specific things in the resume that match this job>"],
  "gaps": ["<up to 4 requirements the resume does not show, most important first>"],
  "highlight": ["<up to 3 resume items to move up or reword for this job>"],
  "verdict": "<one sentence on the overall fit>"
}}
List up to 6 requirements, the most important first. Leave evidence empty unless the resume really shows it."""

# The score is worked out here, not by the model: asked for a number, a small
# local model says 75 for nearly every job (tested on live postings, 2026-12-11).
# Instead it lists the job's requirements with a quote from the resume for each;
# a requirement counts only if Scout finds those words in the resume.
LEVEL = {"fits": 1.0, "stretch": 0.6, "too senior": 0.2}
FIELD = {"same": 1.0, "near": 0.6, "different": 0.1}
WEIGHTS = {"requirements": 0.5, "level": 0.25, "field": 0.25}


def evidence_ok(evidence: str, resume_words: set[str]) -> bool:
    """True if the quoted evidence is really in the resume (most of its words are)."""
    words = [w for w in tokens(evidence or "") if len(w) > 2]
    return bool(words) and sum(w in resume_words for w in words) / len(words) >= 0.7


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n[...trimmed]"


def deep_score(ollama, model: str, resume: str, job: dict) -> tuple[float, dict]:
    """Returns (score, details). Raises ValueError on an unusable reply."""
    reply = ollama.chat_json(
        model,
        SYSTEM,
        PROMPT.format(
            title=job["title"],
            company=job.get("company", ""),
            location=job.get("location", ""),
            description=_clip(job["description"], 6000),
            resume=_clip(resume, 6000),
        ),
    )
    reqs, seen = [], set()
    for r in reply.get("requirements") or []:
        need = str(r.get("need") or "").strip() if isinstance(r, dict) else ""
        if need and need.lower() not in seen:  # a repeated requirement would count twice
            seen.add(need.lower())
            reqs.append(r)
    reqs = reqs[:6]
    level = str(reply.get("level") or "").strip().lower()
    field = str(reply.get("field") or "").strip().lower()
    if reqs or level in LEVEL or field in FIELD:
        resume_words = set(tokens(resume))
        checked = [{"need": str(r["need"])[:160], "shown": evidence_ok(str(r.get("evidence") or ""), resume_words)}
                   for r in reqs]
        met = sum(r["shown"] for r in checked) / len(checked) if checked else 0.5
        score = 100 * (WEIGHTS["requirements"] * met + WEIGHTS["level"] * LEVEL.get(level, 0.6)
                       + WEIGHTS["field"] * FIELD.get(field, 0.5))
    else:  # an older-style reply with only a number
        checked = []
        try:
            score = float(reply["score"])
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"reply had no usable score: {reply!r}") from e
    score = round(max(0.0, min(100.0, score)), 1)
    details = {
        "model": model,
        "verdict": str(reply.get("verdict", ""))[:400],
        "strengths": [str(x) for x in (reply.get("strengths") or [])][:4],
        "gaps": [str(x) for x in (reply.get("gaps") or [])][:4],
        "highlight": [str(x) for x in (reply.get("highlight") or [])][:3],
        "requirements": checked,
        "level": level if level in LEVEL else None,
        "field": field if field in FIELD else None,
    }
    return score, details
