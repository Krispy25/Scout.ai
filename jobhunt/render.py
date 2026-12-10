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


def patch_user_tex(src: str, replacements: dict[str, str]) -> tuple[str, list[str]]:
    """Swap the text of bullets in the user's own .tex.

    replacements maps original bullet text -> new text. Returns (new source,
    originals that couldn't be found). A swapped bullet loses inline formatting
    (bold, links) inside it; the rest of the document is untouched.
    """
    wanted = {re.sub(r"\s+", " ", k).strip().lower(): (k, v) for k, v in replacements.items()}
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
            if key in wanted:
                orig, new = wanted[key]
                found.add(key)
                line = line[:start] + tex_escape(new) + tail
        out.append(line)
    missing = [wanted[k][0] for k in wanted if k not in found]
    return "".join(out), missing
