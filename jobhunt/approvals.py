"""Ask me first: Scout fills the form, then waits for your Apply or Skip.

For each job at or above your score (auto.min_score), Scout tailors the
resume, writes the cover letter, fills the form in a hidden browser and saves
an approval packet: every field with its value and where it came from. Then it
closes the browser and asks you, on Telegram if you linked it (telegram.py)
and always on the To do page.

When you say Apply, Scout opens the form again, fills it from the same
answers, and checks the form and answers are exactly what you approved (the
fingerprint). If anything changed it doesn't submit and tells you why.
Otherwise it submits, keeps the site's confirmation and a screenshot, and logs
how it was sent. Skip hides the job. No answer within auto.ask_hours (48 by
default) moves it to To do.

Some things your tap can't cover from a phone, so they always go to To do
(hard_stop): logins, CAPTCHAs, a form that didn't open, a box asking you to
certify or agree to something, and required fields Scout couldn't fill.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db

log = logging.getLogger(__name__)

MODES = ("off", "ask", "auto")
OPEN = ("pending", "applying")
BANDS = ((90, 101), (80, 90), (70, 80), (0, 70))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def mode(cfg: dict) -> str:
    """off | ask (ask me first) | auto (send by itself when every rule passes).
    Older config files only have auto.enabled: true means auto."""
    a = cfg.get("auto") or {}
    m = str(a.get("mode") or "").lower()
    if m in MODES:
        return m
    return "auto" if a.get("enabled") else "off"


# ---------- what a phone tap can't cover ----------

def missing_required(answers) -> list[str]:
    return [a.field.label or a.field.name for a in answers or []
            if a.field.required and not getattr(a, "_filled", a.value not in (None, "", []))]


def hard_stop(rep) -> str | None:
    """Why this form has to be finished on the computer, or None if you can OK it from your phone."""
    if rep is None:
        return "the form didn't open"
    if rep.error:
        return f"the form didn't open: {rep.error[:120]}"
    if rep.captcha:
        return "it has a CAPTCHA"
    if "legal" in (rep.sensitive or []):
        return "it asks you to certify or agree to something"
    if rep.filled == 0:
        return "no fields were found (it may need a login)"
    missing = missing_required(rep.answers)
    if missing:
        n = len(missing)
        return f"{n} required field{'s' if n != 1 else ''} need{'s' if n == 1 else ''} your answer ({missing[0][:60]})"
    return None


# ---------- the packet you approve ----------

def _show(v) -> str | list | None:
    if isinstance(v, (str, list)) or v is None:
        return v
    return str(v)


def field_rows(answers) -> list[dict]:
    rows = []
    for a in answers or []:
        v = a.value
        if a.field.type == "file" and v:
            v = Path(str(v)).name
        rows.append({"label": a.field.label or a.field.name, "type": a.field.type, "value": _show(v),
                     "raw": _show(a.value),          # what goes in the form (stays on this computer)
                     "source": a.source, "sure": a.sure, "sensitive": a.sensitive,
                     "required": bool(a.field.required),
                     "filled": bool(getattr(a, "_filled", v not in (None, "", [])))})
    return rows


def fingerprint(answers) -> str:
    """The form's questions: label, kind, required, options. Changes if the site adds,
    removes or changes a question after you approved. (Your approved answers are put
    back as they were, so a model that words a draft differently doesn't matter.)"""
    from .apply.answers import norm
    parts = [[norm(a.field.label or a.field.name), a.field.type, bool(a.field.required),
              list(a.field.options or [])] for a in answers or []]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def restore_answers(session, packet: dict) -> int:
    """Put back the exact answers you approved (not files: those are re-attached from the
    job folder). Returns how many fields were refilled."""
    fields = packet.get("fields") or []
    redo = {}
    for i, (a, f) in enumerate(zip(session.answers, fields)):
        if a.field.type == "file" or f.get("raw") in (None, "", []):
            continue
        if a.value != f["raw"]:
            redo[i] = f["raw"]
    if redo:
        session.set_answers(redo, remember=False)
    return len(redo)


def create(conn, cfg: dict, job_id: str, session) -> int:
    """Save the filled form as an approval waiting for your answer."""
    hours = float((cfg.get("auto") or {}).get("ask_hours", 48))
    rep = session.report
    packet = {"fields": field_rows(session.answers), "url": rep.url if rep else None,
              "notes": [x["label"] for x in (rep.ask if rep else [])]}
    now = _now()
    cur = conn.execute(
        """INSERT INTO approvals (job_id, nonce, created_at, expires_at, state, packet, fingerprint)
           VALUES (?, ?, ?, ?, 'pending', ?, ?)""",
        (job_id, secrets.token_urlsafe(6), _iso(now), _iso(now + timedelta(hours=hours)),
         json.dumps(packet), fingerprint(session.answers)))
    conn.commit()
    db.set_application_state(conn, job_id, "asked", "waiting for your yes")
    return cur.lastrowid


def get(conn, approval_id: int):
    return conn.execute("SELECT * FROM approvals WHERE id=?", (int(approval_id),)).fetchone()


def pending(conn) -> list:
    return conn.execute(
        """SELECT a.*, j.title, j.company, j.location, j.url, COALESCE(j.deep_score, j.score) AS shown_score
           FROM approvals a JOIN jobs j ON j.id = a.job_id
           WHERE a.state IN ('pending', 'applying') ORDER BY a.created_at DESC""").fetchall()


def asked_today(conn) -> int:
    start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return conn.execute("SELECT COUNT(*) FROM approvals WHERE created_at >= ?",
                        (_iso(start.astimezone(timezone.utc)),)).fetchone()[0]


def _finish(conn, approval_id: int, state: str, note: str | None = None, *, reply: str | None = None,
            via: str | None = None) -> None:
    conn.execute(
        """UPDATE approvals SET state=?, note=COALESCE(?, note), reply=COALESCE(?, reply),
               replied_at=CASE WHEN ? IS NOT NULL THEN ? ELSE replied_at END,
               via=COALESCE(?, via), done_at=? WHERE id=?""",
        (state, note, reply, reply, _iso(_now()), via, _iso(_now()), int(approval_id)))
    conn.commit()


def set_message(conn, approval_id: int, message_id) -> None:
    conn.execute("UPDATE approvals SET message_id=? WHERE id=?", (str(message_id), int(approval_id)))
    conn.commit()


def expire(conn) -> list[int]:
    """Approvals nobody answered in time go to To do."""
    rows = conn.execute("SELECT id, job_id FROM approvals WHERE state='pending' AND expires_at < ?",
                        (_iso(_now()),)).fetchall()
    for r in rows:
        _finish(conn, r["id"], "expired", "no answer in time")
        db.set_application_state(conn, r["job_id"], "queued", "needs you: no answer to the Apply request in time")
    return [r["id"] for r in rows]


# ---------- your answer ----------

class Outcome(dict):
    """{"state": ..., "message": ...} plus the job's title and company."""


def _check(row, nonce: str | None) -> str | None:
    if row is None:
        return "That request doesn't exist."
    if nonce is not None and not secrets.compare_digest(str(nonce), row["nonce"]):
        return "That button is out of date."
    if row["state"] == "applying":
        return "Already sending this one."
    if row["state"] != "pending":
        return f"Already handled ({row['state']})."
    if row["expires_at"] < _iso(_now()):
        return "This request expired; it's on the To do page."
    return None


def skip(conn, approval_id: int, nonce: str | None = None, via: str = "dashboard") -> Outcome:
    row = get(conn, approval_id)
    why = _check(row, nonce)
    if why:
        return Outcome(state="refused", message=why)
    _finish(conn, row["id"], "skipped", reply="skip", via=via)
    db.set_status(conn, row["job_id"], "hidden", by="you")   # your choice: teaches the score
    db.set_application_state(conn, row["job_id"], "skipped", "you skipped it")
    return Outcome(state="skipped", message="Skipped. Scout won't ask about this job again.")


def apply(conn, cfg: dict, approval_id: int, nonce: str | None = None, *, via: str = "dashboard",
          by: str = "you", ollama=None, headless: bool = True, start=None, wait: float = 180) -> Outcome:
    """Your yes: fill the form again, check it matches what you approved, then submit."""
    from . import pipeline

    row = get(conn, approval_id)
    why = _check(row, nonce)
    if why:
        return Outcome(state="refused", message=why)
    # claim it, so a double tap doesn't submit twice
    cur = conn.execute("UPDATE approvals SET state='applying', reply='apply', replied_at=?, via=? "
                       "WHERE id=? AND state='pending'", (_iso(_now()), via, row["id"]))
    conn.commit()
    if cur.rowcount != 1:
        return Outcome(state="refused", message="Already handled.")
    jid = row["job_id"]
    job = db.get(conn, jid)
    if job is None or not job["active"]:
        _finish(conn, row["id"], "failed", "the job was closed")
        db.set_application_state(conn, jid, "failed", "the job was closed before it was sent")
        return Outcome(state="failed", message="The job was closed, so nothing was sent.")
    start = start or pipeline.start_apply
    try:
        s = start(conn, cfg, jid, ollama=ollama, headless=headless)
        s.ready.wait(wait)
        same = s.report is not None and not s.report.error and fingerprint(s.answers) == row["fingerprint"]
        if same:
            restore_answers(s, json.loads(row["packet"]))
        stop = hard_stop(s.report)
        if stop or not same:
            s.finish(submit=False)
            reason = stop or "the form or Scout's answers changed since you approved it"
            _finish(conn, row["id"], "changed", reason)
            db.set_application_state(conn, jid, "queued", f"needs you: {reason}")
            return Outcome(state="changed", message=f"Not sent: {reason}. It's on the To do page.")
        a = db.application(conn, jid)
        folder = Path(a["folder"]) if a and a["folder"] else Path(cfg["database"]).parent
        shot = folder / f"confirmation-{row['id']}.png"
        s.screenshot_path = shot
        s.finish(submit=True)
        if s.submit_clicked:
            how = "phone" if via == "telegram" else via
            db.set_status(conn, jid, "applied", by=by)
            db.set_application_state(conn, jid, "submitted", f"{how}: sent after your yes", how=how,
                                     confirmation=s.confirmation,
                                     screenshot=str(shot) if shot.exists() else None)
            _finish(conn, row["id"], "sent", s.confirmation)
            return Outcome(state="sent", message="Sent." + (f" The site said: {s.confirmation}" if s.confirmation else ""))
        _finish(conn, row["id"], "failed", "couldn't confirm it was submitted")
        db.set_application_state(conn, jid, "queued", "needs you: couldn't confirm it was submitted")
        return Outcome(state="failed", message="Scout pressed Submit but couldn't confirm it went through. "
                                               "It's on the To do page so you can check.")
    except Exception as e:
        log.warning("approval %s failed: %s", row["id"], e)
        _finish(conn, row["id"], "failed", str(e)[:200])
        db.set_application_state(conn, jid, "queued", f"needs you: {str(e)[:150]}")
        return Outcome(state="failed", message=f"Something went wrong: {str(e)[:150]}. It's on the To do page.")


# ---------- what you see ----------

PERSONAL = ("profile", "saved")


def summary_lines(conn, row) -> dict:
    """The request in plain lines, for the phone and the To do page. Values from your
    profile and sensitive answers aren't written out, only where they came from."""
    job = db.get(conn, row["job_id"])
    packet = json.loads(row["packet"])
    score = None
    if job is not None:
        score = job["deep_score"] if job["deep_score"] is not None else job["score"]
    filled, check, empty = [], [], []
    for f in packet["fields"]:
        label = (f["label"] or "").strip().rstrip("*").strip()[:70]
        if not f["filled"]:
            if not f["required"]:
                empty.append(label)     # required ones can't be empty: those go to To do
            continue
        if f["sensitive"] in ("salary", "sponsorship", "demographic"):
            kind = {"salary": "salary", "sponsorship": "work authorization",
                    "demographic": "demographic question"}[f["sensitive"]]
            check.append(f"{label}: answered from your settings ({kind})")
        elif f["type"] == "file":
            filled.append(f"{label}: {f['value']}")
        elif f["source"] == "cover":
            filled.append(f"{label}: your cover letter")
        elif f["source"] in PERSONAL:
            filled.append(f"{label}: from your {'profile' if f['source'] == 'profile' else 'saved answers'}")
        else:
            v = f["value"]
            v = "; ".join(v) if isinstance(v, list) else str(v)
            (check if not f["sure"] else filled).append(f"{label}: {v[:200]}")
    title = job["title"] if job is not None else row["job_id"]
    company = job["company"] if job is not None else ""
    return {"title": title, "company": company, "score": score, "filled": filled,
            "check": check, "empty_optional": empty, "url": job["url"] if job is not None else None}


def cover_text(conn, row) -> str | None:
    from . import cover
    a = db.application(conn, row["job_id"])
    return cover.text_for(a["folder"] if a else None)


# ---------- how often you say yes, by score ----------

def rate_by_band(conn) -> list[dict]:
    """Of the requests you answered, how many you said Apply to, by score range.
    Helps you see whether your threshold should move."""
    rows = conn.execute(
        """SELECT COALESCE(j.deep_score, j.score) AS s, a.reply FROM approvals a JOIN jobs j ON j.id = a.job_id
           WHERE a.reply IN ('apply', 'skip')""").fetchall()
    out = []
    for lo, hi in BANDS:
        mine = [r for r in rows if r["s"] is not None and lo <= r["s"] < hi]
        if mine:
            yes = sum(r["reply"] == "apply" for r in mine)
            out.append({"band": f"{lo}+" if hi > 100 else f"{lo}-{hi - 1}", "answered": len(mine), "applied": yes})
    return out
