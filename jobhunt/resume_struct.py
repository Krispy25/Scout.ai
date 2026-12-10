"""Turn resume text into structured sections, once, so it can be tailored.

The result is a plain dict that is saved as resume.json next to config.yaml.
You can open that file and fix anything the parser got wrong; tailoring
always starts from it.

Shape:
{
  "name": "Alex Rivera",
  "contact": ["Chicago, IL | alex@example.com | github.com/example"],
  "summary": "",                       # may be empty
  "sections": [
    {"title": "Experience", "kind": "entries",
     "entries": [{"heading": "Software Engineer - Acme (2025 - Present)",
                  "bullets": [{"id": "b1", "text": "Built ..."}]}]},
    {"title": "Skills", "kind": "skills", "items": ["Python", "SQL"]},
    {"title": "Education", "kind": "lines", "lines": ["B.S. ..."]}
  ]
}
"""

from __future__ import annotations

import json
import re
from pathlib import Path

KNOWN_HEADINGS = {
    "summary": "summary", "profile": "summary", "objective": "summary", "about": "summary",
    "professional summary": "summary", "about me": "summary",
    "experience": "entries", "work experience": "entries", "professional experience": "entries",
    "employment": "entries", "relevant experience": "entries", "research experience": "entries",
    "projects": "entries", "personal projects": "entries", "selected projects": "entries",
    "leadership": "entries", "activities": "entries", "leadership & activities": "entries",
    "volunteer": "entries", "volunteering": "entries",
    "skills": "skills", "technical skills": "skills", "core skills": "skills",
    "technologies": "skills", "tools": "skills", "languages & tools": "skills",
    "education": "lines", "certifications": "lines", "certificates": "lines",
    "awards": "lines", "honors": "lines", "honors & awards": "lines", "coursework": "lines",
    "relevant coursework": "lines", "publications": "lines", "interests": "lines",
}

_BULLET = re.compile(r"^\s*(?:[-*•▪◦·‣–]|\d+[.)])\s+")
_SPLIT_SKILLS = re.compile(r"\s*[,;|•·]\s*|\n")
_DATE = re.compile(r"(?i)\b(?:19|20)\d{2}\b|\bpresent\b|\bcurrent\b")
WRAP_WIDTH = 85   # a PDF line this long that doesn't end a sentence probably wrapped


def _wrapped(prev_line: str) -> bool:
    prev = prev_line.rstrip()
    return len(prev) >= WRAP_WIDTH and not prev.endswith((".", "!", "?", ":"))


def _heading_kind(line: str) -> str | None:
    s = line.strip().rstrip(":").strip()
    if not s or len(s) > 40 or _BULLET.match(line):
        return None
    key = re.sub(r"\s+", " ", s.lower())
    if key in KNOWN_HEADINGS:
        return KNOWN_HEADINGS[key]
    # unknown ALL-CAPS short line: treat as a plain section
    letters = [c for c in s if c.isalpha()]
    if letters and all(c.isupper() for c in letters) and len(s.split()) <= 4:
        return "lines"
    return None


def _title_case(s: str) -> str:
    s = s.strip().rstrip(":").strip()
    return s.title() if s.isupper() else s


def parse(text: str) -> dict:
    """Best-effort parse of plain resume text. Never drops a line of content."""
    lines = [ln.rstrip() for ln in text.splitlines()]
    out: dict = {"name": "", "contact": [], "summary": "", "sections": []}
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    first = lines[i].strip().rstrip(":").lower() if i < len(lines) else ""
    if i < len(lines) and first not in KNOWN_HEADINGS:  # first line is your name
        out["name"] = _title_case(lines[i]) if lines[i].isupper() else lines[i].strip()
        i += 1
    # contact lines until the first heading
    while i < len(lines) and _heading_kind(lines[i]) is None:
        if lines[i].strip():
            out["contact"].append(lines[i].strip())
        i += 1

    n = 0
    section: dict | None = None
    summary_lines: list[str] = []
    prev = ""
    for line in lines[i:]:
        last, prev = prev, line
        kind = _heading_kind(line)
        if kind is not None:
            if kind == "summary":
                section = {"title": _title_case(line), "kind": "summary"}
                continue
            section = {"title": _title_case(line), "kind": kind}
            if kind == "entries":
                section["entries"] = []
            elif kind == "skills":
                section["items"] = []
            else:
                section["lines"] = []
            out["sections"].append(section)
            continue
        if not line.strip() or section is None:
            continue
        if section["kind"] == "summary":
            summary_lines.append(line.strip())
        elif section["kind"] == "skills":
            body = _BULLET.sub("", line)
            # "Languages: Python, SQL" -> keep the items, drop the label
            if ":" in body and len(body.split(":", 1)[0].split()) <= 3:
                body = body.split(":", 1)[1]
            section["items"].extend(x.strip() for x in _SPLIT_SKILLS.split(body) if x.strip())
        elif section["kind"] == "entries":
            entries = section["entries"]
            if (not _BULLET.match(line) and entries and entries[-1]["bullets"]
                    and not _DATE.search(line) and (_wrapped(last) or line.strip()[:1].islower())):
                # the rest of a bullet that wrapped onto the next line
                entries[-1]["bullets"][-1]["text"] += " " + line.strip()
            elif _BULLET.match(line):
                if not section["entries"]:
                    section["entries"].append({"heading": "", "bullets": []})
                n += 1
                section["entries"][-1]["bullets"].append({"id": f"b{n}", "text": _BULLET.sub("", line).strip()})
            elif section["entries"] and not section["entries"][-1]["bullets"]:
                # second heading line (e.g. dates or location on their own line)
                section["entries"][-1]["heading"] += " | " + line.strip()
            else:
                section["entries"].append({"heading": line.strip(), "bullets": []})
        elif section["lines"] and not _BULLET.match(line) and _wrapped(last):
            section["lines"][-1] += " " + line.strip()
        else:
            section["lines"].append(_BULLET.sub("", line).strip())
    out["summary"] = " ".join(summary_lines)

    # Projects written as one bullet each ("- Ticket site: ...") have no heading:
    # keep them as bullets of one headless entry, which renders as a plain list.
    return out


def bullets(resume: dict) -> dict[str, str]:
    """Every bullet by id."""
    return {
        b["id"]: b["text"]
        for s in resume.get("sections", []) if s.get("kind") == "entries"
        for e in s["entries"] for b in e["bullets"]
    }


def to_text(resume: dict) -> str:
    """Plain-text version, used for scoring and for the no-invention checks."""
    parts = [resume.get("name", "")] + list(resume.get("contact", []))
    if resume.get("summary"):
        parts += ["", "SUMMARY", resume["summary"]]
    for s in resume.get("sections", []):
        parts += ["", s["title"].upper()]
        if s["kind"] == "entries":
            for e in s["entries"]:
                if e["heading"]:
                    parts.append(e["heading"])
                parts += [f"- {b['text']}" for b in e["bullets"]]
        elif s["kind"] == "skills":
            parts.append(", ".join(s["items"]))
        else:
            parts += s.get("lines", [])
    return "\n".join(parts).strip()


def load_or_create(resume_text: str, path: str | Path) -> dict:
    """Read resume.json if it exists, otherwise parse the resume and save it."""
    p = Path(path)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    data = parse(resume_text)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data
