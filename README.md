# jobhunt

A free job-hunt assistant that runs on your own computer. It pulls fresh jobs
from company career boards every hour, scores each one against your resume,
and shows you the best matches first.

No accounts, no API keys, no server costs. Your resume never leaves your machine.

> Status: job feed, scoring and resume tailoring work. The dashboard and form
> filling come next.

## Quick start

```bash
git clone https://github.com/Krispy25/jobhunt && cd jobhunt
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python -m jobhunt init          # creates config.yaml
# edit config.yaml: your titles, locations, level, and the companies to watch
# put your resume next to it (resume.pdf, .tex, .md or .txt)

python -m jobhunt run          # fetch + score once, then list your top 20
python -m jobhunt run --every 60   # keep going every hour
```

## The dashboard

The easy way: run `./start.sh` (macOS/Linux) or double-click `start.bat`
(Windows). It sets everything up on the first run, checks for Ollama and
downloads models sized to your computer's memory, then opens
http://localhost:8765.

- **Setup** (first visit): upload your resume, pick titles, places, level and
  the companies to watch.
- **Jobs**: your best matches, with filters for score, status, source and
  remote. Save, hide or mark applied.
- **Job page**: the score breakdown and deep score, and a button to tailor your
  resume for that job. Edit the tailored bullets right there, then approve.
- **Resume**: how jobhunt read your resume; fix anything it got wrong.

While the server runs it fetches and scores new jobs every hour (set
`server.every_minutes`), even with the tab closed. `./start.sh --on-boot`
starts it whenever you log in (macOS; `start.bat --on-boot` on Windows).
It only listens on your own computer (127.0.0.1).

Or by hand: `python -m jobhunt serve`.

## Commands

| Command | What it does |
| --- | --- |
| `python -m jobhunt run [--every 60] [--no-deep]` | Fetch, score, deep-score, show the top 20 |
| `python -m jobhunt fetch` | Pull jobs only |
| `python -m jobhunt score [--all]` | Fast-score new jobs (or re-score all, after editing your resume) |
| `python -m jobhunt deep [-n 20]` | Careful score for the top N with a local model |
| `python -m jobhunt top [-n 20] [--new]` | Best matches, or newest first |
| `python -m jobhunt show <id>` | Why a job scored the way it did |
| `python -m jobhunt resume` | Turn your resume into `resume.json` (check it once) |
| `python -m jobhunt tailor <id> [--no-reword] [--no-pdf]` | Tailored resume for one job, in `applications/<company>-<title>/` |

## How scoring works

**Pass 1, every job, in seconds.** A score out of 100:

| Part | Weight | How |
| --- | --- | --- |
| Meaning match | 50% | How close your resume and the posting are overall. Uses local embeddings (Ollama `nomic-embed-text`) if installed, otherwise TF-IDF, which needs no setup. |
| Skills match | 35% | Share of the posting's skills your resume shows. Required skills count double; "Tableau or Power BI" is met by either. |
| Fit checks | 15% | Seniority from the title, years of experience asked, and location. |

**Pass 2, the shortlist only.** A local model reads your resume and each of the
top 20 postings side by side and returns a score with strengths, gaps and what
to highlight. Run `jobhunt show <id>` to see it.

## Tailoring your resume

`python -m jobhunt tailor <id>` makes a folder with `resume.tex`, `resume.pdf`,
`changes.md` (every change, before and after) and the job posting.

- **Reorder, always:** the bullets that fit the job move up inside each role,
  the best-fitting projects go first, matching skills lead the skills list.
  Roles stay in date order.
- **Reword, with the local model:** the summary and bullets are rewritten in
  the posting's language. Each rewrite is checked: it can't name a skill your
  resume doesn't show, can't add a number, can't grow much longer. A rewrite
  that fails is dropped and listed under "blocked" in `changes.md`.
- **Gaps are listed, never added.**
- The first run turns your resume into `resume.json`. Open it once and fix
  anything the parser got wrong (a bullet in the wrong role, a missed heading).
- If your resume is a `.tex` file, your own template is kept and only the
  reworded bullet text is swapped in.
- PDFs are built with [Tectonic](https://tectonic-typesetting.github.io)
  (`brew install tectonic`); without it you get the `.tex` to compile anywhere.

## Optional: local AI (free)

Pass 1 works without it. For better meaning matches and the deep score:

1. Install [Ollama](https://ollama.com)
2. `ollama pull nomic-embed-text` (small, for embeddings)
3. `ollama pull qwen2.5:7b` (about 5 GB, needs ~8 GB RAM; on lighter laptops use `qwen2.5:3b` and set `deep.model` in config)

## Job sources

Free public career-board feeds, no key needed: Greenhouse, Lever and Ashby.
Add a company by the name in its board's URL, e.g. `boards.greenhouse.io/stripe` -> `stripe`.
Boards that don't exist are skipped with a warning.

## Tests

```bash
python -m pytest -q
```
