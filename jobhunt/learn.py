"""Train the pass-1 score on jobs you marked as good or bad fits.

The pass-1 score mixes meaning match, skills and fit checks with fixed weights
(50/35/15). Those weights are a guess. Once you've saved, applied to or hidden
enough jobs, Scout can learn its own weights from your choices:

    saved or applied  -> a good fit (1)
    hidden            -> not a fit (0)

The model is a small logistic regression over the numbers pass 1 already
works out for every job (no GPU, trains in under a second, plain Python).
It is only used when it ranks your held-out jobs better than the fixed
formula (higher AUC), and only when you turn it on (scoring.learned: true).

It can also be trained on a public labelled set of resume / job pairs
(scripts/get_eval_data.py downloads one) to check the method before you have
labels of your own:

    python -m jobhunt learn                         # from your board
    python -m jobhunt learn --pairs eval_data/fit_pairs.csv
    python -m jobhunt learn --save                  # keep it if it beats the formula
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import random
import sys
import time
from pathlib import Path

FEATURES = ["semantic", "skills", "has_skill_list", "seniority", "years", "location",
            "missing_required", "matched_skills", "formula"]
MIN_LABELS = 30          # in total
MIN_EACH = 10            # of good and of bad fits
MODEL_FILE = "learned_scorer.json"


def features(details: dict, score: float | None) -> list[float]:
    d = details or {}
    fp = d.get("fit_parts") or {}
    skills = d.get("skills")
    return [
        float(d.get("semantic") or 0.0),
        float(skills) if skills is not None else 0.5,
        0.0 if skills is None else 1.0,
        float(fp.get("seniority", 0.8)),
        float(fp.get("years", 0.8)),
        float(fp.get("location", 0.8)),
        float(min(len(d.get("missing_required") or []), 10)),
        float(min(len(d.get("matched_skills") or []), 20)),
        float(score or 0.0) / 100.0,
    ]


# ---------- data ----------

def formula_of(details: dict, score: float | None) -> float | None:
    """The fixed-formula score. With the learned score on, jobs.score holds the learned
    one and the formula's is kept in score_details.formula_score."""
    d = details or {}
    return d["formula_score"] if d.get("formula_score") is not None else score


def labels_from_board(conn) -> tuple[list[list[float]], list[int], list[str]]:
    """Good fit = you saved or applied (or filled the form); bad fit = you hid it.

    Your latest choice on a job counts (moving it back to New un-labels it). Auto mode's
    own applications don't count: they'd teach the score to trust itself. A job whose
    scores were cleared (its posting changed) uses the numbers saved when you marked it.
    """
    mine: dict[str, tuple[str, str | None]] = {}
    for r in conn.execute("SELECT job_id, value, features FROM events WHERE kind='status' "
                          "AND COALESCE(actor, 'you') != 'auto' ORDER BY id"):
        mine[r["job_id"]] = (r["value"], r["features"])
    rows = conn.execute(
        "SELECT j.id, j.status, j.score, j.score_details, a.state, a.note FROM jobs j "
        "LEFT JOIN applications a ON a.job_id = j.id").fetchall()
    X, y, ids = [], [], []
    for r in rows:
        auto_sent = (r["note"] or "").startswith("auto")
        if r["id"] in mine:
            value = mine[r["id"]][0]
            good, bad = value in ("saved", "applied"), value == "hidden"
        else:   # marked before Scout kept a log of your choices
            good = r["status"] == "saved" or (not auto_sent and (
                r["status"] == "applied" or r["state"] in ("submitted", "filled")))
            bad = r["status"] == "hidden"
        if not (good or bad):
            continue
        if r["score"] is not None:
            d = json.loads(r["score_details"] or "{}")
            x = features(d, formula_of(d, r["score"]))
        elif r["id"] in mine and mine[r["id"]][1]:
            x = json.loads(mine[r["id"]][1])
        else:
            continue
        if len(x) != len(FEATURES):
            continue
        X.append(x)
        y.append(1 if good else 0)
        ids.append(r["id"])
    return X, y, ids


LABELS = {"good fit": 1, "no fit": 0}


def labels_from_pairs(path: str | Path, potential: str = "drop", limit: int = 0,
                      profile: dict | None = None, seed: int = 7) -> tuple[list[list[float]], list[int], list[str]]:
    """A CSV with resume_text, job_description_text, label ("Good Fit" / "Potential Fit" / "No Fit")."""
    from . import scoring

    csv.field_size_limit(sys.maxsize if sys.maxsize < 2**31 else 2**31 - 1)
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    lab = dict(LABELS)
    if potential == "good":
        lab["potential fit"] = 1
    elif potential == "bad":
        lab["potential fit"] = 0
    rows = [r for r in rows if str(r.get("label", "")).strip().lower() in lab]
    random.Random(seed).shuffle(rows)
    if limit:
        rows = rows[:limit]
    profile = profile or {"level": "entry", "years_experience": 2, "remote_ok": True}
    jobs = [{"title": (r["job_description_text"].strip().split("\n", 1)[0])[:120],
             "description": r["job_description_text"], "location": "", "remote": True} for r in rows]
    matcher = scoring.TfidfMatcher([f"{j['title']}\n{j['description']}" for j in jobs] + [r["resume_text"] for r in rows])
    X, y, ids = [], [], []
    for i, (r, j) in enumerate(zip(rows, jobs)):
        res = scoring.score_jobs(r["resume_text"], [j], profile, matcher=matcher)[0]
        X.append(features(res.details, res.score))
        y.append(lab[r["label"].strip().lower()])
        ids.append(hashlib.sha1((r["resume_text"][:200] + j["description"][:200]).encode()).hexdigest()[:12])
    return X, y, ids


