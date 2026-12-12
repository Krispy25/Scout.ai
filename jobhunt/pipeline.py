"""The steps the CLI (and later the dashboard) run: fetch, score, deep-score."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import db, filters, freshness, learn, render, scoring, tailor
from . import resume_struct as rs
from .deep import deep_score
from .llm import Ollama
from .models import Job
from .sources import LISTING_SOURCES, SEARCHERS, dedupe, fetch_all

log = logging.getLogger(__name__)


@dataclass
class FetchReport:
    fetched: int
    kept: int
    new: int
    closed: int
    skipped_boards: list[str]


def fetch(conn, cfg: dict, client=None) -> FetchReport:
    data_dir = Path(cfg["database"]).parent if cfg.get("database") else None
    checked: set[tuple[str, str]] = set()
    jobs, skipped = fetch_all(cfg["sources"], client=client, profile=cfg.get("profile"),
                              data_dir=data_dir, checked=checked)
    jobs += _directory_jobs(conn, cfg, client, data_dir)
    profile = cfg["profile"]
    tracked = db.tracked_ids(conn)   # saved, applied or tailored: kept up to date whatever their age
    kept: list[Job] = []
    listed: set[str] = set()         # still on a board and still wanted, even if too old to keep
    seen: set[str] = set()
    for j in jobs:
        if j.id in seen:
            continue
        seen.add(j.id)
        if filters.wanted(j, profile):
            listed.add(j.id)
            if filters.fresh(j, profile) or j.id in tracked:
                kept.append(j)
    kept = dedupe(kept)
    new = db.upsert_jobs(conn, kept)
    # a company board lists every open job, so a job missing from it has closed
    # (that includes a listed board that now has no jobs at all)
    boards = {(j.source, j.company) for j in jobs if j.source in LISTING_SOURCES} | checked
    closed = db.mark_closed(conn, listed, boards)
    closed += db.expire_unseen(conn, set(SEARCHERS))
    db.retire_old(conn, freshness.max_days(profile))
    return FetchReport(len(jobs), len(kept), new, closed, skipped)


DIRECTORY_ON_BY_DEFAULT = True   # tests turn this off so they only hit what they list


def _directory_jobs(conn, cfg: dict, client, data_dir) -> list[Job]:
    """Boards from the built-in company directory that are due a check (see directory.py)."""
    opts = (cfg.get("sources") or {}).get("directory")
    opts = opts if isinstance(opts, dict) else {}
    if not opts.get("enabled", DIRECTORY_ON_BY_DEFAULT) or data_dir is None:
        return []
    from . import directory
    from .sources import USER_AGENT

    own = client is None
    client = client or httpx.Client(timeout=20, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
    try:
        entries = directory.load(client, data_dir, opts.get("url"))
        listed = {(s, str(b).lower()) for s in ("greenhouse", "lever", "ashby")
                  for b in ((cfg.get("sources") or {}).get(s) or [])}
        jobs, n = directory.sweep(conn, client, entries, cfg.get("profile") or {},
                                  per_run=int(opts.get("per_run", 600)), workers=int(opts.get("workers", 8)),
                                  skip=listed)
        log.info("company directory: checked %d boards, %d jobs", n, len(jobs))
        return jobs
    finally:
        if own:
            client.close()


def _as_dict(row) -> dict:
    return {
        "title": row["title"],
        "company": row["company"],
        "description": row["description"] or "",
        "location": row["location"] or "",
        "remote": bool(row["remote"]),
    }


def score(conn, cfg: dict, resume: str, rescore_all: bool = False, ollama: Ollama | None = None) -> tuple[int, str]:
    """Score unscored jobs (or all active jobs). Returns (count, backend used).

    TF-IDF needs the whole set of jobs to weigh rare words, so it always sees
    every active job, even when only new ones get saved.
    """
    rows = db.active(conn) if rescore_all else db.unscored(conn)
    if not rows:
        return 0, "-"
    corpus = [f"{r['title']}\n{r['description']}" for r in db.active(conn)]
    matcher = scoring.pick_matcher(cfg, corpus, ollama)
    sc = cfg.get("scoring") or {}
    results = scoring.score_jobs(
        resume,
        [_as_dict(r) for r in rows],
        cfg["profile"],
        weights=sc.get("weights"),
        matcher=matcher,
        extra_skills=sc.get("extra_skills") or None,
    )
    model = learn.load(cfg)   # scoring.learned: true and a trained model on disk
    for row, res in zip(rows, results):
        s = res.score
        if model is not None:
            res.details["formula_score"] = s
            s = learn.learned_score(model, res.details, s)
        db.save_score(conn, row["id"], s, res.details)
    conn.commit()
    return len(rows), matcher.name + ("+learned" if model is not None else "")


def learn_step(conn, cfg: dict, resume: str, ollama: Ollama | None = None) -> str | None:
    """After a run: retrain the learned score if learning.auto is on and enough new jobs are
    marked. A new winner (or going back to the formula) re-scores the board when the learned
    score is in use. Returns a line for the run summary, or None when nothing was checked."""
    from . import feedback
    if not (cfg.get("learning") or {}).get("auto"):
        return None
    try:
        rep = feedback.retrain(conn, cfg)
    except Exception as e:  # learning must never break the hourly run
        log.warning("retraining failed: %s", e)
        return f"learning skipped: {e}"
    if rep["action"] in ("promoted", "retired") and (cfg.get("scoring") or {}).get("learned"):
        score(conn, cfg, resume, rescore_all=True, ollama=ollama)
    return None if rep["action"] == "wait" else f"learned score {rep['action']}"


def deep(conn, cfg: dict, resume: str, ollama: Ollama, top_n: int | None = None, on_job=None) -> tuple[int, str | None]:
    """Deep-score the shortlist. Returns (count, problem or None)."""
    dcfg = cfg.get("deep") or {}
    if str(cfg.get("brain") or "ollama").lower() == "claude":
        return 0, "Careful reviews come from Claude (brain: claude in settings), not the local model"
    model = dcfg.get("model", "qwen2.5:7b")
    n = top_n or int(dcfg.get("top_n", 20))
    if not ollama.available():
        return 0, "Ollama isn't running. Install it from ollama.com, then run: ollama serve"
    if not ollama.has_model(model):
        return 0, f"Model {model} isn't downloaded. Run: ollama pull {model}"
    done = 0
    for row in db.shortlist_for_deep(conn, n):
        try:
            s, details = deep_score(ollama, model, resume, _as_dict(row))
        except Exception as e:  # one bad reply shouldn't stop the batch
            log.warning("Deep score failed for %s: %s", row["id"], e)
            continue
        db.save_deep(conn, row["id"], s, details)
        done += 1
        if on_job:
            on_job(row, s)
    return done, None


# ---------- tailoring (step 4) ----------

def _slug(s: str, n: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:n].rstrip("-") or "job"


def resume_json_path(cfg: dict) -> Path:
    return Path(cfg.get("resume_json") or Path(cfg["database"]).parent / "resume.json")


def load_structured_resume(cfg: dict) -> dict:
    """resume.json next to config.yaml; created from your resume the first time."""
    from .resume import load_resume
    return rs.load_or_create(load_resume(cfg["resume"]), resume_json_path(cfg))


def tailor_job(conn, cfg: dict, job_id: str, ollama: Ollama | None = None, pdf: bool = True,
               rewrites: dict | None = None) -> dict:
    """Tailor your resume for one job and write the files. Returns what was made.

    rewrites: {"summary": ..., "bullets": {id: text}} from Claude (MCP); checked the
    same way as the local model's, and used instead of it."""
    row = db.get(conn, job_id)
    if row is None:
        raise ValueError(f"No job with id {job_id}")
    job = _as_dict(row)
    resume = load_structured_resume(cfg)
    tcfg = cfg.get("tailor") or {}
    model = tcfg.get("model") or (cfg.get("deep") or {}).get("model", "qwen2.5:7b")
    extra = (cfg.get("scoring") or {}).get("extra_skills") or None
    use_model = ollama if tcfg.get("reword", True) else None
    result = tailor.tailor(resume, job, ollama=None if rewrites is not None else use_model,
                           model=model, extra=extra, rewrites=rewrites)

    out_root = Path(cfg.get("output") or Path(cfg["database"]).parent / "applications")
    folder = out_root / f"{_slug(job['company'], 20)}-{_slug(job['title'])}"
    folder.mkdir(parents=True, exist_ok=True)

    # one page at most (tailor.max_pages): leave out the bullets that matter least for this job
    from . import onepage
    max_pages = onepage.settings(cfg)
    own_tex = str(cfg.get("resume", "")).lower().endswith(".tex") and tcfg.get("keep_my_template", True)
    reps = {c.before: c.after for c in result.changes if c.where.startswith("bullet b")}
    original = {b["id"]: b["text"] for s in resume.get("sections") or [] for e in s.get("entries") or []
                for b in e.get("bullets") or []}
    src = Path(cfg["resume"]).read_text(encoding="utf-8", errors="ignore") if own_tex else ""

    def tex_for(res: dict) -> tuple[str, list[str]]:
        if own_tex:   # your own template: only bullet text is swapped (and cut bullets left out)
            kept = {b["id"] for s in res.get("sections") or [] for e in s.get("entries") or []
                    for b in e.get("bullets") or []}
            drop = {t for i, t in original.items() if i not in kept}
            return render.patch_user_tex(src, reps, drop=drop)
        return render.to_tex(res), []

    tex_name = "resume.tex"
    tex_path = folder / tex_name
    measure = None
    if pdf and max_pages and render.tectonic_path():
        fit_dir = folder / ".fit"
        fit_dir.mkdir(exist_ok=True)

        def measure(res: dict) -> int | None:
            t = fit_dir / "resume.tex"
            t.write_text(tex_for(res)[0], encoding="utf-8")
            try:
                built = render.compile_pdf(t)
                return onepage.page_count(built) if built else None
            except Exception as e:   # can't build: fall back to the estimate
                log.warning("couldn't measure the resume's length: %s", e)
                return None
    cuts, pages = [], None
    if max_pages:
        fitted, cuts, pages = onepage.fit(result.resume, job, max_pages, measure, extra, allow_summary=not own_tex)
        if cuts:
            result.resume = fitted
            result.cut = cuts
    if measure is not None:
        import shutil
        shutil.rmtree(folder / ".fit", ignore_errors=True)

    (folder / "resume.json").write_text(json.dumps(result.resume, indent=2, ensure_ascii=False), encoding="utf-8")
    (folder / "changes.md").write_text(tailor.changes_markdown(result, job), encoding="utf-8")
    (folder / "meta.json").write_text(json.dumps({
        "gaps": result.gaps, "matched": result.matched, "reworded_by": result.reworded_by,
        "changes": len(result.changes), "blocked": len(result.rejected),
        "max_pages": max_pages, "cut_to_fit": len(cuts),
    }, indent=2), encoding="utf-8")
    (folder / "job.txt").write_text(f"{job['title']} at {job['company']}\n{row['url']}\n\n{job['description']}",
                                    encoding="utf-8")

    tex, missing = tex_for(result.resume)
    if missing:
        log.warning("%d reworded bullets weren't found in your .tex and were left as they were", len(missing))
    tex_path.write_text(tex, encoding="utf-8")

    pdf_path, pdf_problem = None, None
    if pdf:
        try:
            pdf_path = render.compile_pdf(tex_path)
            if pdf_path is None:
                pdf_problem = "Tectonic isn't installed, so only the .tex was made. Install: brew install tectonic"
            elif max_pages:
                pages = onepage.page_count(pdf_path)
        except Exception as e:  # keep the .tex even if LaTeX fails
            pdf_problem = str(e)
    if max_pages and pages and pages > max_pages and not pdf_problem:
        pdf_problem = (f"The tailored resume is still {pages} pages after leaving out every extra bullet. "
                       "Shorten a few bullets on the job page and save.")
    cover_files = None
    if (cfg.get("cover_letter") or {}).get("enabled", True):
        from . import cover
        use_cover_model = (cfg.get("brain") or "ollama") != "claude"
        cmodel = (cfg.get("cover_letter") or {}).get("model") or model
        try:
            letter = cover.write(result.resume, job, ollama=ollama if use_cover_model else None,
                                 model=cmodel, extra=extra)
            cover_files = cover.save(letter, folder, pdf=pdf)
        except Exception as e:  # the resume is still useful without a letter
            log.warning("cover letter failed: %s", e)
    db.save_tailored(conn, row["id"], str(folder))
    return {
        "folder": str(folder),
        "tex": str(tex_path),
        "pdf": str(pdf_path) if pdf_path else None,
        "pdf_problem": pdf_problem,
        "pages": pages,
        "cut_to_fit": cuts,
        "cover": cover_files,
        "result": result,
    }


