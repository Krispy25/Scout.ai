"""Load your resume as plain text from .pdf, .tex, .md or .txt."""

from __future__ import annotations

import re
from pathlib import Path


def _from_tex(src: str) -> str:
    src = re.sub(r"(?m)(?<!\\)%.*$", "", src)                 # comments
    body = src.split(r"\begin{document}", 1)[-1].split(r"\end{document}", 1)[0]
    body = re.sub(r"\\(?:href)\{[^}]*\}\{([^}]*)\}", r"\1", body)
    # keep bullets and headings on their own lines so resume.json can find them
    body = re.sub(r"\\(?:item|resumeItem)\b\s*", "\n- ", body)
    body = re.sub(r"\\(?:begin|end)\{[^{}]*\}(?:\[[^\]]*\])?", "\n", body)
    body = re.sub(r"\\(?:sub)*section\*?\{([^{}]*)\}", r"\n\1\n", body)
    for _ in range(3):  # unwrap \cmd{text} -> text, a few levels deep
        body = re.sub(r"\\[a-zA-Z@]+\*?(?:\[[^\]]*\])?\{([^{}]*)\}", r" \1 ", body)
    body = re.sub(r"\\[a-zA-Z@]+\*?(?:\[[^\]]*\])?", " ", body)
    body = body.replace("\\\\", "\n").replace("{", " ").replace("}", " ")
    body = body.replace("$|$", "|").replace("$", "").replace("&", " ")
    body = re.sub(r"[ \t]+", " ", body)
    return re.sub(r"\n\s*\n+", "\n\n", body).strip()


def load_resume(path: str | Path) -> str:
    p = Path(path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"Resume not found: {p}. Set 'resume:' in config.yaml.")
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        text = "\n".join(page.extract_text() or "" for page in PdfReader(str(p)).pages)
    elif suffix == ".tex":
        text = _from_tex(p.read_text(encoding="utf-8", errors="ignore"))
    else:
        text = p.read_text(encoding="utf-8", errors="ignore")
    text = text.strip()
    if len(text) < 200:
        raise ValueError(
            f"Only got {len(text)} characters from {p.name}. If it's a scanned PDF, "
            "export it as text or point config at your .tex source instead."
        )
    return text
