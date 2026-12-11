"""Step 6: the review queue and auto mode.

Auto mode is off unless you turn it on. When it's on, after each search it
looks at your best new matches and sends an application by itself only when
ALL of these are true:

  - the score is at or above your threshold (deep score if there is one)
  - the form is on Greenhouse, Lever or Ashby (not a scraped job site)
  - you haven't applied to it before
  - jobhunt is sure of every field
  - there are no salary, visa/sponsorship, demographic or legal questions
  - there's no CAPTCHA
  - today's cap isn't used up

Everything else goes to the review queue with the reason, for you to finish
with one click. A summary of what was sent and what's waiting is shown each
morning on the dashboard (and by `jobhunt summary`).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import db, pipeline

log = logging.getLogger(__name__)

AUTO_SOURCES = {"greenhouse", "lever", "ashby"}


@dataclass
class AutoReport:
    sent: list[str] = field(default_factory=list)
    queued: list[tuple[str, str]] = field(default_factory=list)   # (job id, reason)
    skipped_reason: str | None = None


def _today_start() -> str:
    now = datetime.now().astimezone()
    return now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat(timespec="seconds")


def sent_today(conn) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM applications WHERE state='submitted' AND note LIKE 'auto%' AND applied_at >= ?",
        (_today_start(),),
    ).fetchone()[0]


def candidates(conn, min_score: float, limit: int = 20) -> list:
    """Best matches from company boards that you haven't applied to, hidden, or queued."""
    return conn.execute(
        f"""SELECT j.* FROM jobs j LEFT JOIN applications a ON a.job_id = j.id
            WHERE j.active=1 AND j.status NOT IN ('applied', 'hidden')
              AND j.source IN ({','.join('?' * len(AUTO_SOURCES))})
              AND COALESCE(j.deep_score, j.score) >= ?
              AND (a.state IS NULL OR a.state = 'tailored')
              AND COALESCE(json_extract(j.extra, '$.manual_apply'), 0) = 0
            ORDER BY COALESCE(j.deep_score, j.score) DESC LIMIT ?""",
        (*sorted(AUTO_SOURCES), min_score, limit),
    ).fetchall()


def why_not(rep) -> str | None:
    """The first rule a filled form breaks, or None if it may be sent."""
    if rep is None:
        return "the form didn't open"
    if rep.error:
        return f"the form didn't open: {rep.error[:120]}"
    if rep.captcha:
        return "it has a CAPTCHA"
    if rep.sensitive:
        return "it asks " + ", ".join({"salary": "about salary", "sponsorship": "about work authorization or visas",
                                        "demographic": "demographic questions", "legal": "you to certify something"}
                                       .get(k, k) for k in rep.sensitive)
    if rep.ask:
        return f"{len(rep.ask)} field{'s' if len(rep.ask) != 1 else ''} need you ({rep.ask[0]['label'][:60]})"
    if rep.filled == 0:
        return "no fields were found"
    return None


def run(conn, cfg: dict, ollama=None, headless: bool = True) -> AutoReport:
    acfg = cfg.get("auto") or {}
    out = AutoReport()
    if not acfg.get("enabled"):
        out.skipped_reason = "auto mode is off"
        return out
    cap = int(acfg.get("daily_cap", 10))
    left = cap - sent_today(conn)
    if left <= 0:
        out.skipped_reason = f"today's cap of {cap} is used up"
        return out
    for row in candidates(conn, float(acfg.get("min_score", 85)), limit=left * 3):
        if len(out.sent) >= left:
            break
        jid = row["id"]
        try:
            app = db.application(conn, jid)
            if not app or not app["folder"]:
                pipeline.tailor_job(conn, cfg, jid, ollama=ollama)
            s = pipeline.start_apply(conn, cfg, jid, ollama=ollama, headless=headless)
            s.ready.wait(120)
            reason = why_not(s.report)
            if reason:
                s.finish(submit=False)
                db.set_application_state(conn, jid, "queued", f"needs you: {reason}")
                out.queued.append((jid, reason))
                continue
            s.finish(submit=True)
            if s.submit_clicked:
                db.set_status(conn, jid, "applied", by="auto")
                db.set_application_state(conn, jid, "submitted", "auto: sent by auto mode")
                out.sent.append(jid)
            else:
                db.set_application_state(conn, jid, "queued", "needs you: couldn't confirm it was submitted")
                out.queued.append((jid, "couldn't confirm it was submitted"))
        except Exception as e:
            log.warning("auto mode: %s failed: %s", jid, e)
            db.set_application_state(conn, jid, "queued", f"needs you: {str(e)[:150]}")
            out.queued.append((jid, str(e)[:150]))
    return out