# ---------- applying (step 5) ----------

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")


def applicant_profile(cfg: dict) -> dict:
    """config.yaml 'applicant', with name, email, phone and links filled in
    from your resume where you left them out."""
    app = dict(cfg.get("applicant") or {})
    try:
        resume = load_structured_resume(cfg)
    except Exception:
        return app
    contact = " | ".join(resume.get("contact", []))
    if resume.get("name") and not (app.get("first_name") or app.get("full_name")):
        app["full_name"] = resume["name"]
    if not app.get("email") and (m := _EMAIL.search(contact)):
        app["email"] = m.group()
    if not app.get("phone") and (m := _PHONE.search(contact)):
        app["phone"] = m.group()
    for key, host in (("linkedin", "linkedin.com"), ("github", "github.com")):
        if not app.get(key):
            m = re.search(rf"(?:https?://)?(?:www\.)?{re.escape(host)}/[^\s|,]+(?:\s[a-z]+)?", contact, re.I)
            if m:
                link = m.group().strip()
                app[key] = link if link.startswith("http") else "https://" + link.replace(" ", "")
    return app


def resume_file_for(conn, cfg: dict, job_id: str) -> str | None:
    """The tailored PDF if there is one, else your own resume if it's a PDF."""
    a = db.application(conn, job_id)
    if a and a["folder"] and (Path(a["folder"]) / "resume.pdf").exists():
        return str(Path(a["folder"]) / "resume.pdf")
    r = str(cfg.get("resume") or "")
    return r if r.lower().endswith(".pdf") and Path(r).exists() else None


