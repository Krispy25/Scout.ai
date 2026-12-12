"""Turn a structured resume into LaTeX, and LaTeX into a PDF.

The PDF is built with Tectonic (free, one download, fetches the LaTeX
packages it needs on first use): https://tectonic-typesetting.github.io
  macOS:   brew install tectonic
  Windows: see the link above (one .exe)
Without Tectonic you still get the .tex file to compile yourself
(for example by pasting it into Overleaf).

If your resume is your own .tex file, `patch_user_tex` keeps your template
and only swaps the text of bullets that were reworded.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path

import jinja2

log = logging.getLogger(__name__)

TEMPLATES = Path(__file__).parent / "templates"

_TEX_ESCAPES = {
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_",
    "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
}
_TEX_RE = re.compile("|".join(re.escape(k) for k in _TEX_ESCAPES))


def tex_escape(s) -> str:
    return _TEX_RE.sub(lambda m: _TEX_ESCAPES[m.group()], str(s or ""))


_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_WHEN = rf"(?:(?:{_MONTH}\s+)?(?:19|20)\d{{2}}|present|current|now)"
_DATES = re.compile(rf"(?i)\s*[(,]?\s*({_WHEN}(?:\s*[-–—]+\s*{_WHEN})?)\s*\)?\s*$")
_PLACE = re.compile(r"\s+((?:[A-Z][a-zA-Z.]+\s)?[A-Z][a-zA-Z.]+,\s*(?:[A-Z]{2}|[A-Z][a-z]+)|Remote)\s*$")
_ORG_WORDS = {"university", "college", "inc", "inc.", "llc", "lab", "labs", "institute", "school", "state",
              "center", "company", "co.", "corp", "corp.", "group", "bank", "hospital", "club", "team"}


def split_heading(heading: str) -> dict:
    """'Analyst - Acme Jan. 2025 - May 2025 | Acme Inc. Chicago, IL' ->
    {title, dates, org, place}, so the template can put dates and places on the right."""
    first, _, second = (heading or "").partition(" | ")
    out = {"title": first.strip(), "dates": "", "org": second.strip(), "place": ""}
    m = _DATES.search(out["title"])
    if m and m.start() > 0:
        out["dates"], out["title"] = m.group(1).strip(), out["title"][: m.start()].strip(" ,(-–—")
    if out["org"]:
        m = _PLACE.search(out["org"])
        if m and m.start() > 0:
            place, cut = m.group(1).strip(), m.start()
            words = place.split(",")[0].split()
            if len(words) == 2 and words[0].lower() in _ORG_WORDS:  # "University Boulder, CO"
                place, cut = place.split(" ", 1)[1], cut + 1 + len(words[0])
            out["place"], out["org"] = place, out["org"][:cut].strip(" ,")
        if not out["dates"]:
            m = _DATES.search(out["org"])
            if m and m.start() > 0:
                out["dates"], out["org"] = m.group(1).strip(), out["org"][: m.start()].strip(" ,(-–—")
    return out


def _env() -> jinja2.Environment:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES)),
        block_start_string=r"\BLOCK{", block_end_string="}",
        variable_start_string=r"\VAR{", variable_end_string="}",
        comment_start_string=r"\#{", comment_end_string="}",
        trim_blocks=True, lstrip_blocks=True, autoescape=False,
        undefined=jinja2.StrictUndefined,
    )
    env.filters["tex"] = tex_escape
    env.filters["split_heading"] = split_heading
    return env


def to_tex(resume: dict, template: str = "resume.tex.j2") -> str:
    return _env().get_template(template).render(
        name=resume.get("name", ""),
        contact=resume.get("contact", []),
        summary=resume.get("summary", ""),
        sections=resume.get("sections", []),
    )


def tectonic_path() -> str | None:
    return shutil.which("tectonic")


def compile_pdf(tex_path: str | Path, timeout: int = 180) -> Path | None:
    """Compile with Tectonic. Returns the PDF path, or None if Tectonic isn't installed."""
    exe = tectonic_path()
    tex_path = Path(tex_path)
    if not exe:
        return None
    proc = subprocess.run(
        [exe, "--keep-logs", "--outdir", str(tex_path.parent), str(tex_path)],
        capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError("Tectonic failed:\n" + (proc.stderr or proc.stdout)[-2000:])
    return tex_path.with_suffix(".pdf")


# ---------- keep the user's own .tex ----------

def _plain(tex_fragment: str) -> str:
    """Rough plain text of a LaTeX fragment, for matching bullets."""
    s = re.sub(r"\\href\{[^}]*\}\{([^}]*)\}", r"\1", tex_fragment)
    for _ in range(3):
        s = re.sub(r"\\[a-zA-Z@]+\*?(?:\[[^\]]*\])?\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\\([&%$#_{}])", r"\1", s)
    s = re.sub(r"\\[a-zA-Z@]+\*?", " ", s).replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", s).strip().lower()


_ITEM = re.compile(r"(\\(?:item|resumeItem)\b\s*)(\{)?")


def patch_user_tex(src: str, replacements: dict[str, str], drop: set[str] | None = None) -> tuple[str, list[str]]:
    """Swap the text of bullets in the user's own .tex.

    replacements maps original bullet text -> new text. drop holds original
    bullet texts to leave out (to fit one page); only a bullet that sits alone
    on its line is removed. Returns (new source, originals that couldn't be
    found). A swapped bullet loses inline formatting (bold, links) inside it;
    the rest of the document is untouched.
    """
    wanted = {re.sub(r"\s+", " ", k).strip().lower(): (k, v) for k, v in replacements.items()}
    gone = {re.sub(r"\s+", " ", k).strip().lower() for k in (drop or set())}
    found: set[str] = set()
    out: list[str] = []
    for line in src.splitlines(keepends=True):
        m = _ITEM.search(line)
        if m:
            start = m.end()
            if m.group(2):  # \resumeItem{...}: find the matching brace
                depth, end = 1, start
                while end < len(line) and depth:
                    depth += {"{": 1, "}": -1}.get(line[end], 0) if line[end - 1] != "\\" else 0
                    end += 1
                body, tail = line[start:end - 1], line[end - 1:]
            else:
                stripped = line[start:].rstrip("\n")
                body, tail = stripped, line[start + len(stripped):]
            key = _plain(body)
            rest = tail[1:] if m.group(2) else tail       # after \resumeItem's own closing brace
            if key in gone and not line[:m.start()].strip() and not rest.strip():
                continue                                  # leave this bullet out
            if key in wanted:
                orig, new = wanted[key]
                found.add(key)
                line = line[:start] + tex_escape(new) + tail
        out.append(line)
    missing = [wanted[k][0] for k in wanted if k not in found]
    return "".join(out), missing
