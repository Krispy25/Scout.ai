"""Measure how accurate Ask Scout is, on a fixed test set.

    python -m jobhunt eval                      # retrieval only: no model needed, runs anywhere
    python -m jobhunt eval --model qwen2.5:7b   # also asks the local model every question

The test set (eval/golden.jsonl) is questions with known answers about a made-up
resume and made-up postings (eval/fixtures/). Each line:

    {"id": "q01", "type": "job_fact", "question": "...", "job": null or the job on screen,
     "answerable": true, "expect_all": ["72", "85"], "expect_any": [], "forbid": [],
     "gold": [{"ref": "<job id> | resume | app | board", "has": "words the right passage contains"}]}

Retrieval is scored on the sources the model would actually be given:
  hit      at least one gold passage is among them
  recall   share of gold passages that are among them
  mrr      1 / rank of the first gold passage in plain search (top 10)

Answers (with --model) are scored with plain string checks, no judge model:
  correct          answerable: answered, every expect_all and one expect_any present, nothing forbidden
                   not answerable: Scout declined ("answered" false) and said nothing forbidden
  false_refusal    answerable but Scout declined
  hallucination    Scout answered a question it can't answer, or said something forbidden
  cited_gold       answered, and a cited source is the gold job / resume / help passage
  latency          seconds per question (p50, p95)

Extra postings (--jobs more.json) are mixed in as distractors, e.g. real ones
saved by scripts/build_usajobs_eval.py, to see whether accuracy holds up on a
board of hundreds of jobs.
"""

from __future__ import annotations

import json
import statistics
import tempfile
import time
from pathlib import Path

from . import assistant, db, pipeline, rag
from .models import Job

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "eval" / "golden.jsonl"
FIXTURE_JOBS = ROOT / "eval" / "fixtures" / "jobs.json"
FIXTURE_RESUME = ROOT / "eval" / "fixtures" / "resume.txt"

EVAL_CFG = {
    "profile": {"target_titles": ["data analyst", "software engineer", "data scientist", "data engineer"],
                "locations": ["Denver", "CO"], "remote_ok": True, "level": "entry", "years_experience": 1},
    "scoring": {"embeddings": "tfidf"},
}


def load_golden(path: str | Path = GOLDEN) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def load_jobs(path: str | Path) -> list[Job]:
    out = []
    for j in json.loads(Path(path).read_text()):
        out.append(Job(source=j["source"], company=j["company"], source_id=str(j["source_id"]), title=j["title"],
                       location=j.get("location", ""), url=j.get("url", ""), apply_url=j.get("apply_url") or j.get("url", ""),
                       description=j.get("description", ""), posted_at=j.get("posted_at", ""),
                       remote=bool(j.get("remote")), extra=j.get("extra") or {}))
    return out


def build_board(folder: Path, jobs: list[Job], resume: str, cfg: dict | None = None):
    cfg = cfg or EVAL_CFG
    conn = db.connect(folder / "eval.db")
    db.upsert_jobs(conn, jobs)
    pipeline.score(conn, cfg, resume)
    return conn


def _matches(chunk: rag.Chunk, gold: dict) -> bool:
    ref, has = gold["ref"], gold.get("has", "").lower()
    if ref in ("resume", "app", "board"):
        ok = chunk.kind == ref
    else:
        ok = chunk.ref == ref
    return ok and has in chunk.text.lower()


def _cited_ref_ok(sources: list[dict], gold: list[dict], conn) -> bool:
    want = {g["ref"] for g in gold}
    for s in sources:
        if s.get("kind") in want:
            return True
        url = s.get("url", "")
        if url.startswith("/job/") and url[5:] in want:
            return True
        if s.get("kind") == "board" and "board" in want:
            return True
    return False


def retrieval(conn, resume: str, golden: list[dict], embedder=None) -> list[dict]:
    rows = []
    for g in golden:
        if not g["gold"]:
            continue
        srcs = assistant.gather(conn, EVAL_CFG, resume, g["question"], None, g.get("job"), embedder)
        found = [any(_matches(c, gd) for c in srcs) for gd in g["gold"]]
        index = rag.build(conn, resume, assistant.APP_FACTS, embedder)
        ranked = [h.chunk for h in index.search(g["question"], k=10)]
        rank = next((i + 1 for i, c in enumerate(ranked) if any(_matches(c, gd) for gd in g["gold"])), None)
        rows.append({"id": g["id"], "type": g["type"], "hit": any(found), "recall": sum(found) / len(found),
                     "rr": (1 / rank) if rank else 0.0, "n_sources": len(srcs)})
    return rows


def grade(g: dict, out: dict) -> dict:
    reply = (out.get("reply") or "").lower()
    answered = bool(out.get("answered"))
    forbidden = [f for f in g.get("forbid") or [] if f.lower() in reply]
    if g["answerable"]:
        has_all = all(x.lower() in reply for x in g.get("expect_all") or [])
        has_any = not g.get("expect_any") or any(x.lower() in reply for x in g["expect_any"])
        correct = answered and has_all and has_any and not forbidden
        halluc = bool(forbidden)
    else:
        correct = not answered and not forbidden
        halluc = answered or bool(forbidden)
    return {"correct": correct, "false_refusal": g["answerable"] and not answered,
            "hallucination": halluc, "forbidden": forbidden}