def start_apply(conn, cfg: dict, job_id: str, ollama: Ollama | None = None, headless: bool = False):
    """Open the job's application in a browser and fill it. Returns the running session."""
    from .apply.session import ApplySession
    from .resume import load_resume

    row = db.get(conn, job_id)
    if row is None:
        raise ValueError(f"No job with id {job_id}")
    acfg = cfg.get("apply") or {}
    base = Path(cfg["database"]).parent
    profile_dir = acfg.get("profile_dir") or str(base / ".browser-profile")
    model = (cfg.get("tailor") or {}).get("model") or (cfg.get("deep") or {}).get("model", "qwen2.5:7b")
    try:
        resume_text = load_resume(cfg["resume"])
    except Exception:
        resume_text = ""
    from . import cover
    a = db.application(conn, row["id"])
    folder = a["folder"] if a else None
    s = ApplySession(
        row["apply_url"] or row["url"], applicant_profile(cfg), base / "answers.json",
        resume_pdf=resume_file_for(conn, cfg, row["id"]), job=_as_dict(row), resume_text=resume_text,
        cover_letter=cover.file_for(folder), cover_text=cover.text_for(folder),
        ollama=ollama, model=model, headless=headless, profile_dir=Path(profile_dir).expanduser(),
        browser_channel=acfg.get("browser", "chrome"),
    )
    s.job_id = row["id"]
    s.start()
    return s


def finish_apply(conn, session, submitted: bool) -> None:
    """You're done with the form: remember your answers, record what happened."""
    rep = session.finish()
    if rep is not None and getattr(rep, "checked", 0):
        from . import feedback
        feedback.log_form(conn, session.job_id, rep.checked, rep.corrected)
    if submitted:
        db.set_status(conn, session.job_id, "applied")
        db.set_application_state(conn, session.job_id, "submitted", how="you")
    elif rep and not rep.error:
        db.set_application_state(conn, session.job_id, "filled")
