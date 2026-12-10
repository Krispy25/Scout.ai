# jobhunt

A free job-hunt assistant that runs on your own computer. It pulls fresh jobs
from company career boards every hour, scores each one against your resume,
and shows you the best matches first.

No accounts, no API keys, no server costs. Your resume never leaves your machine.

> Status: step 1 of the plan (job feed + scoring). Resume tailoring, the
> dashboard and form filling come next.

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

## Commands

| Command | What it does |
| --- | --- |
| `python -m jobhunt run [--every 60] [--no-deep]` | Fetch, score, deep-score, show the top 20 |
| `python -m jobhunt fetch` | Pull jobs only |
| `python -m jobhunt score [--all]` | Fast-score new jobs (or re-score all, after editing your resume) |
| `python -m jobhunt deep [-n 20]` | Careful score for the top N with a local model |
| `python -m jobhunt top [-n 20] [--new]` | Best matches, or newest first |
| `python -m jobhunt show <id>` | Why a job scored the way it did |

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
