"""Local dashboard: python -m jobhunt serve  ->  http://localhost:8765

Runs on your computer only (bound to 127.0.0.1). While it's running it
fetches and scores new jobs on a schedule, even with the browser tab closed.
"""

from __future__ import annotations

import json
import logging
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import config as config_mod
from . import db, pipeline, render
from . import resume_struct as rs
from .llm import Ollama
from .resume import load_resume

log = logging.getLogger(__name__)

WEB = Path(__file__).parent / "web"
RESUME_TYPES = {".pdf", ".tex", ".md", ".txt"}


class State:
    """What the background runner is doing, shown on every page."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.last_run: datetime | None = None
        self.last_message = "Not run yet."
        self.next_run: datetime | None = None


def create_app(config_path: str | Path = "config.yaml", schedule: bool = True) -> FastAPI:
    config_path = Path(config_path).resolve()
    app = FastAPI(title="jobhunt", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(WEB))
    state = State()
    app.state.jobhunt = state

    def cfg() -> dict:
        return config_mod.load(config_path)

    def configured() -> bool:
        if not config_path.exists():
            return False
        c = cfg()
        return bool(c.get("resume")) and Path(c["resume"]).exists()

    def conn():
        return db.connect(cfg()["database"])

    def page(request: Request, name: str, **ctx):
        return templates.TemplateResponse(request, name, {"state": state, **ctx})

    # ---------- background runs ----------

    def run_cycle(fetch: bool = True) -> None:
        if not state.lock.acquire(blocking=False):
            return  # already running
        state.running = True
        try:
            c = cfg()
            cn = db.connect(c["database"])
            ollama = Ollama(c["ollama_url"])
            parts = []
            if fetch:
                rep = pipeline.fetch(cn, c)
                parts.append(f"{rep.new} new of {rep.kept} matching jobs")
                if rep.skipped_boards:
                    parts.append(f"skipped {', '.join(rep.skipped_boards)}")
            resume = load_resume(c["resume"])
            n, backend = pipeline.score(cn, c, resume, ollama=ollama)
            parts.append(f"scored {n} ({backend})")
            if (c.get("deep") or {}).get("enabled", True):
                done, problem = pipeline.deep(cn, c, resume, ollama)
                parts.append(f"deep-scored {done}" if not problem else f"deep score skipped: {problem}")
            state.last_message = "; ".join(parts)
        except Exception as e:  # shown on the page; the next run tries again
            log.exception("run failed")
            state.last_message = f"Run failed: {e}"
        finally:
            state.last_run = datetime.now()
            state.running = False
            state.lock.release()

    def start_background(fetch: bool = True) -> None:
        if not schedule:  # tests and one-off use: no background work
            return
        threading.Thread(target=run_cycle, kwargs={"fetch": fetch}, daemon=True).start()

    scheduler = None
    if schedule:
        from apscheduler.schedulers.background import BackgroundScheduler

        scheduler = BackgroundScheduler()
        minutes = 60
        if config_path.exists():
            minutes = int((cfg().get("server") or {}).get("every_minutes", 60))

        def tick():
            state.next_run = datetime.now() + timedelta(minutes=minutes)
            if configured():
                run_cycle()

        scheduler.add_job(tick, "interval", minutes=minutes, next_run_time=datetime.now() + timedelta(seconds=5))
        state.next_run = datetime.now() + timedelta(seconds=5)

    @asynccontextmanager
    async def lifespan(_app):
        if scheduler:
            scheduler.start()
        yield
        if scheduler:
            scheduler.shutdown(wait=False)

    app.router.lifespan_context = lifespan

    # ---------- pages ----------

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, min_score: float = 0, status: str = "", q: str = "",
             remote: bool = False, source: str = "", sort: str = "score"):
        if not configured():
            return RedirectResponse("/setup", status_code=303)
        cn = conn()
        rows = db.search(cn, min_score=min_score, status=status or None, text=q,
                         remote_only=remote, source=source or None, sort=sort)
        jobs = [{**dict(r), "details": json.loads(r["score_details"] or "{}")} for r in rows]
        msg = {"running": "Started a run. The list updates when it finishes; reload in a minute.",
               "saved": "Saved. Finding and scoring jobs now; reload in a minute."}.get(
            request.query_params.get("msg", ""), "")
        return page(request, "jobs.html", jobs=jobs, counts=db.counts(cn), message=msg,
                    f={"min_score": min_score, "status": status, "q": q, "remote": remote,
                       "source": source, "sort": sort})

    @app.get("/job/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: str):
        cn = conn()
        row = db.get(cn, job_id)
        if row is None:
            raise HTTPException(404, "No such job")
        app_row = db.application(cn, row["id"])
        tailored = None
        if app_row and app_row["folder"] and Path(app_row["folder"]).exists():
            folder = Path(app_row["folder"])
            tailored = {
                "folder": str(folder),
                "changes": (folder / "changes.md").read_text(encoding="utf-8") if (folder / "changes.md").exists() else "",
                "resume": json.loads((folder / "resume.json").read_text(encoding="utf-8")),
                "has_pdf": (folder / "resume.pdf").exists(),
                "approved": bool(app_row["approved"]),
            }
        return page(request, "job.html", job=dict(row),
                    details=json.loads(row["score_details"] or "{}"),
                    deep=json.loads(row["deep_details"] or "{}"), tailored=tailored,
                    message=request.query_params.get("msg", ""))

    @app.post("/job/{job_id}/status")
    def job_status(job_id: str, status: str = Form(...), back: str = Form("/")):
        db.set_status(conn(), job_id, status)
        return RedirectResponse(back if back.startswith("/") else "/", status_code=303)

    @app.post("/job/{job_id}/tailor")
    def job_tailor(job_id: str, reword: bool = Form(True)):
        c = cfg()
        c["tailor"] = {**(c.get("tailor") or {}), "reword": reword}
        made = pipeline.tailor_job(conn(), c, job_id, ollama=Ollama(c["ollama_url"]))
        msg = made["pdf_problem"] or "Tailored. Check the changes, then approve."
        return RedirectResponse(f"/job/{job_id}?msg={quote(msg)}", status_code=303)

    @app.post("/job/{job_id}/edit")
    async def job_edit(job_id: str, request: Request):
        """Save your edits to the tailored bullets/summary, rebuild the PDF."""
        cn = conn()
        app_row = db.application(cn, job_id)
        if not app_row:
            raise HTTPException(404, "Tailor this job first")
        folder = Path(app_row["folder"])
        data = json.loads((folder / "resume.json").read_text(encoding="utf-8"))
        form = await request.form()
        if "summary" in form:
            data["summary"] = str(form["summary"]).strip()
        for s in data["sections"]:
            for e in s.get("entries", []):
                for b in e["bullets"]:
                    if f"bullet_{b['id']}" in form:
                        b["text"] = str(form[f"bullet_{b['id']}"]).strip()
        (folder / "resume.json").write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        c = cfg()
        if not str(c.get("resume", "")).lower().endswith(".tex"):
            (folder / "resume.tex").write_text(render.to_tex(data), encoding="utf-8")
        msg = "Saved."
        try:
            if render.compile_pdf(folder / "resume.tex") is None:
                msg = "Saved. Install Tectonic to get a PDF: brew install tectonic"
        except Exception as e:
            msg = f"Saved, but the PDF failed: {e}"[:300]
        db.set_approved(cn, job_id, "approve" in form)
        return RedirectResponse(f"/job/{job_id}?msg={quote(msg)}", status_code=303)

    @app.get("/job/{job_id}/file/{name}")
    def job_file(job_id: str, name: str):
        if name not in ("resume.pdf", "resume.tex", "changes.md", "resume.json"):
            raise HTTPException(404)
        app_row = db.application(conn(), job_id)
        if not app_row:
            raise HTTPException(404)
        path = Path(app_row["folder"]) / name
        if not path.exists():
            raise HTTPException(404)
        return FileResponse(path, filename=name)

    @app.post("/run")
    def run_now():
        start_background()
        return RedirectResponse("/?msg=" + quote("running"), status_code=303)

    @app.get("/status")
    def status():
        return {
            "running": state.running,
            "last_run": state.last_run.isoformat(timespec="minutes") if state.last_run else None,
            "last_message": state.last_message,
            "next_run": state.next_run.isoformat(timespec="minutes") if state.next_run else None,
        }

    # ---------- resume ----------

    @app.get("/resume", response_class=HTMLResponse)
    def resume_page(request: Request):
        if not configured():
            return RedirectResponse("/setup", status_code=303)
        data = pipeline.load_structured_resume(cfg())
        return page(request, "resume.html", resume_json=json.dumps(data, indent=2, ensure_ascii=False),
                    resume=data, path=str(pipeline.resume_json_path(cfg())),
                    message=request.query_params.get("msg", ""))

    @app.post("/resume")
    def resume_save(resume_json: str = Form(...), action: str = Form("save")):
        path = pipeline.resume_json_path(cfg())
        if action == "reparse":
            path.unlink(missing_ok=True)
            pipeline.load_structured_resume(cfg())
            return RedirectResponse("/resume?msg=" + quote("Re-read your resume file."), status_code=303)
        try:
            data = json.loads(resume_json)
            assert isinstance(data.get("sections"), list)
        except Exception:
            return RedirectResponse("/resume?msg=" + quote("That isn't valid resume JSON; nothing was saved."), status_code=303)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return RedirectResponse("/resume?msg=" + quote("Saved."), status_code=303)

    # ---------- setup ----------

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page(request: Request):
        raw = config_mod.load_raw(config_path)
        return page(request, "setup.html", raw=raw, has_config=config_path.exists(),
                    resume_ok=configured(), message=request.query_params.get("msg", ""))

    @app.post("/setup")
    async def setup_save(request: Request):
        form = await request.form()
        raw = config_mod.load_raw(config_path)
        lines = lambda k: [x.strip() for x in str(form.get(k, "")).replace(",", "\n").splitlines() if x.strip()]  # noqa: E731
        prof = raw.setdefault("profile", {})
        prof["target_titles"] = lines("target_titles")
        prof["exclude_titles"] = lines("exclude_titles")
        prof["locations"] = lines("locations")
        prof["remote_ok"] = "remote_ok" in form
        prof["level"] = str(form.get("level", "entry"))
        try:
            prof["years_experience"] = float(form.get("years_experience") or 0)
        except ValueError:
            prof["years_experience"] = 0
        raw["sources"] = {s: lines(f"src_{s}") for s in ("greenhouse", "lever", "ashby")}
        auto = raw.setdefault("auto", {})
        auto["enabled"] = "auto_enabled" in form
        auto["min_score"] = int(form.get("auto_min_score") or 85)
        auto["daily_cap"] = int(form.get("auto_daily_cap") or 10)

        upload = form.get("resume_file")
        if isinstance(upload, UploadFile) or hasattr(upload, "filename"):
            if upload.filename:
                suffix = Path(upload.filename).suffix.lower()
                if suffix not in RESUME_TYPES:
                    return RedirectResponse("/setup?msg=" + quote("Resume must be .pdf, .tex, .md or .txt"), status_code=303)
                dest = config_path.parent / f"resume{suffix}"
                dest.write_bytes(await upload.read())
                raw["resume"] = dest.name
                # a new resume means resume.json must be rebuilt
                (config_path.parent / "resume.json").unlink(missing_ok=True)
        config_mod.save(config_path, raw)
        try:
            load_resume(config_mod.load(config_path)["resume"])
        except Exception as e:
            return RedirectResponse("/setup?msg=" + quote(f"Saved, but your resume couldn't be read: {e}"[:300]), status_code=303)
        start_background()
        return RedirectResponse("/?msg=" + quote("saved"), status_code=303)

    return app


def serve(config_path: str = "config.yaml", host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    import uvicorn

    if open_browser:
        import webbrowser

        threading.Timer(1.5, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    uvicorn.run(create_app(config_path), host=host, port=port, log_level="warning")
