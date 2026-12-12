"""Scout gets better the more you use it: the feedback loop.

Everything here stays in jobs.db and files next to it. Nothing is sent anywhere.

1. Signals. Every time you save, apply to or hide a job, Scout notes the score and
   board position the job had then, and the pass-1 numbers behind it (table
   `events`). Thumbs up / down on Ask Scout answers, with your correction, go in
   `ask_turns`. Fixes you make to a filled application form are counted too.
2. Retraining with a guard. `retrain()` fits a new learned score when enough new
   jobs are marked, and promotes it only if it ranks held-out jobs better than the
   fixed formula and no worse than the learned score in use. Held-out jobs are
   picked by id (learn.held_out), and a promoted model is trained without them, so
   every model is checked on jobs it has never seen. Every candidate is saved in
   `scorer_history/`, so `rollback()` can go back one step. If the score in use
   starts losing to the fixed formula, it's retired automatically.
3. Your own test set. Answers you rated become test questions (`replay()`): a
   thumbs-up answer must keep finding the passage it cited, and a corrected wrong
   answer should, once fixed, contain your correction.
4. Tracking. Eval runs and scorer checks are stored in `metrics`; `progress()`
   sums up how Scout is doing week by week (how often a top-10 job is one you
   keep, how often Ask Scout's answers were good, how many form fields you fixed).

Turning things on (all off or harmless by default):
    learning.log: true      keep Ask Scout questions for thumbs and replay (default on;
                            the job choices are logged regardless, they're already in jobs.db)
    learning.auto: false    retrain after each hourly run
    scoring.learned: false  use the promoted learned score on the board
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from . import learn

log = logging.getLogger(__name__)

HISTORY_DIR = "scorer_history"
MIN_TEST_EACH = 3        # good and bad fits the held-out part must have before any verdict
TOLERANCE = 0.005        # a new model may tie the one in use within this much AUC
KEEP_TURNS = 2000        # unrated Ask Scout turns kept (rated ones are kept until you forget them)
KEEP_CANDIDATES = 30     # rejected candidates kept in scorer_history (promoted ones are always kept)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _settings(cfg: dict | None) -> dict:
    lc = (cfg or {}).get("learning") or {}
    return {"log": lc.get("log", True) is not False, "auto": bool(lc.get("auto")),
            "min_new_labels": int(lc.get("min_new_labels", 10)), "margin": float(lc.get("margin", 0.01))}


# ---------- 1. signals ----------

def log_status(conn, job_id: str, status: str, by: str = "you") -> None:
    """Called by db.set_status before the change, so the score and rank are what you saw."""
    try:
        row = conn.execute("SELECT score, deep_score, score_details, active FROM jobs WHERE id=?", (job_id,)).fetchone()
        shown = rank = feats = None
        if row is not None and row["score"] is not None:
            shown = row["deep_score"] if row["deep_score"] is not None else row["score"]
            d = json.loads(row["score_details"] or "{}")
            feats = json.dumps(learn.features(d, learn.formula_of(d, row["score"])))
            rank = 1 + conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE active=1 AND score IS NOT NULL AND status != 'hidden' "
                "AND id != ? AND COALESCE(deep_score, score) > ?", (job_id, shown)).fetchone()[0]
        conn.execute("INSERT INTO events (at, kind, job_id, value, actor, score, rank, features) "
                     "VALUES (?, 'status', ?, ?, ?, ?, ?, ?)", (_now(), job_id, status, by, shown, rank, feats))
    except Exception as e:  # a log line must never stop you from saving a job
        log.warning("couldn't log the status change: %s", e)


def log_form(conn, job_id: str, checked: int, corrected: int) -> None:
    """checked = fields Scout filled and was sure of; corrected = how many of those you changed."""
    if not checked:
        return
    conn.execute("INSERT INTO events (at, kind, job_id, value, actor) VALUES (?, 'form', ?, ?, 'you')",
                 (_now(), job_id, json.dumps({"checked": int(checked), "corrected": int(corrected)})))
    conn.commit()


def log_turn(conn, cfg: dict, question: str, job_id: str | None, out: dict, sent: list[str],
             cited: list[str], model: str, secs: float) -> int | None:
    """One Ask Scout answer, so you can rate it. Returns its id (None when logging is off)."""
    if conn is None or not _settings(cfg)["log"]:
        return None
    try:
        cur = conn.execute(
            "INSERT INTO ask_turns (at, question, job_id, reply, answered, check_note, sent, cited, model, secs) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (_now(), question[:2000], job_id, (out.get("reply") or "")[:2000], int(bool(out.get("answered"))),
             out.get("check") or "", json.dumps(sent), json.dumps(cited), model, round(secs, 2)))
        conn.execute("DELETE FROM ask_turns WHERE vote IS NULL AND id <= ?", (cur.lastrowid - KEEP_TURNS,))
        conn.commit()
        return cur.lastrowid
    except Exception as e:
        log.warning("couldn't log the Ask Scout turn: %s", e)
        return None


def vote(conn, turn_id: int, value: int, correction: str = "") -> bool:
    """Thumbs up (1) or down (-1) on an answer; a correction is what the right answer is."""
    if value not in (1, -1):
        raise ValueError("vote must be 1 or -1")
    correction = " ".join((correction or "").split())[:500]
    cur = conn.execute("UPDATE ask_turns SET vote=?, correction=?, voted_at=? WHERE id=?",
                       (value, correction or None, _now(), int(turn_id)))
    conn.commit()
    return cur.rowcount == 1


def forget(conn) -> dict:
    """Delete every logged choice, question and rating (jobs, statuses and scores stay)."""
    n = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("events", "ask_turns")}
    conn.execute("DELETE FROM events")
    conn.execute("DELETE FROM ask_turns")
    conn.commit()
    return n


# ---------- 4. tracking ----------

def record_metric(conn, kind: str, data: dict, note: str = "") -> None:
    conn.execute("INSERT INTO metrics (at, kind, note, data) VALUES (?, ?, ?, ?)",
                 (_now(), kind, note, json.dumps(data)))
    conn.commit()


def last_metric(conn, kind: str, note: str | None = None) -> dict | None:
    q = "SELECT at, note, data FROM metrics WHERE kind=?" + (" AND note=?" if note is not None else "")
    row = conn.execute(q + " ORDER BY id DESC LIMIT 1", (kind, note) if note is not None else (kind,)).fetchone()
    if row is None:
        return None
    return {"at": row["at"], "note": row["note"], **json.loads(row["data"])}


# how much a measure may move the wrong way before Scout calls it a regression
WORSE = {"retrieval_hit": -0.02, "retrieval_recall": -0.02, "mrr_at_10": -0.03, "accuracy": -0.03,
         "hallucination_rate": 0.0, "false_refusal_rate": 0.05, "kept_sources": -0.05, "fixed": -0.1,
         "still_good": -0.05}
HIGHER_IS_WORSE = {"hallucination_rate", "false_refusal_rate"}


def compare(prev: dict | None, cur: dict) -> list[str]:
    """Plain-words warnings for measures that got worse since the last run."""
    if not prev:
        return []
    out = []
    for k, limit in WORSE.items():
        a, b = prev.get(k), cur.get(k)
        if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
            continue
        change = b - a
        if (k in HIGHER_IS_WORSE and change > limit) or (k not in HIGHER_IS_WORSE and change < limit):
            out.append(f"{k} got worse: {a} -> {b} (last run {prev.get('at', '')[:10]})")
    p95a, p95b = prev.get("latency_p95_s"), cur.get("latency_p95_s")
    if isinstance(p95a, (int, float)) and isinstance(p95b, (int, float)) and p95a and p95b > 1.5 * p95a:
        out.append(f"answers got slower: p95 {p95a}s -> {p95b}s")
    return out


def _week(iso: str) -> str:
    y, w, _ = datetime.fromisoformat(iso).isocalendar()
    return f"{y}-W{w:02d}"


def weekly(conn, weeks: int = 8) -> list[dict]:
    """Week by week, newest last: how your choices matched the scores you saw, Ask Scout
    ratings, and form fields you had to fix."""
    out: dict[str, dict] = {}

    def w(key):
        return out.setdefault(key, {"week": key, "judged": 0, "kept": 0, "top10": 0, "top10_kept": 0,
                                    "auc": None, "_s": [], "_y": [], "up": 0, "down": 0,
                                    "fields_checked": 0, "fields_fixed": 0})
    last: dict[tuple[str, str], tuple] = {}
    for r in conn.execute("SELECT at, job_id, value, score, rank FROM events WHERE kind='status' "
                          "AND COALESCE(actor,'you') != 'auto' AND value IN ('saved','applied','hidden') ORDER BY id"):
        last[(_week(r["at"]), r["job_id"])] = (r["value"], r["score"], r["rank"])
    for (wk, _), (value, score, rank) in last.items():
        b = w(wk)
        kept = value != "hidden"
        b["judged"] += 1
        b["kept"] += kept
        if rank is not None and rank <= 10:
            b["top10"] += 1
            b["top10_kept"] += kept
        if score is not None:
            b["_s"].append(score)
            b["_y"].append(int(kept))
    for r in conn.execute("SELECT voted_at, vote FROM ask_turns WHERE vote IS NOT NULL"):
        b = w(_week(r["voted_at"]))
        b["up" if r["vote"] > 0 else "down"] += 1
    for r in conn.execute("SELECT at, value FROM events WHERE kind='form'"):
        b = w(_week(r["at"]))
        v = json.loads(r["value"] or "{}")
        b["fields_checked"] += int(v.get("checked", 0))
        b["fields_fixed"] += int(v.get("corrected", 0))
    rows = []
    for key in sorted(out)[-weeks:]:
        b = out[key]
        s, y = b.pop("_s"), b.pop("_y")
        if sum(y) >= 2 and len(y) - sum(y) >= 2:
            b["auc"] = round(learn.auc(y, s), 3)
        rows.append(b)
    return rows


def label_counts(conn) -> dict:
    _, y, _ = learn.labels_from_board(conn)
    return {"good": sum(y), "bad": len(y) - sum(y), "total": len(y)}


def progress(conn, cfg: dict) -> dict:
    st = _settings(cfg)
    labels = label_counts(conn)
    hist = history(cfg)
    cur = learn.current(cfg)
    _, _, ids = learn.labels_from_board(conn)
    seen = set(hist[-1].get("label_ids") or []) if hist else set()
    votes = conn.execute("SELECT SUM(vote = 1) AS up, SUM(vote = -1) AS down, "
                         "SUM(vote = -1 AND correction IS NOT NULL) AS corrected FROM ask_turns").fetchone()
    return {
        "labels": labels, "needed": {"total": learn.MIN_LABELS, "each": learn.MIN_EACH},
        "new_since_check": len(set(ids) - seen),
        "learning_auto": st["auto"], "min_new_labels": st["min_new_labels"], "learned_on": bool((cfg.get("scoring") or {}).get("learned")),
        "scorer": ({"version": cur.get("version"), "trained_at": cur.get("trained_at"),
                    "auc_learned": (cur.get("check") or cur.get("eval") or {}).get("auc_learned"),
                    "auc_formula": (cur.get("check") or cur.get("eval") or {}).get("auc_formula")} if cur else None),
        "last_check": {k: hist[-1].get(k) for k in ("version", "at", "verdict", "auc_learned", "auc_formula",
                                                    "auc_current", "why")} if hist else None,
        "ask": {"up": votes["up"] or 0, "down": votes["down"] or 0, "corrected": votes["corrected"] or 0},
        "weeks": weekly(conn),
        "last_eval": last_metric(conn, "golden"),
        "last_mine": last_metric(conn, "mine"),
        "approvals": _approval_bands(conn),
    }


def _approval_bands(conn) -> list[dict]:
    try:
        from . import approvals
        return approvals.rate_by_band(conn)
    except Exception:   # an older database without the approvals table
        return []


def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f}%" if b else "-"


def progress_text(p: dict) -> str:
    lab, need = p["labels"], p["needed"]
    lines = ["How Scout is learning", ""]
    lines.append(f"Jobs you marked: {lab['good']} kept (saved or applied), {lab['bad']} hidden.")
    if lab["total"] < need["total"] or lab["good"] < need["each"] or lab["bad"] < need["each"]:
        lines.append(f"  The learned score needs {need['total']} with at least {need['each']} of each.")
    if p["scorer"]:
        s = p["scorer"]
        lines.append(f"Learned score: version {s['version']} (trained {s['trained_at']}), AUC {s['auc_learned']} "
                     f"vs {s['auc_formula']} for the fixed formula on jobs it never saw. "
                     + ("In use." if p["learned_on"] else "Not in use (scoring.learned is off)."))
    else:
        lines.append("Learned score: none yet, the board uses the fixed formula.")
    lines.append("Retraining after each run: " + ("on" if p["learning_auto"] else "off (learning.auto)")
                 + f"; {p['new_since_check']} newly marked jobs since the last check.")
    if p["last_check"]:
        c = p["last_check"]
        lines.append(f"Last check ({(c['at'] or '')[:16]}): {c['verdict']}. {c.get('why') or ''}".rstrip())
    if p.get("approvals"):
        lines.append("Apply requests you said yes to: " + ", ".join(
            f"{b['applied']} of {b['answered']} scored {b['band']}" for b in p["approvals"]) + ".")
    a = p["ask"]
    lines.append(f"Ask Scout ratings: {a['up']} good, {a['down']} wrong ({a['corrected']} with your correction).")
    if p["weeks"]:
        lines += ["", "Week      kept  top-10 kept  score AUC  answers good  form fields fixed"]
        for w in p["weeks"]:
            lines.append(f"{w['week']}  {_pct(w['kept'], w['judged']):>4}  {_pct(w['top10_kept'], w['top10']):>11}  "
                         f"{w['auc'] if w['auc'] is not None else '-':>9}  {_pct(w['up'], w['up'] + w['down']):>12}  "
                         f"{_pct(w['fields_fixed'], w['fields_checked']):>17}")
        lines.append("(kept = share of jobs you judged that you saved or applied to; score AUC = chance a job "
                     "you kept scored above one you hid)")
    for name, key in (("Test set", "last_eval"), ("Your own questions", "last_mine")):
        m = p.get(key)
        if m:
            shown = {k: v for k, v in m.items() if k in WORSE or k in ("latency_p95_s", "cases")}
            lines.append(f"{name} ({m['at'][:10]}, {m.get('note') or 'no model'}): "
                         + ", ".join(f"{k} {v}" for k, v in shown.items()))
    return "\n".join(lines)


# ---------- 2. retraining with a guard ----------

def history_dir(cfg: dict) -> Path:
    return learn.model_path(cfg).parent / HISTORY_DIR


def history(cfg: dict) -> list[dict]:
    """Every candidate scorer checked so far, oldest first (model weights left out)."""
    d = history_dir(cfg)
    out = []
    for p in sorted(d.glob("v*.json")) if d.exists() else []:
        try:
            m = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        out.append({k: v for k, v in m.items() if k not in ("weights", "mean", "std", "bias", "train_ids")}
                   | {"file": p.name})
    return sorted(out, key=lambda h: h.get("version", 0))


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)  # all or nothing: a crash never leaves half a model


def _prune(cfg: dict) -> None:
    d = history_dir(cfg)
    rejected = [h for h in history(cfg) if h.get("verdict") != "promoted"]
    for h in rejected[:-KEEP_CANDIDATES]:
        (d / h["file"]).unlink(missing_ok=True)


def retrain(conn, cfg: dict, X=None, y=None, ids=None, force: bool = False, source: str = "board") -> dict:
    """Train a candidate, check it on held-out jobs, promote it only if it wins.

    Returns {"action": wait | kept | promoted | retired, "message": plain words, ...}.
    """
    st = _settings(cfg)
    if X is None:
        X, y, ids = learn.labels_from_board(conn)
        short = learn.enough(y)
        if short:
            return {"action": "wait", "message": short}
    hist = history(cfg)
    seen = set(hist[-1].get("label_ids") or []) if hist else set()
    new = len(set(ids) - seen)
    if not force and hist and new < st["min_new_labels"]:
        return {"action": "wait", "message": f"{new} newly marked jobs since the last check; "
                                              f"Scout checks again at {st['min_new_labels']}."}
    test = [learn.held_out(i) for i in ids]
    Xtr = [x for x, t in zip(X, test) if not t]
    ytr = [v for v, t in zip(y, test) if not t]
    Xte = [x for x, t in zip(X, test) if t]
    yte = [v for v, t in zip(y, test) if t]
    if sum(yte) < MIN_TEST_EACH or len(yte) - sum(yte) < MIN_TEST_EACH or len(set(ytr)) < 2:
        return {"action": "wait", "message": f"Not enough held-out jobs to check a new score fairly yet: it needs "
                                              f"{MIN_TEST_EACH} kept and {MIN_TEST_EACH} hidden among them "
                                              f"(has {sum(yte)} and {len(yte) - sum(yte)}). Keep marking jobs."}
    model = learn.train(Xtr, ytr)
    fi = learn.FEATURES.index("formula")
    auc_new = round(learn.auc(yte, [learn.predict(model, x) for x in Xte]), 3)
    auc_formula = round(learn.auc(yte, [x[fi] for x in Xte]), 3)
    top_new = learn._top_precision(yte, [learn.predict(model, x) for x in Xte])
    top_formula = learn._top_precision(yte, [x[fi] for x in Xte])
    cur = learn.current(cfg)
    auc_cur = None
    if cur is not None and cur.get("holdout") == "by-id":   # trained without the held-out jobs: a fair rival
        auc_cur = round(learn.auc(yte, [learn.predict(cur, x) for x in Xte]), 3)
    beats_formula = auc_new >= auc_formula + st["margin"]
    not_worse = auc_cur is None or auc_new >= auc_cur - TOLERANCE
    if beats_formula and not_worse:
        verdict = "promoted"
        why = (f"The new score ranks held-out jobs better (AUC {auc_new} vs {auc_formula} for the fixed formula"
               + (f", {auc_cur} for the one it replaces" if auc_cur is not None else "") + ").")
    elif cur is not None and auc_cur is not None and auc_cur < auc_formula - st["margin"]:
        verdict = "retired"
        why = (f"The learned score in use now ranks worse than the fixed formula (AUC {auc_cur} vs {auc_formula}), "
               "so Scout went back to the formula.")
    else:
        verdict = "kept"
        why = (f"The new score didn't win (AUC {auc_new}; fixed formula {auc_formula}"
               + (f"; score in use {auc_cur}" if auc_cur is not None else "") + "), so nothing changed.")
    version = max([h.get("version", 0) for h in hist] or [0]) + 1
    check = {"auc_learned": auc_new, "auc_formula": auc_formula, "auc_current": auc_cur,
             "top10_learned": round(top_new, 2), "top10_formula": round(top_formula, 2),
             "n_train": len(Xtr), "n_test": len(Xte)}
    cand = {**model, "version": version, "at": _now(), "trained_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "verdict": verdict, "why": why, "source": source, "holdout": "by-id", "n": len(X), "check": check,
            **check, "label_ids": list(ids),
            "replaces": cur.get("version") if (cur and verdict == "promoted") else None}
    _write(history_dir(cfg) / f"v{version:04d}.json", cand)
    if verdict == "promoted":
        _write(learn.model_path(cfg), {k: v for k, v in cand.items() if k != "label_ids"})
    elif verdict == "retired":
        learn.model_path(cfg).unlink(missing_ok=True)
    _prune(cfg)
    if conn is not None:
        record_metric(conn, "scorer", {"version": version, "verdict": verdict, **check}, note=verdict)
    return {"action": verdict, "message": why, "version": version, **check}


def rollback(conn, cfg: dict) -> dict:
    """Go back one step: the promoted score before the one in use, or the fixed formula."""
    cur = learn.current(cfg)
    if cur is None:
        return {"action": "none", "message": "Already on the fixed formula; nothing to roll back."}
    v = cur.get("version") or 0
    earlier = [h for h in history(cfg) if h.get("verdict") == "promoted" and (h.get("version") or 0) < v]
    path = learn.model_path(cfg)
    if earlier:
        prev = json.loads((history_dir(cfg) / earlier[-1]["file"]).read_text())
        _write(path, {k: val for k, val in prev.items() if k != "label_ids"})
        msg = f"Rolled back from version {v} to version {prev['version']}."
        to = prev["version"]
    else:
        path.unlink(missing_ok=True)
        msg = f"Rolled back from version {v} to the fixed formula."
        to = 0
    if conn is not None:
        record_metric(conn, "scorer", {"version": to, "verdict": "rolled back", "from": v}, note="rolled back")
    return {"action": "rolled back", "message": msg, "version": to}


# ---------- 3. your own test set ----------

_STOP = {"the", "and", "for", "with", "that", "this", "from", "are", "was", "its", "it's", "not", "but",
         "you", "your", "they", "their", "job", "jobs", "answer", "right", "should", "says", "say", "is"}


def key_terms(correction: str) -> tuple[set[str], list[str]]:
    """Numbers (all must show up) and a few words (one must) from your correction."""
    from .assistant import _numbers
    nums = _numbers(correction)
    words = [w for w in re.findall(r"[a-z][a-z0-9+#.-]{2,}", (correction or "").lower()) if w not in _STOP]
    return nums, list(dict.fromkeys(words))[:6]


def _has(text: str, nums: set[str], words: list[str]) -> bool:
    from .assistant import _numbers
    low = (text or "").lower()
    return (not nums or nums <= _numbers(text)) and (not words or any(w in low for w in words)) and bool(nums or words)


def cases(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM ask_turns WHERE vote IS NOT NULL ORDER BY id").fetchall()
    return [dict(r) | {"sent": json.loads(r["sent"] or "[]"), "cited": json.loads(r["cited"] or "[]")} for r in rows]


def replay(conn, cfg: dict, resume_text: str, ollama=None, model: str | None = None, embedder=None) -> dict:
    """Check today's Scout against the answers you rated.

    Rated good: the passage the answer cited must still be found (and, with a model, the
    answer must still be given with the same numbers). Rated wrong with a correction: the
    passages should hold your correction, and with a model the new answer should contain it.
    """
    from . import assistant, rag

    index = rag.build(conn, resume_text, assistant.APP_FACTS, embedder)
    job_ids = {r[0] for r in conn.execute("SELECT id FROM jobs")}
    # passages built per question (the board summary, the job on screen) count as still there
    exists = {c.id for c in index.chunks} | {"board"} | {f"jobinfo:{j}" for j in job_ids}
    rows, up, down = [], [], []
    for c in cases(conn):
        if c["job_id"] and c["job_id"] not in job_ids:
            rows.append({"id": c["id"], "vote": c["vote"], "status": "stale", "why": "the job is gone"})
            continue
        srcs = assistant.gather(conn, cfg, resume_text, c["question"], None, c["job_id"], embedder)
        got = {s.id for s in srcs}
        r = {"id": c["id"], "vote": c["vote"], "question": c["question"][:120]}
        if c["vote"] > 0:
            want = [i for i in c["cited"] if i in exists]
            if c["cited"] and not want:
                rows.append(r | {"status": "stale", "why": "the passages it cited changed"})
                continue
            r["kept_sources"] = (not want) or any(i in got for i in want)
            if model:
                out = assistant.ask(ollama, model, conn, cfg, resume_text, c["question"], None, c["job_id"], record=False)
                old = assistant._numbers(c["reply"] or "")
                r["still_good"] = bool(out.get("answered")) and old <= assistant._numbers(out.get("reply") or "")
                r["reply"] = (out.get("reply") or "")[:300]
            r["status"] = "ok" if r["kept_sources"] and r.get("still_good", True) else "regressed"
            up.append(r)
        else:
            nums, words = key_terms(c["correction"] or "")
            if not (nums or words):
                rows.append(r | {"status": "open", "why": "rated wrong with no correction"})
                continue
            r["reachable"] = any(_has(s.text, nums, words) for s in srcs) or \
                (bool(nums) and nums <= set().union(*(assistant._numbers(s.text) for s in srcs)))
            if model:
                out = assistant.ask(ollama, model, conn, cfg, resume_text, c["question"], None, c["job_id"], record=False)
                r["fixed"] = bool(out.get("answered")) and _has(out.get("reply") or "", nums, words)
                r["reply"] = (out.get("reply") or "")[:300]
            r["status"] = "fixed" if r.get("fixed") else ("reachable" if r["reachable"] else "missing")
            down.append(r)
        rows.append(r)

    def share(xs, k):
        xs = [x[k] for x in xs if k in x]
        return round(sum(xs) / len(xs), 3) if xs else None
    summary = {"cases": len(up) + len(down), "rated_good": len(up), "rated_wrong": len(down),
               "kept_sources": share(up, "kept_sources"), "still_good": share(up, "still_good"),
               "reachable": share(down, "reachable"), "fixed": share(down, "fixed"),
               "stale": sum(r["status"] == "stale" for r in rows)}
    return {"summary": summary, "rows": rows}


def replay_text(rep: dict, model: str | None) -> str:
    s = rep["summary"]
    if not s["cases"]:
        return ("No rated answers yet. In Ask Scout, press Good answer or Wrong under an answer; "
                "those become your own test questions.")
    lines = [f"Your own questions ({s['cases']} rated, {s['stale']} out of date), model: {model or 'none'}"]
    if s["rated_good"]:
        lines.append(f"  Rated good: still finds the passage it cited {_pct(round((s['kept_sources'] or 0) * s['rated_good']), s['rated_good'])}"
                     + (f", same answer {_pct(round((s['still_good'] or 0) * s['rated_good']), s['rated_good'])}"
                        if s["still_good"] is not None else ""))
    if s["rated_wrong"]:
        lines.append(f"  Rated wrong: your correction is in the passages {_pct(round((s['reachable'] or 0) * s['rated_wrong']), s['rated_wrong'])}"
                     + (f", answered right now {_pct(round((s['fixed'] or 0) * s['rated_wrong']), s['rated_wrong'])}"
                        if s["fixed"] is not None else ""))
    bad = [r for r in rep["rows"] if r["status"] in ("regressed", "missing")]
    for r in bad[:10]:
        lines.append(f"  - #{r['id']} {r['status']}: {r.get('question', '')}")
    return "\n".join(lines)