# ---------- queue and summary ----------

def queue(conn) -> list:
    """Jobs waiting on you: auto mode couldn't finish them, or you tailored and approved
    a resume but haven't applied yet."""
    return conn.execute(
        """SELECT j.*, a.state AS app_state, a.note AS app_note, a.approved, a.folder AS tailored_folder,
                  a.tailored_at
           FROM applications a JOIN jobs j ON j.id = a.job_id
           WHERE j.active=1 AND j.status != 'hidden' AND j.status != 'applied'
             AND (a.state IN ('queued', 'filled') OR (a.state = 'tailored' AND a.approved = 1))
           ORDER BY CASE a.state WHEN 'queued' THEN 0 WHEN 'filled' THEN 1 ELSE 2 END,
                    COALESCE(j.deep_score, j.score) DESC"""
    ).fetchall()


def log_rows(conn, limit: int = 200) -> list:
    """Applications you've sent, newest first."""
    return conn.execute(
        """SELECT j.*, a.applied_at, a.note AS app_note, a.folder AS tailored_folder
           FROM applications a JOIN jobs j ON j.id = a.job_id
           WHERE a.state = 'submitted' ORDER BY a.applied_at DESC LIMIT ?""",
        (limit,),
    ).fetchall()


def summary(conn, since_hours: int = 24) -> dict:
    since = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat(timespec="seconds")
    sent = conn.execute(
        """SELECT j.title, j.company, a.note, a.applied_at FROM applications a JOIN jobs j ON j.id = a.job_id
           WHERE a.state='submitted' AND a.applied_at >= ? ORDER BY a.applied_at DESC""", (since,)).fetchall()
    new = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE active=1 AND first_seen >= ? AND score IS NOT NULL", (since,)).fetchone()[0]
    strong = conn.execute(
        """SELECT COUNT(*) FROM jobs WHERE active=1 AND first_seen >= ? AND status='new'
           AND COALESCE(deep_score, score) >= 80""", (since,)).fetchone()[0]
    waiting = queue(conn)
    return {
        "sent": [dict(r) for r in sent],
        "sent_auto": sum(1 for r in sent if (r["note"] or "").startswith("auto")),
        "new_jobs": new,
        "strong_new": strong,
        "waiting": len(waiting),
        "waiting_top": [{"id": r["id"], "title": r["title"], "company": r["company"], "note": r["app_note"]}
                        for r in waiting[:5]],
    }


def summary_text(s: dict) -> str:
    lines = [f"Last 24 hours: {s['new_jobs']} new matches, {s['strong_new']} strong (80+)."]
    if s["sent"]:
        lines.append(f"Sent {len(s['sent'])} application(s)" + (f", {s['sent_auto']} by auto mode:" if s["sent_auto"] else ":"))
        lines += [f"  - {r['title']} at {r['company']}" for r in s["sent"]]
    lines.append(f"Waiting on you: {s['waiting']}.")
    lines += [f"  - {r['title']} at {r['company']}" + (f" ({r['note']})" if r["note"] else "") for r in s["waiting_top"]]
    return "\n".join(lines)
