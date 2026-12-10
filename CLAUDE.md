# CLAUDE.md: jobhunt project context

Read this first in every session. It holds the decisions already made, what
exists, and what to build next. Keep it up to date: when a step in the roadmap
is done, tick it, and record any new decision under "Decisions".

## What this is

A free, open-source job-hunt assistant that runs entirely on the user's own
computer. It pulls fresh jobs every hour, scores each one against the user's
resume, tailors a resume for the job they pick, and fills in the application.
Owner: Kris (GitHub `Krispy25`). It goes public on GitHub; if it takes off,
great, and if not, Kris uses it for his own job search.

## Decisions (don't reverse these without asking Kris)

- **Free and local.** No hosting, no accounts, no paid APIs. Everything runs on
  the user's machine.
- **No Claude or API key needed.** All AI work uses a free local model through
  Ollama (`qwen2.5:7b` default, `qwen2.5:3b` for lighter laptops;
  `nomic-embed-text` for embeddings). An MCP server for Claude users may be
  added later as an optional extra, but the tool must never depend on it.
- **Local server, not a desktop app or browser extension.** A FastAPI server
  runs in the background at localhost; the user opens the dashboard in Chrome.
  Started with a one-click script (`start.bat` / `start.sh`), optional
  start-on-boot. No Tauri/Electron.
- **Python** for the engine, SQLite for storage.
- **Two-pass scoring.** Pass 1 is fast for every job; pass 2 is a careful
  local-model read of the top N only.
- **Free job sources only for now.** Greenhouse, Lever, Ashby feeds (done);
  next Adzuna and USAJobs (free official APIs, free key), and JobSpy (scrapes
  Indeed, LinkedIn, Glassdoor, ZipRecruiter, Google Jobs). SerpApi is paid,
  so later.
- **JobSpy is off by default.** Scraping breaks those sites' terms and can get
  blocked, so the user turns it on in settings. Never auto-apply on those sites;
  their jobs show in the dashboard for the user to apply to themselves.
- **Form filling** uses Playwright plus the local model: Playwright reads every
  field (label, type, options), the model maps profile, saved answers, tailored
  resume and job description to each field and marks each answer "sure" or
  "ask me". Uncertain fields are highlighted for the user, and the user's fix is
  saved for next time.
- **Auto mode** (user opt-in) submits on its own only when ALL are true: score
  at or above the user's threshold (e.g. 85); form is Greenhouse, Lever or
  Ashby; the model is sure of every field; no salary, visa/sponsorship,
  demographic or legal-certification questions; no CAPTCHA; not applied before.
  Everything else goes to a review queue. Daily cap (e.g. 10/day). Morning
  summary of what was sent and what's waiting.
- **Never get around a CAPTCHA**; stop and queue for the user.
- **Tailoring never invents experience.** It rewords and reorders what's on
  the resume and flags missing skills instead of adding them.
- **Privacy:** resumes and answers stay on the computer except in the
  application itself. Personal files (`config.yaml`, `jobs.db`, `resume.*`) are
  gitignored.

## What exists (step 1, done)

```
jobhunt/
  sources.py   Greenhouse/Lever/Ashby fetchers -> Job records; bad boards skipped
  filters.py   keep jobs matching target/exclude titles and locations (remote ok)
  db.py        SQLite: jobs table, upsert, closed-job tracking, top/shortlist queries
  skills.py    skill vocabulary (~80 skills), required vs preferred sections,
               "X or Y" lines become one requirement
  scoring.py   pass 1: 50% meaning match (Ollama embeddings or TF-IDF fallback)
               + 35% skills (required x2) + 15% fit (seniority, years, location)
  deep.py      pass 2: local model returns JSON {score, verdict, strengths, gaps, highlight}
  llm.py       tiny Ollama client: available, has_model, embed, chat_json
  resume.py    load resume from .pdf / .tex / .md / .txt
  resume_struct.py  resume text -> resume.json sections/bullets (step 4)
  tailor.py    reorder + checked rewording for one job (step 4)
  render.py    resume.json -> LaTeX -> PDF via Tectonic (step 4)
  pipeline.py  fetch -> score -> deep, used by the CLI (and the server next)
  cli.py       python -m jobhunt init|fetch|score|deep|top|show|run [--every 60]
config.example.yaml   all settings, commented
tests/        27 pytest tests with sample feeds; network and Ollama are mocked
```

