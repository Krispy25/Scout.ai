"""Pass 2: a careful score for the shortlist only.

The local model reads the resume and one job side by side and returns a score
with the reasons: what matches, what's missing, and what to highlight when
tailoring. It's slower (seconds per job), so it only runs on the top N.
"""

from __future__ import annotations

import logging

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

Return JSON with exactly these keys:
{{
  "score": <integer 0-100: 90+ = clearly qualified, 70-89 = good fit, 50-69 = stretch, below 50 = poor fit>,
  "verdict": "<one sentence on the overall fit>",
  "strengths": ["<up to 4 specific things in the resume that match this job>"],
  "gaps": ["<up to 4 requirements the resume does not show, most important first>"],
  "highlight": ["<up to 3 resume items to move up or reword for this job>"]
}}"""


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
    try:
        score = float(reply["score"])
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"reply had no usable score: {reply!r}") from e
    score = max(0.0, min(100.0, score))
    details = {
        "model": model,
        "verdict": str(reply.get("verdict", ""))[:400],
        "strengths": [str(x) for x in (reply.get("strengths") or [])][:4],
        "gaps": [str(x) for x in (reply.get("gaps") or [])][:4],
        "highlight": [str(x) for x in (reply.get("highlight") or [])][:3],
    }
    return score, details
