"""Tailor a resume for one job, without inventing anything.

Two layers:

1. Reorder (always, no model needed). Bullets inside each role move so the
   ones that match the job come first, project entries are ordered by how
   well they match, and matching skills move to the front of the skills list.
   Roles stay in date order.
2. Reword (when a local model is available). The model rewrites the summary
   and bullets to use the posting's language. Every rewrite is checked:
     - it may not mention a skill the resume doesn't already show,
     - it may not add a number that isn't in the original bullet,
     - it may not grow much longer than the original.
   A rewrite that fails a check is dropped and the original kept; the reason
   is listed so you can see what the model tried.

Skills the job asks for that your resume doesn't show are listed as gaps.
They are never added.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field

from . import resume_struct as rs
from . import skills as sk
from .text import tokens

log = logging.getLogger(__name__)

MAX_GROWTH = 1.5      # a rewrite may be at most 1.5x the original length (+20 chars)
_NUM = re.compile(r"\d+(?:[.,]\d+)?")


@dataclass
class Change:
    where: str          # "summary", "bullet b3", "order: Experience", "skills order"
    before: str
    after: str
    why: str = ""


@dataclass
class TailorResult:
    resume: dict
    changes: list[Change] = field(default_factory=list)
    rejected: list[Change] = field(default_factory=list)   # rewrites that failed a check
    gaps: list[str] = field(default_factory=list)          # job skills the resume doesn't show
    matched: list[str] = field(default_factory=list)
    reworded_by: str | None = None                          # model name, or None
    cut: list[dict] = field(default_factory=list)           # left out to fit one page {"where", "text"}


# ---------- relevance ----------

def _relevance(text: str, job_skill_set: set[str], job_tokens: set[str], extra=None) -> float:
    found = sk.find_skills(text, extra)
    toks = set(tokens(text))
    return 3 * len(found & job_skill_set) + len(toks & job_tokens) / (len(toks) ** 0.5 + 1)


def _stable_sort(items: list, key) -> list:
    """Sort by key descending; ties keep their original order."""
    return [x for _, _, x in sorted(((-key(x), i, x) for i, x in enumerate(items)), key=lambda t: (t[0], t[1]))]


def reorder(resume: dict, job: dict, extra=None) -> tuple[dict, list[Change]]:
    out = copy.deepcopy(resume)
    jskills = set(sk.job_skills(job["description"], extra))
    jtoks = set(tokens(f"{job['title']}\n{job['description']}"))
    changes: list[Change] = []
    for s in out["sections"]:
        if s["kind"] == "entries":
            for e in s["entries"]:
                before = [b["id"] for b in e["bullets"]]
                e["bullets"] = _stable_sort(e["bullets"], lambda b: _relevance(b["text"], jskills, jtoks, extra))
                after = [b["id"] for b in e["bullets"]]
                if before != after:
                    changes.append(Change(f"bullet order: {e['heading'] or s['title']}",
                                          ", ".join(before), ", ".join(after), "most relevant first"))
            if "project" in s["title"].lower() and len(s["entries"]) > 1:
                before = [e["heading"] for e in s["entries"]]
                s["entries"] = _stable_sort(
                    s["entries"],
                    lambda e: _relevance(e["heading"] + " " + " ".join(b["text"] for b in e["bullets"]),
                                         jskills, jtoks, extra),
                )
                after = [e["heading"] for e in s["entries"]]
                if before != after:
                    changes.append(Change(f"order: {s['title']}", " / ".join(before), " / ".join(after),
                                          "most relevant project first"))
        elif s["kind"] == "skills":
            before = list(s["items"])
            s["items"] = _stable_sort(s["items"], lambda it: 1 if sk.find_skills(it, extra) & jskills else 0)
            if before != s["items"]:
                changes.append(Change("skills order", ", ".join(before), ", ".join(s["items"]),
                                      "skills this job asks for first"))
    return out, changes


# ---------- no-invention checks ----------

def check_rewrite(original: str, rewrite: str, resume_skills: set[str], extra=None,
                  allow_numbers_from: str = "") -> str | None:
    """Return why a rewrite is not allowed, or None if it's fine."""
    rewrite = rewrite.strip()
    if not rewrite:
        return "empty"
    new_skills = sk.find_skills(rewrite, extra) - resume_skills - sk.find_skills(original, extra)
    if new_skills:
        return "mentions skills not on your resume: " + ", ".join(sorted(new_skills))
    allowed_nums = set(_NUM.findall(original + " " + allow_numbers_from))
    new_nums = [x for x in _NUM.findall(rewrite) if x not in allowed_nums]
    if new_nums:
        return "adds numbers not in the original: " + ", ".join(new_nums)
    if len(rewrite) > MAX_GROWTH * len(original) + 20:
        return f"much longer than the original ({len(rewrite)} vs {len(original)} characters)"
    return None


# ---------- rewording with the local model ----------

SYSTEM = """You tailor resumes. You may only REWORD what the resume already says so it uses
the job posting's language and leads with what the job cares about. You must NEVER add a
skill, tool, technology, metric, number, employer, title or responsibility that the original
text doesn't state. If a bullet doesn't relate to the job, return it unchanged.
Reply with a single JSON object and nothing else."""

PROMPT = """JOB: {title} at {company}

JOB DESCRIPTION:
{description}

FULL RESUME (for facts only):
{resume}

Rewrite the summary and each bullet below for this job. Keep each bullet about the same
length, start with a strong past-tense verb (present tense for a current role), and keep
every fact exactly as true as the original.

CURRENT SUMMARY: {summary}

BULLETS:
{bullets}

Return JSON:
{{
  "summary": "<2 sentences, only facts from the resume; empty string if there's not enough to say>",
  "bullets": {{"<bullet id>": "<rewritten bullet>", ...}}
}}"""


