"""Your resume versions: upload new ones and pick which one jobhunt uses.

Uploaded files go in resumes/ next to config.yaml (gitignored). The one in
use is whatever config.yaml's `resume:` points to, which may also be a file
outside resumes/ (like the one picked during setup).

Each version keeps its own resume.json (the structured copy you can fix on
the Resume page), so switching back and forth doesn't lose those edits.
"""

from __future__ import annotations

import re
import shutil
from datetime import datetime
from pathlib import Path

TYPES = (".pdf", ".tex", ".md", ".txt")
FOLDER = "resumes"
PARSED = ".parsed"  # resumes/.parsed/<path>.json: saved resume.json per version


def folder(base: Path) -> Path:
    return base / FOLDER


def _rel(base: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return str(path)


def list_all(base: Path, current: str | Path | None) -> list[dict]:
    """Every resume version, newest first. The one in use is marked active."""
    cur = Path(current).resolve() if current else None
    files = [p for p in folder(base).glob("*") if p.is_file() and p.suffix.lower() in TYPES]
    if cur and cur.exists() and cur not in {p.resolve() for p in files}:
        files.append(cur)
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for p in files:
        st = p.stat()
        out.append({
            "name": p.name,
            "path": _rel(base, p),
            "kind": p.suffix.lower().lstrip("."),
            "size_kb": max(1, round(st.st_size / 1024)),
            "added": datetime.fromtimestamp(st.st_mtime),
            "active": cur is not None and p.resolve() == cur,
        })
    return out


def safe_name(filename: str) -> str:
    stem, suffix = Path(filename).stem, Path(filename).suffix.lower()
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "", stem).strip(" .") or "resume"
    return f"{stem[:60]}{suffix}"


def add(base: Path, filename: str, data: bytes) -> Path:
    """Save an uploaded resume in resumes/. Same name, same bytes: reuse it."""
    suffix = Path(filename).suffix.lower()
    if suffix not in TYPES:
        raise ValueError("Resume must be .pdf, .tex, .md or .txt")
    if not data:
        raise ValueError("That file is empty")
    d = folder(base)
    d.mkdir(exist_ok=True)
    name = safe_name(filename)
    dest = d / name
    n = 2
    while dest.exists() and dest.read_bytes() != data:
        dest = d / f"{Path(name).stem}-{n}{suffix}"
        n += 1
    dest.write_bytes(data)
    return dest


def resolve(base: Path, rel: str) -> Path:
    """A path from the list back to a file, refusing anything outside base."""
    p = (base / rel).resolve()
    if p.suffix.lower() not in TYPES or not p.is_file():
        raise ValueError("No such resume")
    if not (p.is_relative_to(base.resolve())):
        raise ValueError("No such resume")
    return p


def _key(base: Path, path: Path) -> str:
    return _rel(base, path).replace("/", "__").replace("\\", "__") + ".json"


def switch(base: Path, old: str | Path | None, new: Path, resume_json: Path) -> None:
    """Move resume.json aside for the old version and bring back the new one's."""
    parsed = folder(base) / PARSED
    if old and resume_json.exists():
        parsed.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(resume_json, parsed / _key(base, Path(old)))
    saved = parsed / _key(base, new)
    if saved.exists():
        shutil.copyfile(saved, resume_json)
    else:
        resume_json.unlink(missing_ok=True)  # rebuilt from the new file on next use


def remove(base: Path, path: Path) -> Path:
    """Move a version out of the list (into resumes/.removed/; nothing is deleted)."""
    bin_ = folder(base) / ".removed"
    bin_.mkdir(parents=True, exist_ok=True)
    dest = bin_ / path.name
    n = 2
    while dest.exists():
        dest = bin_ / f"{path.stem}-{n}{path.suffix}"
        n += 1
    shutil.move(str(path), dest)
    return dest
