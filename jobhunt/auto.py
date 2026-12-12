"""Step 6: applying for you, the review queue and the daily summary.

"Apply for me" has three settings (auto.mode), and it's off unless you turn it on:

  off   Scout finds and scores jobs. You apply yourself from the dashboard.
  ask   Ask me first. For each new match at or above your score, Scout tailors
        the resume, writes a cover letter and fills the form in a hidden
        browser. Then it asks you (Telegram if you linked it, and the To do
        page) and submits only after you tap Apply. See approvals.py.
  auto  Auto-apply. Scout sends an application by itself only when ALL of
        these are true, and tells you afterwards:
          - the score is at or above your threshold (deep score if there is one)
          - the form is on Greenhouse, Lever or Ashby (not a scraped job site)
          - you haven't applied to it before
          - Scout is sure of every field
          - there are no salary, visa/sponsorship, demographic or legal questions
          - there's no CAPTCHA
          - today's cap isn't used up
        If only the "sure of every field" or sensitive-question rules fail,
        it asks you first instead, like ask mode.

Either way, logins, CAPTCHAs, a form that didn't open, a box asking you to
certify or agree to something, and required fields Scout couldn't fill go
to the To do page with the reason. Scout never tries to get around a CAPTCHA
or a bot check. A summary of what was sent and what's waiting is on the
dashboard each morning (and `jobhunt summary`, and /summary on Telegram).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import approvals, db, pipeline

log = logging.getLogger(__name__)

AUTO_SOURCES = {"greenhouse", "lever", "ashby"}


@dataclass
class AutoReport:
    sent: list[str] = field(default_factory=list)
    asked: list[int] = field(default_factory=list)                # approval ids waiting for your yes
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


def _queue(conn, out: AutoReport, jid: str, reason: str) -> None:
    db.set_application_state(conn, jid, "queued", f"needs you: {reason}")
    out.queued.append((jid, reason))


def run(conn, cfg: dict, ollama=None, headless: bool = True, start=None, notify=None) -> AutoReport:
    """One pass after a search. start: opens a filled form (tests pass a fake).
    notify(conn, cfg, approval_id=None, text=None): tells your phone (telegram.ask / telegram.say)."""
    acfg = cfg.get("auto") or {}
    out = AutoReport()
    approvals.expire(conn)
    m = approvals.mode(cfg)
    if m == "off":
        out.skipped_reason = "auto mode is off"
        return out
    cap = int(acfg.get("daily_cap", 10))
    used = sent_today(conn) if m == "auto" else approvals.asked_today(conn)
    left = cap - used
    if left <= 0:
        out.skipped_reason = f"today's cap of {cap} is used up"
        return out
    start = start or pipeline.start_apply
    if notify is None:
        from . import telegram

        def notify(conn, cfg, approval_id=None, text=None):
            return telegram.ask(conn, cfg, approval_id) if approval_id else telegram.say(cfg, text)

    for row in candidates(conn, float(acfg.get("min_score", 85)), limit=left * 3):
        if len(out.sent) + len(out.asked) >= left:
            break
        jid = row["id"]
        s = None
        try:
            app = db.application(conn, jid)
            if not app or not app["folder"]:
                pipeline.tailor_job(conn, cfg, jid, ollama=ollama)
            s = start(conn, cfg, jid, ollama=ollama, headless=headless)
            s.ready.wait(120)
            stop = approvals.hard_stop(s.report)
            if stop:
                s.finish(submit=False)
                _queue(conn, out, jid, stop)
                continue
            if m == "auto" and why_not(s.report) is None:
                s.finish(submit=True)
                if s.submit_clicked:
                    db.set_status(conn, jid, "applied", by="auto")
                    db.set_application_state(conn, jid, "submitted", "auto: sent by auto mode", how="auto",
                                             confirmation=s.confirmation)
                    out.sent.append(jid)
                    notify(conn, cfg, text=f"Auto-apply sent: {row['title']} at {row['company']}.")
                else:
                    _queue(conn, out, jid, "couldn't confirm it was submitted")
                continue
            # ask mode, or auto mode with a field to check: ask you first
            aid = approvals.create(conn, cfg, jid, s)
            s.finish(submit=False)
            out.asked.append(aid)
            notify(conn, cfg, approval_id=aid)
        except Exception as e:
            log.warning("apply for me: %s failed: %s", jid, e)
            if s is not None:
                try:
                    s.finish(submit=False, timeout=10)
                except Exception:
                    pass
            _queue(conn, out, jid, str(e)[:150])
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
        """SELECT j.*, a.applied_at, a.note AS app_note, a.folder AS tailored_folder, a.how, a.confirmation,
                  a.screenshot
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
    asking = approvals.pending(conn)
    return {
        "asking": len(asking),
        "asking_top": [{"id": r["job_id"], "title": r["title"], "company": r["company"]} for r in asking[:5]],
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
    if s.get("asking"):
        lines.append(f"Waiting for your Apply or Skip: {s['asking']}.")
        lines += [f"  - {r['title']} at {r['company']}" for r in s["asking_top"]]
    lines.append(f"Waiting on you: {s['waiting']}.")
    lines += [f"  - {r['title']} at {r['company']}" + (f" ({r['note']})" if r["note"] else "") for r in s["waiting_top"]]
    return "\n".join(lines)
