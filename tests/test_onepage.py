"""Tailored resumes stay at one page (onepage.py). LaTeX is faked; every person is made up."""

import json
from pathlib import Path

from jobhunt import db, onepage, pipeline, render
from jobhunt import resume_struct as rs
from jobhunt.models import Job

JOB = {"title": "Data Analyst", "company": "acme",
       "description": "Requirements: SQL, Tableau and Python. Build dashboards for the sales team."}


def long_resume(roles=4, per_role=7) -> str:
    lines = ["ALEX RIVERA", "Chicago, IL | alex.rivera@mail.test", "", "SUMMARY",
             "Data analyst who builds SQL reports and Tableau dashboards for sales and operations teams.", "",
             "EXPERIENCE"]
    for r in range(roles):
        lines.append(f"Analyst {r} - Made Up Company {r} (20{10 + r} - 20{11 + r})")
        lines.append(f"- Built Tableau dashboards in SQL for the sales team, role {r}")
        for b in range(per_role - 1):
            lines.append(f"- Organized the office holiday party and ordered supplies for event number {r}{b}, "
                         "coordinating with vendors, catering and the building manager every single time")
        lines.append("")
    lines += ["EDUCATION", "B.S. Statistics - State University, May 2010", "",
              "SKILLS", "Python, SQL, Tableau, Excel"]
    return "\n".join(lines)


def bullets(resume):
    return [b for s in resume["sections"] for e in s.get("entries") or [] for b in e.get("bullets") or []]


def roles(resume):
    return [e for s in resume["sections"] if s.get("kind") == "entries" for e in s["entries"] if e.get("bullets")]


def test_cut_order_keeps_each_roles_first_bullet_and_cuts_unrelated_first():
    r = rs.parse(long_resume())
    order = onepage.cut_order(r, JOB)
    firsts = {e["bullets"][0]["id"] for e in roles(r)}
    assert not firsts & set(order)
    assert len(order) == len(bullets(r)) - len(firsts)
    r2 = rs.parse(long_resume(roles=1, per_role=3).replace(
        "- Organized the office holiday party and ordered supplies for event number 00",
        "- Wrote Python and SQL reports for the sales team, event 00"))
    order2 = onepage.cut_order(r2, JOB)
    texts = {b["id"]: b["text"] for b in bullets(r2)}
    assert "holiday party" in texts[order2[0]]          # the unrelated bullet goes before the SQL one


def test_fit_cuts_the_fewest_bullets_with_few_builds():
    r = rs.parse(long_resume())
    total = len(bullets(r))
    builds = []

    def measure(res):          # pretend 14 bullets fill a page
        builds.append(1)
        return 1 if len(bullets(res)) <= 14 else 2
    fitted, cuts, pages = onepage.fit(r, JOB, 1, measure)
    assert pages == 1 and len(bullets(fitted)) == 14 and len(cuts) == total - 14
    assert len(builds) <= 8                                     # a binary search, not one build per bullet
    assert len(roles(fitted)) == len(roles(r))                  # no role lost
    assert fitted["summary"] and all("Built Tableau" in e["bullets"][0]["text"] for e in roles(fitted))
    assert all("holiday party" in c["text"] for c in cuts)
    assert bullets(r) and len(bullets(r)) == total               # the input isn't changed


def test_fit_leaves_a_short_resume_alone_and_obeys_no_limit():
    r = rs.parse(long_resume(roles=2, per_role=2))
    assert onepage.fit(r, JOB, 1, lambda res: 1) == (r, [], 1)
    assert onepage.fit(r, JOB, 1, None)[1] == []                # estimate says it fits
    big = rs.parse(long_resume())
    assert onepage.fit(big, JOB, 0, lambda res: 3) == (big, [], None)
    assert onepage.settings({}) == 1 and onepage.settings({"tailor": {"max_pages": 0}}) == 0
    assert onepage.settings({"tailor": {"max_pages": "x"}}) == 1


def test_fit_drops_the_summary_only_as_a_last_resort():
    r = rs.parse(long_resume())

    def measure(res):          # fits only with no extra bullets and no summary
        return 1 if len(bullets(res)) <= len(roles(r)) and not res.get("summary") else 2
    fitted, cuts, pages = onepage.fit(r, JOB, 1, measure)
    assert pages == 1 and not fitted["summary"] and cuts[-1]["where"] == "summary"
    fitted, cuts, pages = onepage.fit(r, JOB, 1, measure, allow_summary=False)   # your own .tex
    assert pages == 2 and fitted["summary"] and all(c["where"] != "summary" for c in cuts)


def test_estimate_without_latex_trims_a_long_resume():
    r = rs.parse(long_resume(roles=5, per_role=8))
    assert onepage.estimate_lines(r) > onepage.LINES_PER_PAGE
    fitted, cuts, pages = onepage.fit(r, JOB, 1, None)
    assert pages is None and cuts and onepage.estimate_lines(fitted) <= onepage.LINES_PER_PAGE
    assert len(roles(fitted)) == 5