# ---------- the model ----------

def _sig(z: float) -> float:
    return 1 / (1 + math.exp(-max(-35.0, min(35.0, z))))


def train(X: list[list[float]], y: list[int], l2: float = 0.01, epochs: int = 400, lr: float = 0.3) -> dict:
    n, k = len(X), len(X[0])
    mean = [sum(r[j] for r in X) / n for j in range(k)]
    std = [math.sqrt(sum((r[j] - mean[j]) ** 2 for r in X) / n) or 1.0 for j in range(k)]
    Z = [[(r[j] - mean[j]) / std[j] for j in range(k)] for r in X]
    pos = sum(y) or 1
    neg = (n - sum(y)) or 1
    wt = [n / (2 * pos) if t else n / (2 * neg) for t in y]   # balance good and bad fits
    w, b = [0.0] * k, 0.0
    for _ in range(epochs):
        gw, gb = [0.0] * k, 0.0
        for z, t, c in zip(Z, y, wt):
            e = (_sig(sum(a * x for a, x in zip(w, z)) + b) - t) * c
            gb += e
            for j in range(k):
                gw[j] += e * z[j]
        w = [wj - lr * (g / n + l2 * wj) for wj, g in zip(w, gw)]
        b -= lr * gb / n
    return {"features": FEATURES, "mean": mean, "std": std, "weights": w, "bias": b}


def predict(model: dict, x: list[float]) -> float:
    z = sum(wj * (xj - m) / s for wj, xj, m, s in zip(model["weights"], x, model["mean"], model["std"]))
    return _sig(z + model["bias"])


def auc(y: list[int], s: list[float]) -> float:
    """Chance a random good fit scores above a random bad fit (0.5 = coin flip, 1 = perfect)."""
    pos = [v for t, v in zip(y, s) if t]
    neg = [v for t, v in zip(y, s) if not t]
    if not pos or not neg:
        return float("nan")
    order = sorted(range(len(s)), key=lambda i: s[i])
    ranks = [0.0] * len(s)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and s[order[j + 1]] == s[order[i]]:
            j += 1
        for t in range(i, j + 1):
            ranks[order[t]] = (i + j) / 2 + 1
        i = j + 1
    rp = sum(r for r, t in zip(ranks, y) if t)
    return (rp - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))


def _top_precision(y, s, k=10) -> float:
    top = sorted(range(len(s)), key=lambda i: -s[i])[:k]
    return sum(y[i] for i in top) / max(len(top), 1)


TEST_SHARE = 0.25


def held_out(job_id: str, share: float = TEST_SHARE) -> bool:
    """Is this job in the test part? Decided by its id alone, so a job never changes sides
    and a saved model has never seen the jobs it's checked on."""
    return int(hashlib.sha1(job_id.encode()).hexdigest(), 16) % 1000 < share * 1000


def evaluate(X, y, ids, test_share: float = TEST_SHARE, **kw) -> dict:
    """Train on most jobs, test on the rest (split by id, so it's the same split every run)."""
    test = [held_out(i, test_share) for i in ids]
    Xtr = [x for x, t in zip(X, test) if not t]
    ytr = [v for v, t in zip(y, test) if not t]
    Xte = [x for x, t in zip(X, test) if t]
    yte = [v for v, t in zip(y, test) if t]
    if len(set(ytr)) < 2 or len(set(yte)) < 2:
        return {"ok": False, "why": "need good and bad fits in both the training and the test part"}
    model = train(Xtr, ytr, **kw)
    learned = [predict(model, x) for x in Xte]
    formula = [x[FEATURES.index("formula")] for x in Xte]
    res = {"ok": True, "n_train": len(Xtr), "n_test": len(Xte), "good_share": round(sum(y) / len(y), 3),
           "auc_formula": round(auc(yte, formula), 3), "auc_learned": round(auc(yte, learned), 3),
           "top10_formula": round(_top_precision(yte, formula), 2), "top10_learned": round(_top_precision(yte, learned), 2)}
    res["better"] = res["auc_learned"] > res["auc_formula"]
    final = train(X, y, **kw)   # the kept model uses every label
    final.update({"trained_at": time.strftime("%Y-%m-%d %H:%M"), "n": len(X), "eval": dict(res)})
    res["model"] = final
    return res


def enough(y: list[int]) -> str | None:
    if len(y) < MIN_LABELS or sum(y) < MIN_EACH or len(y) - sum(y) < MIN_EACH:
        return (f"Scout needs at least {MIN_LABELS} marked jobs, with {MIN_EACH} good fits (saved or applied) and "
                f"{MIN_EACH} bad fits (hidden). You have {sum(y)} good and {len(y) - sum(y)} bad.")
    return None


def model_path(cfg: dict) -> Path:
    return Path(cfg.get("database") or "jobs.db").resolve().parent / MODEL_FILE


def load(cfg: dict) -> dict | None:
    """The learned scorer in use, or None (scoring.learned off, or none promoted yet)."""
    if not (cfg.get("scoring") or {}).get("learned"):
        return None
    return current(cfg)


def current(cfg: dict) -> dict | None:
    """The promoted model on disk, whether or not it's switched on."""
    p = model_path(cfg)
    if not p.exists():
        return None
    try:
        m = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    return m if m.get("features") == FEATURES else None


def learned_score(model: dict, details: dict, score: float) -> float:
    return round(100 * predict(model, features(details, score)), 1)