def reword(ollama, model: str, resume: dict, job: dict, extra=None) -> tuple[dict, list[Change], list[Change]]:
    full_text = rs.to_text(resume)
    by_id = rs.bullets(resume)
    reply = ollama.chat_json(
        model,
        SYSTEM,
        PROMPT.format(
            title=job["title"],
            company=job.get("company", ""),
            description=job["description"][:5000],
            resume=full_text[:5000],
            summary=resume.get("summary") or "(none)",
            bullets="\n".join(f"{k}: {v}" for k, v in by_id.items()),
        ),
    )
    return apply_rewrites(resume, reply.get("summary"), reply.get("bullets"), extra)


def apply_rewrites(resume: dict, summary, rewrites, extra=None) -> tuple[dict, list[Change], list[Change]]:
    """Apply a proposed summary and {bullet id: new text}, keeping only rewrites
    that pass the no-invention checks. Used for the local model's rewrites and for
    rewrites Claude sends through the MCP server."""
    out = copy.deepcopy(resume)
    full_text = rs.to_text(resume)
    resume_skills = sk.find_skills(full_text, extra)
    by_id = rs.bullets(resume)
    changes: list[Change] = []
    rejected: list[Change] = []

    new_summary = str(summary or "").strip()
    old_summary = resume.get("summary") or ""
    if new_summary and new_summary != old_summary:
        # a summary may only use facts and numbers from anywhere on the resume
        why = check_rewrite(old_summary or full_text, new_summary, resume_skills, extra,
                            allow_numbers_from=full_text)
        if why and not (old_summary == "" and why.startswith("much longer")):
            rejected.append(Change("summary", old_summary, new_summary, why))
        else:
            out["summary"] = new_summary
            changes.append(Change("summary", old_summary, new_summary, "reworded for this job"))

    if not isinstance(rewrites, dict):
        rewrites = {}
    for s in out["sections"]:
        if s["kind"] != "entries":
            continue
        for e in s["entries"]:
            for b in e["bullets"]:
                new = rewrites.get(b["id"])
                if not isinstance(new, str) or new.strip() == b["text"]:
                    continue
                new = new.strip().lstrip("-•* ").strip()
                why = check_rewrite(b["text"], new, resume_skills, extra)
                if why:
                    rejected.append(Change(f"bullet {b['id']}", b["text"], new, why))
                else:
                    changes.append(Change(f"bullet {b['id']}", b["text"], new, "reworded for this job"))
                    b["text"] = new
    unknown = set(rewrites) - set(by_id)
    if unknown:
        log.info("rewrites for unknown bullet ids were ignored: %s", sorted(unknown))
    return out, changes, rejected


# ---------- all together ----------

def tailor(resume: dict, job: dict, ollama=None, model: str | None = None, extra=None,
           rewrites: dict | None = None, reworded_by: str = "claude") -> TailorResult:
    """rewrites: {"summary": str, "bullets": {id: text}} written elsewhere (Claude through
    MCP). When given, they're checked and used instead of asking the local model."""
    full_text = rs.to_text(resume)
    have = sk.find_skills(full_text, extra)
    units = sk.requirement_units(job["description"], extra)
    gaps = sorted(" or ".join(sorted(g)) + ("" if k == "required" else f" ({k})")
                  for g, k in units if not g & have)
    matched = sorted({s for g, _ in units for s in g & have})

    current, changes = reorder(resume, job, extra)
    rejected: list[Change] = []
    used = None
    if rewrites is not None:
        current, more, rejected = apply_rewrites(current, rewrites.get("summary"), rewrites.get("bullets"), extra)
        changes += more
        used = reworded_by
    elif ollama is not None and model:
        try:
            if ollama.available() and ollama.has_model(model):
                current, more, rejected = reword(ollama, model, current, job, extra)
                changes += more
                used = model
            else:
                log.warning("Model %s not available; only reordering. Run: ollama pull %s", model, model)
        except Exception as e:  # a bad model reply still leaves a useful reordered resume
            log.warning("Rewording failed, kept the reordered resume: %s", e)
    return TailorResult(current, changes, rejected, gaps, matched, used)


def changes_markdown(result: TailorResult, job: dict) -> str:
    """A readable list of what changed, for review before sending."""
    lines = [f"# Tailored for {job['title']} at {job.get('company', '')}", ""]
    if result.reworded_by:
        who = "Claude" if result.reworded_by == "claude" else f"`{result.reworded_by}` (local)"
        lines.append(f"Reworded by {who}. Every change below was checked "
                     "for new skills, new numbers and length.")
    else:
        lines.append("Reordered only (no local model was available to reword).")
    lines += ["", f"**Matches:** {', '.join(result.matched) or '-'}",
              f"**Gaps, not added:** {', '.join(result.gaps) or '-'}", ""]
    lines.append("## Changes")
    if not result.changes:
        lines.append("None.")
    for c in result.changes:
        lines += [f"### {c.where}", f"- before: {c.before or '(empty)'}", f"- after: {c.after}", ""]
    if result.cut:
        lines += ["## Left out to fit one page", "",
                  "These matter least for this job. Your original resume still has them.", ""]
        for c in result.cut:
            lines += [f"- {c['where']}: {c['text']}"]
        lines.append("")
    if result.rejected:
        lines += ["## Rewrites that were blocked", ""]
        for c in result.rejected:
            lines += [f"### {c.where}: {c.why}", f"- original: {c.before}", f"- model tried: {c.after}", ""]
    return "\n".join(lines).rstrip() + "\n"