def test_own_tex_template_drops_whole_bullet_lines_only():
    src = ("\\begin{itemize}\n  \\item Built Tableau dashboards\n  \\item Planned the party\n\\end{itemize}\n"
           "\\resumeItem{Wrote \\textbf{SQL} reports}\n\\resumeItem{Ordered supplies}\n"
           "\\resumeSubheading{X}{Y} \\resumeItem{Kept inline}\n")
    out, missing = render.patch_user_tex(src, {}, drop={"Planned the party", "Ordered supplies", "Kept inline"})
    assert "Planned the party" not in out and "Ordered supplies" not in out
    assert "Built Tableau dashboards" in out and "\\resumeItem{Wrote \\textbf{SQL} reports}" in out
    assert "Kept inline" in out                                   # shares a line with other code: left alone
    assert out.count("{") == out.count("}") and missing == []


def setup_job(tmp_path, text):
    (tmp_path / "resume.txt").write_text(text)
    cfg = {"resume": str(tmp_path / "resume.txt"), "database": str(tmp_path / "jobs.db"),
           "output": str(tmp_path / "applications"), "profile": {}, "tailor": {"reword": False},
           "cover_letter": {"enabled": False}}
    conn = db.connect(cfg["database"])
    db.upsert_jobs(conn, [Job("greenhouse", "acme", "1", JOB["title"], "Remote", "https://x/1",
                              "https://x/1", JOB["description"])])
    return cfg, conn


def fake_latex(monkeypatch, per_page=14):
    """Tectonic stand-in: a 'PDF' whose page count follows the number of bullets."""
    monkeypatch.setattr(render, "tectonic_path", lambda: "/usr/bin/tectonic")

    def compile_pdf(tex_path, timeout=180):
        tex_path = Path(tex_path)
        n = tex_path.read_text().count("\\item ")
        pdf = tex_path.with_suffix(".pdf")
        pdf.write_text(str(1 + (n - 1) // per_page if n else 1))
        return pdf
    monkeypatch.setattr(render, "compile_pdf", compile_pdf)
    monkeypatch.setattr(onepage, "page_count", lambda p: int(Path(p).read_text()))


def test_tailor_job_keeps_the_pdf_to_one_page(tmp_path, monkeypatch):
    cfg, conn = setup_job(tmp_path, long_resume())
    fake_latex(monkeypatch)
    made = pipeline.tailor_job(conn, cfg, "greenhouse:acme:1")
    folder = Path(made["folder"])
    assert made["pages"] == 1 and made["pdf_problem"] is None and len(made["cut_to_fit"]) == 28 - 14
    assert (folder / "resume.tex").read_text().count("\\item ") == 14
    data = json.loads((folder / "resume.json").read_text())
    assert len(bullets(data)) == 14
    changes = (folder / "changes.md").read_text()
    assert "## Left out to fit one page" in changes and "holiday party" in changes
    assert json.loads((folder / "meta.json").read_text())["cut_to_fit"] == 14
    assert not (folder / ".fit").exists()
    assert "holiday party" in (tmp_path / "resume.txt").read_text()       # your original is untouched


def test_tailor_job_says_so_when_it_cannot_fit(tmp_path, monkeypatch):
    cfg, conn = setup_job(tmp_path, long_resume())
    fake_latex(monkeypatch, per_page=2)       # even one bullet per role is too long
    made = pipeline.tailor_job(conn, cfg, "greenhouse:acme:1")
    assert made["pages"] == 2 and "still 2 pages" in made["pdf_problem"]


def test_tailor_job_without_latex_and_with_no_limit(tmp_path, monkeypatch):
    cfg, conn = setup_job(tmp_path, long_resume(roles=5, per_role=8))
    monkeypatch.setattr(render, "tectonic_path", lambda: None)
    made = pipeline.tailor_job(conn, cfg, "greenhouse:acme:1")
    assert made["cut_to_fit"] and made["pdf"] is None
    cfg["tailor"]["max_pages"] = 0
    made = pipeline.tailor_job(conn, cfg, "greenhouse:acme:1")
    assert made["cut_to_fit"] == [] and len(bullets(made["result"].resume)) == 40


def test_editing_a_tailored_resume_warns_past_one_page(tmp_path, monkeypatch):
    import yaml
    from fastapi.testclient import TestClient
    from jobhunt.server import create_app
    text = long_resume()
    (tmp_path / "resume.txt").write_text(text)
    cfgp = tmp_path / "config.yaml"
    cfgp.write_text(yaml.safe_dump({"resume": "resume.txt", "database": "jobs.db", "sources": {},
                                    "profile": {"target_titles": ["data analyst"]}, "deep": {"enabled": False},
                                    "tailor": {"reword": False}, "cover_letter": {"enabled": False},
                                    "ollama_url": "http://127.0.0.1:9"}))
    conn = db.connect(tmp_path / "jobs.db")
    db.upsert_jobs(conn, [Job("greenhouse", "acme", "1", JOB["title"], "Remote", "https://x/1",
                              "https://x/1", JOB["description"])])
    db.save_score(conn, "greenhouse:acme:1", 80.0, {"semantic": 0.6})
    conn.commit()
    fake_latex(monkeypatch, per_page=14)
    app = TestClient(create_app(cfgp, schedule=False))
    r = app.post("/job/greenhouse:acme:1/tailor", data={}, follow_redirects=False)
    assert "kept to one page" in r.headers["location"].replace("%20", " ")
    fake_latex(monkeypatch, per_page=5)       # the user's edits made it longer
    r = app.post("/job/greenhouse:acme:1/edit", data={"summary": "Longer now."}, follow_redirects=False)
    assert "pages" in r.headers["location"] and "Shorten" in r.headers["location"].replace("%20", " ")
