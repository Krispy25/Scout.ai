"""Pass 1: a fast score out of 100 for every job.

    score = 50% meaning match + 35% skills match + 15% fit checks   (weights set in config)

Meaning match  How close the resume and job description are overall. Uses local
               embeddings through Ollama if available, otherwise TF-IDF (no setup).
Skills match   Share of the job's skills found in the resume. Required skills count
               double; a missing must-have hurts more than a missing nice-to-have.
Fit checks     Seniority, years of experience and location against your profile.

A job well above your level (two levels up, or far more years than you have)
is then scaled down, so a senior role can't top the board on skills alone.

It ranks hundreds of jobs in seconds. Pass 2 (deep.py) then reads the shortlist.
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field

from . import skills as sk
from .text import tokens

log = logging.getLogger(__name__)

DEFAULT_WEIGHTS = {"semantic": 0.50, "skills": 0.35, "fit": 0.15}

# Raw cosine similarity is squeezed into 0..1 using these ranges, so scores mean
# roughly the same thing run to run (and an auto-apply threshold stays stable).
# Set from ~640 live Greenhouse/Lever/Ashby postings (2026-12-11): after the title
# filter, nomic-embed-text gave 0.61 (1st pct) / 0.68 (median) / 0.75 (max) and
# TF-IDF 0.018 / 0.042 / 0.111.
CALIBRATION = {"tfidf": (0.02, 0.11), "ollama": (0.58, 0.76)}

# How much of the score a too-senior job keeps, by its seniority / years fit.
# Two levels above you (fit 0) keeps 60%; one level above (0.35) keeps 85%.
_REACH = {"seniority": [(0.0, 0.6), (0.35, 0.85)], "years": [(0.0, 0.6), (0.15, 0.8)]}


def _reach_factor(fit_parts: dict) -> float:
    factor = 1.0
    for part, steps in _REACH.items():
        for at_most, keep in steps:
            if fit_parts[part] <= at_most:
                factor = min(factor, keep)
                break
    return factor

LEVELS = {"intern": 0, "entry": 1, "mid": 2, "senior": 3, "staff": 4}
_LEVEL_PATTERNS = [
    (4, r"staff|principal|distinguished|director|head of|vp|vice president|architect"),
    (4, r"manager|lead"),
    (3, r"senior|sr\.?|iii|level 3|l5"),
    (0, r"intern|internship|co-?op"),
    (1, r"junior|jr\.?|entry[- ]level|new grad|graduate|associate|apprentice|early career|i(?!i)|level 1"),
    (2, r"ii|level 2|mid[- ]level"),
]


def job_level(title: str) -> int | None:
    """Seniority from the title, or None when the title doesn't say."""
    t = title.lower()
    for level, pat in _LEVEL_PATTERNS:
        if re.search(rf"(?<![a-z0-9])(?:{pat})(?![a-z0-9])", t):
            return level
    return None


_YEARS = re.compile(
    r"(?<![\d.])(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*\d{1,2}\s*)?\+?\s*(?:years|yrs|yoe\b)",
    re.I,
)


def years_required(description: str) -> int | None:
    """Smallest 'N years' mentioned next to experience wording, ignoring silly values."""
    found = []
    for m in _YEARS.finditer(description):
        window = description[m.end(): m.end() + 60].lower()
        before = description[max(0, m.start() - 40): m.start()].lower()
        if "experience" in window or "experience" in before or "industry" in window \
                or m.group(0).lower().endswith("yoe"):  # "3+ YOE" = years of experience
            n = int(m.group(1))
            if 0 <= n <= 15:
                found.append(n)
    return min(found) if found else None


def _seniority_fit(job_lvl: int | None, user_lvl: int) -> float:
    if job_lvl is None:
        return 0.8   # title doesn't say; the years check carries the signal
    gap = job_lvl - user_lvl
    if gap <= -2:
        return 0.6   # well below your level
    if gap <= 0:
        return 1.0
    if gap == 1:
        return 0.35
    return 0.0


def _years_fit(required: int | None, have: float) -> float:
    if required is None:
        return 0.8
    gap = required - have
    if gap <= 0:
        return 1.0
    if gap <= 1:
        return 0.7
    if gap <= 2:
        return 0.4
    if gap <= 4:
        return 0.15
    return 0.0


def _location_fit(job_location: str, job_remote: bool, profile: dict) -> float:
    places = [p for p in (profile.get("locations") or []) if p.lower() != "remote"]
    if job_remote and profile.get("remote_ok", True):
        return 1.0
    if not job_location.strip():
        return 0.7
    loc = job_location.lower()
    if any(re.search(rf"(?<![a-z]){re.escape(p.lower())}(?![a-z])", loc) for p in places):
        return 1.0
    return 0.3 if places else 0.8


# ---------- meaning match backends ----------

