"""Load config.yaml (copied from config.example.yaml on first run)."""

from __future__ import annotations

import shutil
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config.example.yaml"


def load(path: str | Path = "config.yaml") -> dict:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"{p} not found. Run: python -m jobhunt init")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    base = p.resolve().parent
    # paths in config are relative to the config file
    for key in ("resume", "database", "output", "resume_json"):
        if cfg.get(key) and not Path(cfg[key]).expanduser().is_absolute():
            cfg[key] = str(base / cfg[key])
    cfg.setdefault("database", str(base / "jobs.db"))
    cfg.setdefault("profile", {})
    cfg.setdefault("sources", {})
    cfg.setdefault("scoring", {})
    cfg.setdefault("deep", {})
    cfg.setdefault("tailor", {})
    cfg.setdefault("output", str(base / "applications"))
    cfg.setdefault("ollama_url", "http://localhost:11434")
    return cfg


def init(path: str | Path = "config.yaml") -> bool:
    """Create config.yaml from the example. Returns False if it already exists."""
    p = Path(path)
    if p.exists():
        return False
    shutil.copy(EXAMPLE, p)
    return True


def load_raw(path: str | Path = "config.yaml") -> dict:
    """config.yaml exactly as written (paths not resolved), for editing."""
    p = Path(path)
    if not p.exists():
        return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")) or {}
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def save(path: str | Path, raw: dict) -> None:
    """Write config.yaml. The dashboard uses this; comments in the file are not kept,
    so the old file is copied to config.yaml.bak first."""
    p = Path(path)
    if p.exists():
        shutil.copy(p, p.with_name(p.name + ".bak"))
    p.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")