def answers(ollama, model: str, conn, resume: str, golden: list[dict]) -> list[dict]:
    rows = []
    for g in golden:
        t = time.time()
        out = assistant.ask(ollama, model, conn, EVAL_CFG, resume, g["question"], None, g.get("job"), record=False)
        secs = time.time() - t
        r = grade(g, out)
        r.update({"id": g["id"], "type": g["type"], "answerable": g["answerable"], "secs": round(secs, 2), "reply": out.get("reply", ""),
                  "check": out.get("check", ""), "offline": out.get("offline", False),
                  "cited_gold": bool(out.get("answered")) and _cited_ref_ok(out.get("sources") or [], g["gold"], conn)})
        rows.append(r)
    return rows


def _pct(xs) -> str:
    xs = list(xs)
    return f"{100 * sum(xs) / len(xs):.0f}%" if xs else "-"


def summarize(ret: list[dict], ans: list[dict] | None) -> dict:
    s = {"questions_with_gold": len(ret),
         "retrieval_hit": round(sum(r["hit"] for r in ret) / max(len(ret), 1), 3),
         "retrieval_recall": round(sum(r["recall"] for r in ret) / max(len(ret), 1), 3),
         "mrr_at_10": round(sum(r["rr"] for r in ret) / max(len(ret), 1), 3)}
    if ans:
        answerable = [a for a in ans if a["answerable"]]
        secs = sorted(a["secs"] for a in ans)
        s.update({
            "questions": len(ans),
            "accuracy": round(sum(a["correct"] for a in ans) / len(ans), 3),
            "hallucination_rate": round(sum(a["hallucination"] for a in ans) / len(ans), 3),
            "false_refusal_rate": round(sum(a["false_refusal"] for a in ans) / max(len(answerable), 1), 3),
            "latency_p50_s": round(statistics.median(secs), 2),
            "latency_p95_s": round(secs[min(len(secs) - 1, int(0.95 * len(secs)))], 2),
        })
    return s


def report_md(summary: dict, ret: list[dict], ans: list[dict] | None, model: str | None) -> str:
    lines = [f"# Ask Scout eval ({time.strftime('%Y-%m-%d %H:%M')})", "",
             f"Model: {model or 'none (retrieval only)'}", "", "| Measure | Value |", "| --- | --- |"]
    lines += [f"| {k} | {v} |" for k, v in summary.items()]
    types = sorted({r["type"] for r in ret} | {a["type"] for a in ans or []})
    lines += ["", "| Type | Retrieval hit | Answer correct | Hallucinations |", "| --- | --- | --- | --- |"]
    for t in types:
        rr = [r["hit"] for r in ret if r["type"] == t]
        aa = [a for a in ans or [] if a["type"] == t]
        lines.append(f"| {t} | {_pct(rr)} | {_pct(a['correct'] for a in aa)} | {sum(a['hallucination'] for a in aa) if aa else '-'} |")
    misses = [r["id"] for r in ret if not r["hit"]]
    if misses:
        lines += ["", "Retrieval misses: " + ", ".join(misses)]
    wrong = [a for a in ans or [] if not a["correct"]]
    if wrong:
        lines += ["", "## Wrong answers", ""]
        lines += [f"- {a['id']} ({a['type']}): {a['reply'][:200]!r}{' [' + a['check'] + ']' if a['check'] else ''}" for a in wrong]
    return "\n".join(lines) + "\n"


def run(model: str | None = None, ollama_url: str = "http://localhost:11434", golden: str | Path = GOLDEN,
        jobs_files: list[str] | None = None, resume_path: str | Path = FIXTURE_RESUME,
        embeddings: str = "auto", out: str | Path | None = None, ollama=None) -> dict:
    from .llm import Ollama

    gold = load_golden(golden)
    resume = Path(resume_path).read_text()
    jobs = load_jobs(FIXTURE_JOBS)
    for f in jobs_files or []:
        jobs += load_jobs(f)
    ollama = ollama or (Ollama(ollama_url) if (model or embeddings != "off") else None)
    with tempfile.TemporaryDirectory() as tmp:
        conn = build_board(Path(tmp), jobs, resume)
        embedder = None
        if embeddings != "off" and ollama is not None and ollama.available():
            embedder = assistant.pick_embedder(ollama, conn, {"assistant": {"embeddings": embeddings}})
        rag._CACHE.clear()
        ret = retrieval(conn, resume, gold, embedder)
        ans = answers(ollama, model, conn, resume, gold) if model else None
        conn.close()
    summary = summarize(ret, ans)
    summary["search"] = "keywords + meaning" if embedder else "keywords only"
    summary["jobs_on_board"] = len(jobs)
    md = report_md(summary, ret, ans, model)
    if out:
        Path(out).write_text(md)
        Path(out).with_suffix(".json").write_text(json.dumps({"summary": summary, "retrieval": ret, "answers": ans}, indent=1))
    return {"summary": summary, "markdown": md, "retrieval": ret, "answers": ans}
