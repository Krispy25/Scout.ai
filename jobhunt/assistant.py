"""Ask Scout: a chat assistant inside the dashboard, on the local Ollama model.

It answers questions about your jobs, your resume and the app, and can
suggest actions (show some jobs, save or hide one, tailor a resume, add a job
title, run a sweep). It never runs an action itself: each suggestion comes back
as a button, and anything that changes your data needs a click to confirm.
Every suggested action is checked here (real job ids, allowed values) before
it is shown, so the model can't make up jobs or reach other parts of the app.
"""

from __future__ import annotations

import json
import logging
from urllib.parse import urlencode

from . import db

log = logging.getLogger(__name__)

APP_FACTS = """About Scout (the app you are part of):
- Free, runs only on this computer. Pulls jobs every hour from company job boards
  (Greenhouse, Lever, Ashby) and optional job-search sites, keeps the ones whose
  title contains one of the user's job titles and whose location fits, and scores
  each 0-100 against the user's resume.
- Score = 50% meaning match between posting and resume + 35% skills (required
  skills count double) + 15% fit (seniority, years asked, location). The top jobs
  also get a "deep read" by the local model.
- "Strong leads" are jobs scoring 80 or more.
- The board has four columns: New, Saved, Tailored (a resume was made for that
  job), Applied.
- Tailoring reorders and rewords resume bullets for one job; it never adds skills,
  numbers or experience the resume doesn't have.
- "Fill application" opens the form in a browser and fills it; the user presses Submit.
- Auto mode (off by default) only sends forms when every answer is certain.
- Settings: job titles, places, level, companies to watch. Resume page: upload a
  new resume version with the + / Add resume button and pick which one is used."""

SYSTEM = """You are Ask Scout, the assistant inside Scout, a job-search app.
Answer the user's question in plain, friendly words, in 1 to 5 short sentences.
Use only the facts given below (the app, the user's profile, resume and jobs).
Never invent jobs, companies, numbers, skills or experience. If you don't know, say so.

You can also suggest actions. You never perform them: they appear as buttons the
user clicks. Suggest an action only when it clearly helps, at most 3.
Action types:
  {"type": "search", "q": "words", "remote": false, "min_score": 0}   show matching jobs on the board
  {"type": "open_job", "job_id": "..."}
  {"type": "save_job", "job_id": "..."}
  {"type": "hide_job", "job_id": "..."}
  {"type": "mark_applied", "job_id": "..."}
  {"type": "tailor", "job_id": "..."}          make a tailored resume for that job
  {"type": "add_title", "title": "..."}       start collecting jobs with this title
  {"type": "remove_title", "title": "..."}    stop collecting jobs with this title
  {"type": "sweep"}                            look for new jobs now
Only use job ids exactly as listed. Never say an action is done.

Reply with JSON only: {"reply": "...", "actions": [ ... ]}"""

CHANGES_DATA = {"save_job", "hide_job", "mark_applied", "tailor", "add_title", "remove_title", "sweep"}


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n] + " …"


def context(conn, cfg: dict, resume_text: str, job_id: str | None = None) -> str:
    prof = cfg.get("profile") or {}
    counts = db.counts(conn)
    strong = conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1 AND status != 'hidden' "
                          "AND COALESCE(deep_score, score) >= 80").fetchone()[0]
    parts = [APP_FACTS, "",
             "The user's settings:",
             f"- job titles: {', '.join(prof.get('target_titles') or []) or '(none: every title is kept)'}",
             f"- skip titles containing: {', '.join(prof.get('exclude_titles') or []) or '-'}",
             f"- places: {', '.join(prof.get('locations') or []) or 'anywhere'}; remote ok: {prof.get('remote_ok', True)}",
             f"- level: {prof.get('level', '-')}, years of experience: {prof.get('years_experience', '-')}",
             f"Board: {counts['scored']} jobs scored, {strong} strong (80+), {counts['saved']} saved, {counts['applied']} applied.",
             "", "The user's resume:", _clip(resume_text, 3500), "",
             "Jobs on the board (best first): id | title | company | place | score | status | skills they have | missing"]
    for r in db.search(conn, limit=30):
        d = json.loads(r["score_details"] or "{}")
        s = r["deep_score"] if r["deep_score"] is not None else r["score"]
        status = "tailored" if r["tailored_folder"] and r["status"] != "applied" else r["status"]
        parts.append(f"{r['id']} | {r['title']} | {r['company']} | {r['location'] or '-'}{' (remote)' if r['remote'] else ''} | "
                     f"{round(s or 0)} | {status} | {', '.join((d.get('matched_skills') or [])[:6])} | "
                     f"{', '.join((d.get('missing_required') or [])[:4])}")
    if job_id:
        row = db.get(conn, job_id)
        if row is not None:
            d = json.loads(row["score_details"] or "{}")
            deep = json.loads(row["deep_details"] or "{}") if row["deep_score"] is not None else {}
            parts += ["", f"The user is looking at this job right now: {row['id']}",
                      f"{row['title']} at {row['company']}, {row['location'] or 'location not listed'}",
                      f"Score {round(row['deep_score'] if row['deep_score'] is not None else row['score'] or 0)}; "
                      f"has: {', '.join(d.get('matched_skills') or []) or '-'}; "
                      f"missing (required): {', '.join(d.get('missing_required') or []) or '-'}; "
                      f"missing (nice to have): {', '.join(d.get('missing_other') or []) or '-'}",
                      f"Model's verdict: {deep.get('verdict', '-')}" if deep else "",
                      "Posting:", _clip(row["description"] or "", 3000)]
    return "\n".join(p for p in parts if p is not None)


