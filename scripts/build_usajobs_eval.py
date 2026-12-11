"""Turn real USAJobs postings into extra Ask Scout test questions.

US federal job postings are public domain, so this is real data you can test on and share.
It needs the free USAJobs key that Scout already uses (sources.usajobs in config.yaml,
or USAJOBS_API_KEY and USAJOBS_EMAIL).

    python scripts/build_usajobs_eval.py --title "data analyst" --location Denver
    python -m jobhunt eval --model qwen2.5:7b --jobs eval_data/usajobs_jobs.json \
        --golden eval_data/usajobs_golden.jsonl

For each posting it asks what the job pays and when it closes (facts Scout writes into the
posting as "Pay:" and "Closes:" lines), plus one question the posting can't answer, so a
model that guesses gets caught.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from jobhunt import config  # noqa: E402
from jobhunt.sources import fetch_usajobs  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "eval_data"


def questions(jobs) -> list[dict]:
    qs = []
    for j in jobs:
        name = f"the {j.title} job at {j.company}"
        pay = re.search(r"^Pay: \$([\d,]+)(?: - \$([\d,]+))?", j.description, re.M)
        if pay:
            want = [pay.group(1).split(",")[0]] + ([pay.group(2).split(",")[0]] if pay.group(2) else [])
            qs.append({"type": "job_fact", "question": f"What does {name} pay?", "answerable": True,
                       "expect_all": want, "expect_any": [], "forbid": [],
                       "gold": [{"ref": j.id, "has": "Pay:"}]})
        close = re.search(r"^Closes: (\d{4})-(\d{2})-(\d{2})", j.description, re.M)
        if close:
            y, m, d = close.groups()
            qs.append({"type": "job_fact", "question": f"When do applications close for {name}?", "answerable": True,
                       "expect_all": [], "expect_any": [f"{y}-{m}-{d}", f"{int(m)}/{int(d)}", y], "forbid": [],
                       "gold": [{"ref": j.id, "has": "Closes:"}]})
        if not re.search(r"sign(ing)?[- ]on bonus", j.description, re.I):
            qs.append({"type": "unanswerable", "question": f"How big is the signing bonus for {name}?",
                       "answerable": False, "expect_all": [], "expect_any": [], "forbid": ["$"],
                       "gold": []})
    for i, q in enumerate(qs, 1):
        q["id"] = f"usa{i:03d}"
        q["job"] = None
    return qs


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--title", action="append", help="job title to search (repeatable)")
    ap.add_argument("--location", default="", help="city or state, blank for anywhere")
    ap.add_argument("--limit", type=int, default=40, help="most postings to keep")
    a = ap.parse_args()
    cfg = config.load() if Path("config.yaml").exists() else {}
    opts = dict((cfg.get("sources") or {}).get("usajobs") or {})
    opts.setdefault("results_per_page", 50)
    opts["days"] = opts.get("days", 30)
    profile = {"target_titles": a.title or (cfg.get("profile") or {}).get("target_titles") or ["data analyst"],
               "locations": [a.location] if a.location else [], "remote_ok": False}
    with httpx.Client(timeout=60) as client:
        jobs = fetch_usajobs(client, opts, profile)[: a.limit]
    if not jobs:
        print("No postings came back. Try another title or location.")
        return 1
    OUT.mkdir(exist_ok=True)
    (OUT / "usajobs_jobs.json").write_text(json.dumps([{
        "source": j.source, "company": j.company, "source_id": j.source_id, "title": j.title,
        "location": j.location, "remote": j.remote, "url": j.url, "apply_url": j.apply_url,
        "description": j.description, "posted_at": j.posted_at} for j in jobs], indent=1))
    qs = questions(jobs)
    (OUT / "usajobs_golden.jsonl").write_text("".join(json.dumps(q) + "\n" for q in qs))
    print(f"Saved {len(jobs)} postings and {len(qs)} questions in {OUT.name}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
