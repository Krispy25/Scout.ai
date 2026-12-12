"""Keep a tailored resume to one page (`tailor.max_pages`, default 1).

Tailoring reorders bullets so the ones that match the job come first, so the
least useful bullets for this job are the last ones in each role. To fit the
page, Scout leaves out those bullets, least relevant first, and never removes a
role, a school, a section heading, contact details or the last bullet of a role.
Only if that isn't enough does it leave out the summary. Every cut is listed in
changes.md, and the original resume is never changed.

With Tectonic installed the real PDF is measured (a binary search over how many
bullets to cut, so only a handful of builds). Without it, Scout estimates the
length from the text so the .tex still fits when you build it elsewhere.
"""

from __future__ import annotations

import copy
import logging
import math
from pathlib import Path
from typing import Callable

from . import skills as sk
from .text import tokens

log = logging.getLogger(__name__)

# rough page model for the built-in template (11pt, 0.55in margins, US letter)
CHARS_PER_LINE = 92
LINES_PER_PAGE = 52


def settings(cfg: dict) -> int:
    """Pages allowed; 0 means no limit."""
    try:
        n = int(((cfg.get("tailor") or {}).get("max_pages", 1)))
    except (TypeError, ValueError):
        n = 1
    return max(0, n)


def page_count(pdf_path: str | Path) -> int:
    from pypdf import PdfReader
    return len(PdfReader(str(pdf_path)).pages)


def _lines(text: str, width: int = CHARS_PER_LINE) -> int:
    return max(1, math.ceil(len(text or "") / width))


def estimate_lines(resume: dict) -> int:
    """About how many lines of 11pt text the built-in template uses."""
    n = 3 + len(resume.get("contact") or [])          # big name, then one contact item per line
    if resume.get("summary"):
        n += 2 + _lines(resume["summary"])
    for s in resume.get("sections") or []:
        n += 2                                         # heading and its rule
        if s.get("kind") == "entries":
            for e in s.get("entries") or []:
                if e.get("heading"):
                    n += 2 if "|" in e["heading"] or "," in e["heading"] else 1
                n += sum(_lines(b.get("text", ""), CHARS_PER_LINE - 3) for b in e.get("bullets") or [])
        elif s.get("kind") == "skills":
            n += _lines(", ".join(s.get("items") or []))
        else:
            n += sum(_lines(x) for x in s.get("lines") or [])
    return n


def cut_order(resume: dict, job: dict, extra=None) -> list[str]:
    """Bullet ids to leave out, first to last: least relevant to the job first.

    The first bullet of each role always stays. Among equally weak bullets, ones
    further down the page (older roles) go first.
    """
    want = sk.find_skills(job.get("description") or "", extra)
    job_toks = set(tokens(job.get("description") or ""))
    cands = []
    pos = 0
    for s in resume.get("sections") or []:
        if s.get("kind") != "entries":
            continue
        for e in s.get("entries") or []:
            bullets = e.get("bullets") or []
            for i, b in enumerate(bullets):
                pos += 1
                if i == 0:
                    continue
                text = b.get("text", "")
                toks = set(tokens(text))
                rel = 3 * len(sk.find_skills(text, extra) & want) + len(toks & job_toks) / (len(toks) ** 0.5 + 1)
                # a bullet lower in its role was already ranked lower by tailoring
                cands.append((rel - 0.01 * i, -pos, b["id"]))
    cands.sort()
    return [bid for _, _, bid in cands]


def without(resume: dict, drop: set[str], drop_summary: bool = False) -> dict:
    out = copy.deepcopy(resume)
    for s in out.get("sections") or []:
        for e in s.get("entries") or []:
            e["bullets"] = [b for b in e.get("bullets") or [] if b["id"] not in drop]
    if drop_summary:
        out["summary"] = ""
    return out


def fit(resume: dict, job: dict, max_pages: int = 1, measure: Callable[[dict], int | None] | None = None,
        extra=None, allow_summary: bool = True) -> tuple[dict, list[dict], int | None]:
    """Cut the fewest bullets so the resume fits max_pages.

    measure(resume) builds it and returns its page count, or None when it can't
    (then the length is estimated). Returns (resume, cuts, pages) where cuts are
    {"where", "text"} and pages is the measured count (None if estimated).
    """
    if max_pages <= 0:
        return resume, [], None
    order = cut_order(resume, job, extra)
    budget = LINES_PER_PAGE * max_pages

    def fits(n: int, summary: bool = False) -> tuple[bool, int | None]:
        cand = without(resume, set(order[:n]), summary)
        pages = measure(cand) if measure else None
        if pages is None:
            return estimate_lines(cand) <= budget, None
        return pages <= max_pages, pages

    ok, pages = fits(0)
    if ok:
        return resume, [], pages
    # binary search for the fewest cuts that fit
    lo, hi = 1, len(order)
    ok_hi, pages_hi = fits(hi) if order else (False, pages)
    summary = False
    if not ok_hi and not allow_summary:
        log.warning("resume is still over %d page(s) after cutting every extra bullet", max_pages)
        return without(resume, set(order)), _cuts(resume, order, False), pages_hi
    if not ok_hi:
        ok_s, pages_s = fits(hi, summary=True)
        summary = True
        if not ok_s:
            log.warning("resume is still over %d page(s) after cutting every extra bullet and the summary",
                        max_pages)
            best = without(resume, set(order), True)
            return best, _cuts(resume, order, True), pages_s
        best_n, best_pages = hi, pages_s
    else:
        best_n, best_pages = hi, pages_hi
    while lo < hi:
        mid = (lo + hi) // 2
        ok_mid, pages_mid = fits(mid, summary)
        if ok_mid:
            hi, best_n, best_pages = mid, mid, pages_mid
        else:
            lo = mid + 1
    cut = order[:best_n]
    return without(resume, set(cut), summary), _cuts(resume, cut, summary), best_pages


def _cuts(resume: dict, ids: list[str], summary: bool) -> list[dict]:
    by_id = {}
    for s in resume.get("sections") or []:
        for e in s.get("entries") or []:
            for b in e.get("bullets") or []:
                by_id[b["id"]] = (e.get("heading") or s.get("title") or "", b.get("text", ""))
    out = [{"where": f"bullet {i} ({by_id[i][0]})", "text": by_id[i][1]} for i in ids if i in by_id]
    if summary and resume.get("summary"):
        out.append({"where": "summary", "text": resume["summary"]})
    return out
