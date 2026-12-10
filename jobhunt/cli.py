"""Command line:  python -m jobhunt <command>

  init               create config.yaml to edit
  fetch              pull new jobs from the boards in config
  score [--all]      fast score (pass 1) for new jobs, or re-score everything
  deep [-n 20]       careful score (pass 2) for the top jobs, using a local model
  top [-n 20] [--new]  list the best matches (or the newest)
  show <id>          everything about one job and why it scored that way
  run [--every 60]   fetch + score + deep now, then repeat every N minutes
  resume             turn your resume into resume.json (edit it if anything is off)
  tailor <id>        tailor your resume for one job: resume.tex/.pdf + changes.md
  apply <id>         open the application in a browser and fill it (you press Submit)
  auto               run auto mode once (only if it's turned on in config)
  summary            what happened in the last 24 hours, and what's waiting on you
  serve              open the dashboard at http://localhost:8765 (keeps fetching hourly)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

from . import config, db, pipeline
from .llm import Ollama
from .resume import load_resume


def _short(s: str, n: int) -> str:
    s = (s or "").replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def _print_top(rows) -> None:
    if not rows:
        print("No scored jobs yet. Run: python -m jobhunt run")
        return
    print(f"{'score':>5} {'deep':>4}  {'title':<44} {'company':<12} {'location':<22} id")
    for r in rows:
        deep = f"{r['deep_score']:.0f}" if r["deep_score"] is not None else "-"
        print(
            f"{r['score']:>5.0f} {deep:>4}  {_short(r['title'], 44):<44} "
            f"{_short(r['company'], 12):<12} {_short(r['location'], 22):<22} {r['id']}"
        )


def _print_job(r) -> None:
    d = json.loads(r["score_details"] or "{}")
    print(f"{r['title']}  ·  {r['company']}  ·  {r['location']}")
    print(f"{r['url']}\n")
    if r["score"] is None:
        print("Not scored yet.")
        return
    print(f"Fast score {r['score']:.0f}/100")
    print(f"  meaning match  {d.get('semantic', 0) * 100:>5.0f}   ({d.get('semantic_backend')})")
    sk = d.get("skills")
    print(f"  skills match   {'  n/a' if sk is None else f'{sk * 100:>5.0f}'}")
    print(f"  fit checks     {d.get('fit', 0) * 100:>5.0f}   {d.get('fit_parts')}")
    print(f"  years asked: {d.get('years_required') or 'not stated'}   level: {d.get('job_level')}")
    print(f"  matched: {', '.join(d.get('matched_skills') or []) or '-'}")
    print(f"  missing (required): {', '.join(d.get('missing_required') or []) or '-'}")
    print(f"  missing (nice to have): {', '.join(d.get('missing_other') or []) or '-'}")
    if r["deep_score"] is not None:
        dd = json.loads(r["deep_details"] or "{}")
        print(f"\nDeep score {r['deep_score']:.0f}/100 ({dd.get('model')})")
        print(f"  {dd.get('verdict')}")
        for label in ("strengths", "gaps", "highlight"):
            for item in dd.get(label) or []:
                print(f"  {label[:-1] if label.endswith('s') else label}: {item}")


def _cycle(cfg, conn, ollama, do_deep: bool) -> None:
    stamp = datetime.now().strftime("%H:%M")
    rep = pipeline.fetch(conn, cfg)
    print(f"[{stamp}] fetched {rep.fetched} jobs, {rep.kept} match your titles/locations, "
          f"{rep.new} new, {rep.closed} closed")
    if rep.skipped_boards:
        print(f"         skipped boards: {', '.join(rep.skipped_boards)}")
    resume = load_resume(cfg["resume"])
    n, backend = pipeline.score(conn, cfg, resume, ollama=ollama)
    print(f"         scored {n} jobs ({backend})")
    if do_deep:
        done, problem = pipeline.deep(
            conn, cfg, resume, ollama,
            on_job=lambda row, s: print(f"         deep {s:>3.0f}  {_short(row['title'], 50)}"),
        )
        print(f"         deep-scored {done} jobs" if not problem else f"         deep score skipped: {problem}")
    if (cfg.get("auto") or {}).get("enabled"):
        from . import auto
        rep = auto.run(conn, cfg, ollama=ollama)
        print(f"         auto mode: sent {len(rep.sent)}, queued {len(rep.queued)}"
              + (f" ({rep.skipped_reason})" if rep.skipped_reason else ""))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="jobhunt", description="Free local job-hunt assistant")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("fetch")
    p = sub.add_parser("score"); p.add_argument("--all", action="store_true")
    p = sub.add_parser("deep"); p.add_argument("-n", type=int)
    p = sub.add_parser("top"); p.add_argument("-n", type=int, default=20); p.add_argument("--new", action="store_true")
    p = sub.add_parser("show"); p.add_argument("id")
    p = sub.add_parser("run")
    p.add_argument("--every", type=int, default=0, help="minutes between runs (0 = once)")
    p.add_argument("--no-deep", action="store_true")
    p = sub.add_parser("resume"); p.add_argument("--redo", action="store_true",
                                                 help="re-parse even if resume.json exists")
    p = sub.add_parser("tailor"); p.add_argument("id")
    p.add_argument("--no-pdf", action="store_true"); p.add_argument("--no-reword", action="store_true")
    p = sub.add_parser("apply"); p.add_argument("id")
    sub.add_parser("auto"); sub.add_parser("summary")
    sub.add_parser("claude-setup", help="print the settings that connect Scout to Claude Desktop / Claude Code")
    p = sub.add_parser("serve"); p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(message)s",
    )

    if args.cmd == "init":
        made = config.init(args.config)
        print(f"Created {args.config}. Edit it, put your resume next to it, then run: python -m jobhunt run"
              if made else f"{args.config} already exists.")
        return 0

    if args.cmd == "claude-setup":
        cfg_path = str(Path(args.config).resolve())
        repo = str(Path(__file__).resolve().parent.parent)
        snippet = {"mcpServers": {"scout": {
            "command": sys.executable, "args": ["-m", "jobhunt.mcp_server", "--config", cfg_path],
            "env": {"PYTHONPATH": repo}}}}
        print("Optional: let Claude use Scout. Set  brain: claude  in config.yaml first.\n")
        print("Claude Desktop: Settings > Developer > Edit Config, then add this inside the file")
        print("(merge with any mcpServers already there) and restart Claude:\n")
        print(json.dumps(snippet, indent=2))
        print("\nClaude Code: run this once:\n")
        print(f'claude mcp add scout -e PYTHONPATH="{repo}" -- "{sys.executable}" -m jobhunt.mcp_server --config "{cfg_path}"')
        return 0

    if args.cmd == "serve":  # works before config.yaml exists: the dashboard sets it up
        from .server import serve
        print(f"jobhunt dashboard: http://localhost:{args.port}  (Ctrl+C to stop)")
        serve(args.config, port=args.port, open_browser=not args.no_browser)
        return 0

    cfg = config.load(args.config)
    conn = db.connect(cfg["database"])
    ollama = Ollama(cfg["ollama_url"])

    if args.cmd == "fetch":
        rep = pipeline.fetch(conn, cfg)
        print(f"Fetched {rep.fetched}, kept {rep.kept}, new {rep.new}, closed {rep.closed}")
        if rep.skipped_boards:
            print("Skipped:", ", ".join(rep.skipped_boards))
    elif args.cmd == "score":
        n, backend = pipeline.score(conn, cfg, load_resume(cfg["resume"]), rescore_all=args.all, ollama=ollama)
        print(f"Scored {n} jobs ({backend})")
    elif args.cmd == "deep":
        done, problem = pipeline.deep(
            conn, cfg, load_resume(cfg["resume"]), ollama, top_n=args.n,
            on_job=lambda row, s: print(f"{s:>3.0f}  {row['title']} · {row['company']}"),
        )
        print(problem or f"Deep-scored {done} jobs")
    elif args.cmd == "top":
        _print_top(db.top(conn, args.n, newest=args.new))
    elif args.cmd == "show":
        row = db.get(conn, args.id)
        if row is None:
            print("No job with that id.")
            return 1
        _print_job(row)
    elif args.cmd == "resume":
        path = pipeline.resume_json_path(cfg)
        if args.redo and path.exists():
            path.unlink()
        data = pipeline.load_structured_resume(cfg)
        nb = sum(len(e["bullets"]) for s in data["sections"] if s["kind"] == "entries" for e in s["entries"])
        print(f"{path}: {data['name'] or '(no name found)'}, "
              f"{len(data['sections'])} sections ({', '.join(s['title'] for s in data['sections'])}), {nb} bullets")
        print("Open it and fix anything that looks wrong; tailoring starts from this file.")
    elif args.cmd == "tailor":
        if args.no_reword:
            cfg.setdefault("tailor", {})["reword"] = False
        made = pipeline.tailor_job(conn, cfg, args.id, ollama=ollama, pdf=not args.no_pdf)
        res = made["result"]
        print(f"Tailored resume in {made['folder']}")
        print(f"  {len(res.changes)} changes, {len(res.rejected)} rewrites blocked"
              + (f" (reworded by {res.reworded_by})" if res.reworded_by else " (reordered only)"))
        print(f"  gaps (not added): {', '.join(res.gaps) or '-'}")
        print(f"  review: {made['folder']}/changes.md")
        print(f"  pdf: {made['pdf']}" if made["pdf"] else f"  pdf: not made. {made['pdf_problem'] or ''}")
    elif args.cmd == "apply":
        s = pipeline.start_apply(conn, cfg, args.id, ollama=ollama)
        print("Opening the application in a browser...")
        s.ready.wait(120)
        rep = s.report
        if rep is None or rep.error:
            print(f"Couldn't fill it: {rep.error if rep else 'timed out'}")
            return 1
        print(f"Filled {rep.filled} fields. {len(rep.ask)} need you (outlined in the browser):")
        for a in rep.ask:
            print(f"  - {a['label'][:70]}{' (required)' if a['required'] else ''}: {a['reason']}")
        if rep.captcha:
            print("  - There's a CAPTCHA: solve it in the browser.")
        print("\nCheck the form, fix anything, and press Submit in the browser yourself.")
        try:
            input("Then press Enter here so jobhunt can remember your answers... ")
            submitted = input("Did you submit it? [y/N] ").strip().lower().startswith("y")
        except (EOFError, KeyboardInterrupt):
            submitted = False
        pipeline.finish_apply(conn, s, submitted)
        print(f"Remembered {s.report.learned} answers for next time."
              + (" Marked as applied." if submitted else ""))
    elif args.cmd == "auto":
        from . import auto
        rep = auto.run(conn, cfg, ollama=ollama)
        if rep.skipped_reason:
            print(f"Auto mode didn't run: {rep.skipped_reason}.")
        print(f"Sent {len(rep.sent)}, queued {len(rep.queued)} for you.")
        for jid, why in rep.queued:
            print(f"  - {jid}: {why}")
    elif args.cmd == "summary":
        from . import auto
        print(auto.summary_text(auto.summary(conn)))
    elif args.cmd == "run":
        do_deep = not args.no_deep and (cfg.get("deep") or {}).get("enabled", True)
        while True:
            _cycle(cfg, conn, ollama, do_deep)
            if not args.every:
                break
            print(f"         next run in {args.every} min (Ctrl+C to stop)")
            try:
                time.sleep(args.every * 60)
            except KeyboardInterrupt:
                break
        print()
        _print_top(db.top(conn, 20))
    return 0


def run() -> int:
    try:
        return main()
    except (FileNotFoundError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
