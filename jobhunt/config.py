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