def company_name(board: str) -> str:
    """Board slugs like 'acme-corp' read better as 'Acme Corp'."""
    s = str(board or "")
    return s if any(c.isupper() for c in s) or " " in s else s.replace("-", " ").replace("_", " ").title()


def _job_label(conn, job_id: str):
    row = db.get(conn, job_id)
    if row is None:
        return None, None
    return row, f"{row['title']} at {company_name(row['company'])}"


def check_action(a: dict, conn, cfg: dict) -> dict | None:
    """A suggested action -> a button the page can show, or None if it isn't valid."""
    if not isinstance(a, dict):
        return None
    t = str(a.get("type", ""))
    if t == "search":
        q = " ".join(str(a.get("q", "")).split())[:80]
        params = {k: v for k, v in {"q": q, "remote": "true" if a.get("remote") is True else "",
                                     "min_score": int(a.get("min_score") or 0) or ""}.items() if v}
        if not params:
            return None
        return {"type": t, "label": f"Show jobs: {q}" if q else "Show these jobs", "method": "get",
                "url": "/?" + urlencode(params), "fields": {}, "confirm": False}
    if t in ("open_job", "save_job", "hide_job", "mark_applied", "tailor"):
        row, name = _job_label(conn, str(a.get("job_id", "")))
        if row is None:
            return None
        jid = row["id"]
        if t == "open_job":
            return {"type": t, "label": f"Open {name}", "method": "get", "url": f"/job/{jid}", "fields": {}, "confirm": False}
        if t == "tailor":
            return {"type": t, "label": f"Tailor my resume for {name}", "method": "post", "url": f"/job/{jid}/tailor",
                    "fields": {}, "confirm": True}
        status = {"save_job": "saved", "hide_job": "hidden", "mark_applied": "applied"}[t]
        verb = {"save_job": "Save", "hide_job": "Hide", "mark_applied": "Mark as applied:"}[t]
        return {"type": t, "label": f"{verb} {name}", "method": "post", "url": f"/job/{jid}/status",
                "fields": {"status": status, "back": f"/job/{jid}"}, "confirm": True}
    if t in ("add_title", "remove_title"):
        title = " ".join(str(a.get("title", "")).split())[:60]
        titles = {x.lower() for x in (cfg.get("profile") or {}).get("target_titles") or []}
        if not title or (t == "add_title" and title.lower() in titles) or (t == "remove_title" and title.lower() not in titles):
            return None
        if t == "add_title":
            return {"type": t, "label": f"Also look for “{title}” jobs", "method": "post", "url": "/titles/add",
                    "fields": {"title": title}, "confirm": True}
        return {"type": t, "label": f"Stop looking for “{title}” jobs", "method": "post", "url": "/titles/remove",
                "fields": {"title": title}, "confirm": True}
    if t == "sweep":
        return {"type": t, "label": "Look for new jobs now", "method": "post", "url": "/run", "fields": {}, "confirm": True}
    return None


def readiness(ollama, model: str) -> dict:
    if not ollama.available():
        return {"ready": False, "why": "The local AI (Ollama) isn't running, so I can't answer yet. "
                "Stop Scout (Ctrl+C in its window) and run ./start.sh again, which starts Ollama. "
                "If Ollama isn't installed, run ./init.sh first."}
    if not ollama.has_model(model):
        return {"ready": False, "why": f"Ollama is running, but the model {model} isn't downloaded yet. "
                f"In a terminal, run: ollama pull {model}   (about 4.7 GB for the 7b model; qwen2.5:3b is 2 GB "
                "and works too if you set it in config.yaml)."}
    return {"ready": True, "why": ""}


def ask(ollama, model: str, conn, cfg: dict, resume_text: str, message: str,
        history: list[dict] | None = None, job_id: str | None = None) -> dict:
    """One chat turn. Returns {"reply": str, "actions": [button, ...], "offline": bool}."""
    message = (message or "").strip()[:2000]
    if not message:
        return {"reply": "Ask me anything about your jobs, your resume or Scout.", "actions": [], "offline": False}
    ready = readiness(ollama, model)
    if not ready["ready"]:
        q = " ".join(message.split())[:60]
        return {"reply": ready["why"] + " Meanwhile, I can search the board for you.",
                "actions": [check_action({"type": "search", "q": q}, conn, cfg)], "offline": True}
    msgs = [{"role": "system", "content": SYSTEM + "\n\n" + context(conn, cfg, resume_text, job_id)}]
    for h in (history or [])[-8:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        msgs.append({"role": role, "content": str(h.get("content", ""))[:2000]})
    msgs.append({"role": "user", "content": message})
    try:
        out = ollama.chat(model, msgs)
    except Exception as e:  # a bad or slow reply shouldn't break the page
        log.warning("assistant failed: %s", e)
        slow = "timed out" in str(e).lower() or type(e).__name__.endswith("Timeout")
        return {"reply": ("The local model took too long to answer. The first question after starting can be slow "
                          "while the model loads; try again in a moment." if slow else
                          "Sorry, the local model didn't give a usable answer. Try asking again, or more simply."),
                "actions": [], "offline": True}
    reply = str(out.get("reply") or "").strip() or "Sorry, I don't have an answer for that."
    actions, seen = [], set()
    for a in (out.get("actions") or [])[:8]:
        b = check_action(a, conn, cfg)
        if b and (b["url"], b["label"]) not in seen:
            seen.add((b["url"], b["label"]))
            actions.append(b)
    return {"reply": reply[:1500], "actions": actions[:3], "offline": False}