Run: `pip install -r requirements.txt`, `python -m jobhunt init`, edit
`config.yaml`, put a resume next to it, `python -m jobhunt run --every 60`.
Test: `python -m pytest -q`.

### Not yet verified against live data (do this first)

1. Run against the real feeds. The company board names in
   `config.example.yaml` are guesses; fix or replace the ones that 404.
2. Check that real Greenhouse/Lever/Ashby responses parse (field names were
   built from their docs; Ashby's `id` and Lever's `createdAt` are handled as
   optional).
3. Calibrate pass 1: `CALIBRATION` in `scoring.py` maps raw cosine to 0..1
   (TF-IDF 0.03-0.30, Ollama 0.45-0.80). With a few hundred real jobs, look at
   `semantic_raw` spread and adjust so a strong match lands around 80-90.
4. Sanity-check the top 20 by hand and tune weights in config.

## Roadmap

- [x] Step 1: job fetcher + two-pass scorer + CLI
- [ ] Step 1b: live-data check and calibration (above)
- [ ] Step 2: more free sources: Adzuna, USAJobs, JobSpy (opt-in), dedupe the
      same job across sources (company + normalized title + location)
- [x] Step 3: local server + dashboard (`server.py`, templates in `jobhunt/web/`,
      plain Jinja2 pages + a little vanilla JS, no HTMX/React build step;
      `start.sh` / `start.bat` with --on-boot via launchd / Task Scheduler)
  - FastAPI app reusing `pipeline.py`; APScheduler runs fetch+score hourly
    inside the server (keeps going with the tab closed)
  - Dashboard (HTMX or React): first-run setup (upload resume, titles,
    locations, level, auto-mode settings); top 100 newest matches sorted by
    score with filters; job detail with score breakdown and deep score;
    status: new / saved / applied / hidden
  - `start.bat` / `start.sh`: create venv, install, check Ollama, pull models
    sized to RAM, start server, open browser; optional start-on-boot
- [x] Step 4: resume tailoring + PDF (CLI; approve/edit UI comes with the dashboard)
  - `resume_struct.py` parses the resume into resume.json once (user can edit)
  - `tailor.py`: reorder always; local model rewords; every rewrite checked
    (no new skills, no new numbers, length cap), failures listed in changes.md
  - `render.py`: Jinja2 LaTeX template (`templates/resume.tex.j2`), Tectonic
    compile; a user's own .tex is kept and only bullet text swapped
  - Not yet verified: a real Tectonic PDF build (its package download was
    blocked where this was built) and rewording with a real qwen2.5 model
- [ ] Step 5: form-filling agent (Greenhouse first, then Lever, Ashby)
  - Playwright reads fields; local model maps answers with sure / ask-me;
    attach PDF; highlight blanks; save the user's answers; stop before Submit
- [ ] Step 6: review queue + auto mode (rules above), daily cap, morning
      summary, application log
- [ ] Step 7: polish + launch: README with demo GIF, Show HN, Reddit
      (r/cscareerquestions, r/jobs), LinkedIn
- [ ] Later, optional: MCP server exposing search_jobs, score_job,
      tailor_resume, build_resume_pdf, autofill_application, list_applications

## Working rules for this repo

- Keep it runnable at every step; add tests with mocked network/Ollama for
  anything new (see `tests/test_jobhunt.py` for the patterns).
- Free and local by default; anything paid or online must be optional.
- Plain, readable Python; no heavy frameworks beyond FastAPI, Playwright,
  httpx, PyYAML, pypdf.
- Explain trade-offs to Kris in plain words before big structural changes.