class TfidfMatcher:
    """Plain TF-IDF cosine similarity. No downloads, no setup."""

    name = "tfidf"

    def __init__(self, corpus: list[str]):
        self.n = len(corpus) + 1
        df: Counter = Counter()
        for doc in corpus:
            df.update(set(tokens(doc)))
        self.idf = {t: math.log((1 + self.n) / (1 + c)) + 1 for t, c in df.items()}

    def _vec(self, text: str) -> dict[str, float]:
        tf = Counter(tokens(text))
        default_idf = math.log(1 + self.n) + 1
        v = {t: (1 + math.log(c)) * self.idf.get(t, default_idf) for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    def similarities(self, resume: str, docs: list[str]) -> list[float]:
        r = self._vec(resume)
        out = []
        for d in docs:
            dv = self._vec(d)
            out.append(sum(w * dv.get(t, 0.0) for t, w in r.items()))
        return out


class OllamaMatcher:
    """Embeddings from a local model (default nomic-embed-text)."""

    name = "ollama"

    def __init__(self, client, model: str):
        self.client, self.model = client, model

    def similarities(self, resume: str, docs: list[str]) -> list[float]:
        prefix = "clustering: " if "nomic" in self.model else ""
        rv = self.client.embed(self.model, [prefix + resume[:6000]])[0]
        out: list[float] = []
        for i in range(0, len(docs), 16):
            batch = [prefix + d[:6000] for d in docs[i: i + 16]]
            for dv in self.client.embed(self.model, batch):
                out.append(_cos(rv, dv))
        return out


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _squash(raw: float, backend: str) -> float:
    lo, hi = CALIBRATION[backend]
    return max(0.0, min(1.0, (raw - lo) / (hi - lo)))


# ---------- the score ----------

@dataclass
class ScoreResult:
    score: float
    details: dict = field(default_factory=dict)


def score_jobs(
    resume: str,
    jobs: list[dict],
    profile: dict,
    weights: dict | None = None,
    matcher=None,
    extra_skills: dict | None = None,
) -> list[ScoreResult]:
    """Score many jobs at once. Each job is a dict with title, description, location, remote."""
    weights = {**DEFAULT_WEIGHTS, **(weights or {})}
    docs = [f"{j['title']}\n{j['description']}" for j in jobs]
    if matcher is None:
        matcher = TfidfMatcher(docs)
    sims = matcher.similarities(resume, docs) if docs else []

    resume_skills = sk.find_skills(resume, extra_skills)
    user_lvl = LEVELS.get(str(profile.get("level", "entry")).lower(), 1)
    have_years = float(profile.get("years_experience", 0) or 0)

    results = []
    for job, raw in zip(jobs, sims):
        semantic = _squash(raw, matcher.name)

        units = sk.requirement_units(job["description"], extra_skills)
        weight = {"required": 2.0, "preferred": 1.0, "mentioned": 1.0}
        met = [(g, k) for g, k in units if g & resume_skills]
        unmet = [(g, k) for g, k in units if not g & resume_skills]
        if units:
            total = sum(weight[k] for _, k in units)
            skills_score = sum(weight[k] for _, k in met) / total
        else:
            skills_score = None
        label = lambda g: " or ".join(sorted(g))  # noqa: E731

        lvl = job_level(job["title"])
        yrs = years_required(job["description"])
        fit_parts = {
            "seniority": _seniority_fit(lvl, user_lvl),
            "years": _years_fit(yrs, have_years),
            "location": _location_fit(job.get("location", ""), bool(job.get("remote")), profile),
        }
        fit = sum(fit_parts.values()) / len(fit_parts)

        parts = {"semantic": semantic, "skills": skills_score, "fit": fit}
        used = {k: w for k, w in weights.items() if parts.get(k) is not None}
        total_w = sum(used.values()) or 1.0
        reach = _reach_factor(fit_parts)
        score = 100 * reach * sum(parts[k] * w for k, w in used.items()) / total_w

        results.append(
            ScoreResult(
                score=round(score, 1),
                details={
                    "semantic": round(semantic, 3),
                    "semantic_raw": round(raw, 4),
                    "semantic_backend": matcher.name,
                    "skills": None if skills_score is None else round(skills_score, 3),
                    "fit": round(fit, 3),
                    "fit_parts": {k: round(v, 2) for k, v in fit_parts.items()},
                    "reach": reach,
                    "job_level": lvl,
                    "years_required": yrs,
                    "matched_skills": sorted({s for g, _ in met for s in g & resume_skills}),
                    "missing_required": sorted(label(g) for g, k in unmet if k == "required"),
                    "missing_other": sorted(label(g) for g, k in unmet if k != "required"),
                },
            )
        )
    return results


def pick_matcher(cfg: dict, corpus: list[str], ollama=None):
    """Use Ollama embeddings when asked for (or 'auto' and available), else TF-IDF."""
    mode = (cfg.get("scoring") or {}).get("embeddings", "auto")
    model = (cfg.get("scoring") or {}).get("embed_model", "nomic-embed-text")
    if mode in ("auto", "ollama") and ollama is not None:
        if ollama.available() and ollama.has_model(model):
            return OllamaMatcher(ollama, model)
        if mode == "ollama":
            log.warning("Ollama model %s not available; falling back to TF-IDF. Run: ollama pull %s", model, model)
    return TfidfMatcher(corpus)
