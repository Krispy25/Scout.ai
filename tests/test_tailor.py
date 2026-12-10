import json
from pathlib import Path

import httpx
import pytest

from jobhunt import db, pipeline, render, tailor
from jobhunt import resume_struct as rs
from jobhunt.llm import Ollama
from jobhunt.resume import _from_tex

FIX = Path(__file__).parent / "fixtures"
RESUME = (FIX / "sample_resume.txt").read_text()

JOB = {
    "title": "Data Analyst",
    "company": "acme",
    "location": "Remote",
    "remote": True,
    "description": (
        "Requirements:\n- SQL and Tableau or Power BI\n- Python for data analysis\n"
        "- Experience with Snowflake\nNice to have:\n- dbt is a plus\n"
        "You'll build dashboards and SQL reports for the operations team."
    ),
}


# ---------- parsing ----------

def test_parse_sections_and_bullets():
    r = rs.parse(RESUME)
    assert r["name"] == "Alex Rivera"
    assert r["contact"][0].startswith("Chicago, IL")
    titles = [s["title"] for s in r["sections"]]
    assert titles == ["Education", "Experience", "Projects", "Skills"]
    exp = r["sections"][1]
    assert [e["heading"].split(" - ")[0] for e in exp["entries"]] == [
        "Software Development Engineer", "Research Assistant"]
    assert len(rs.bullets(r)) == 6
    skills = r["sections"][3]["items"]
    assert "PyTorch" in skills and "machine learning" in skills


def test_parse_keeps_every_content_line():
    text = rs.to_text(rs.parse(RESUME)).lower()
    for line in RESUME.splitlines():
        for word in line.replace("-", " ").split():
            assert word.strip(",()").lower() in text


def test_parse_summary_and_labelled_skills():
    r = rs.parse("Sam Lee\nsam@x.com\n\nSummary\nBuilds data tools.\n\nTechnical Skills\n"
                 "Languages: Python, Go\nTools: Docker | Git\n")
    assert r["summary"] == "Builds data tools."
    assert r["sections"][0]["items"] == ["Python", "Go", "Docker", "Git"]


def test_tex_bullets_survive_text_extraction():
    tex = r"""\documentclass{article}\begin{document}
\section{Experience}
\textbf{Analyst} \hfill 2025
\begin{itemize}\item Wrote \textbf{SQL} reports \item Built dashboards\end{itemize}
\resumeItem{Automated a weekly job with Python}
\end{document}"""
    r = rs.parse("Name\n" + _from_tex(tex))
    texts = list(rs.bullets(r).values())
    assert texts == ["Wrote SQL reports", "Built dashboards", "Automated a weekly job with Python"]


# ---------- reordering ----------

def test_reorder_puts_relevant_first_and_keeps_roles_in_order():
    r = rs.parse(RESUME)
    out, changes = tailor.reorder(r, JOB)
    exp = out["sections"][1]
    assert exp["entries"][0]["heading"].startswith("Software Development Engineer")
    assert "Tableau" in exp["entries"][0]["bullets"][0]["text"]
    skills = out["sections"][3]["items"]
    assert {"Python", "SQL", "Tableau"} == set(skills[:3])
    assert set(skills) == set(r["sections"][3]["items"])  # nothing added or lost
    assert any(c.where == "skills order" for c in changes)


# ---------- no-invention checks ----------

@pytest.mark.parametrize("rewrite,ok", [
    ("Delivered SQL reports and Tableau dashboards for operations", True),
    ("Wrote SQL reports and Power BI dashboards", False),              # new skill
    ("Wrote SQL reports used by 40 people on the operations team", False),  # new number
    ("Wrote SQL " * 30, False),                                         # too long
    ("", False),
])
def test_check_rewrite(rewrite, ok):
    have = {"sql", "tableau", "python"}
    original = "Wrote SQL reports and Tableau dashboards used by the operations team"
    assert (tailor.check_rewrite(original, rewrite, have) is None) == ok


def test_gaps_listed_never_added():
    res = tailor.tailor(rs.parse(RESUME), JOB)
    assert any(g.startswith("snowflake") for g in res.gaps)
    assert "snowflake" not in rs.to_text(res.resume).lower()
    assert res.reworded_by is None


# ---------- rewording with a mocked model ----------

def fake_ollama(reply: dict):
    def handler(request: httpx.Request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})
        if request.url.path == "/api/chat":
            return httpx.Response(200, json={"message": {"content": json.dumps(reply)}})
        return httpx.Response(404)
    return Ollama("http://x", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_reword_accepts_safe_and_blocks_invented():
    r = rs.parse(RESUME)
    ids = rs.bullets(r)
    tableau_id = next(k for k, v in ids.items() if "Tableau" in v)
    api_id = next(k for k, v in ids.items() if "REST APIs" in v)
    reply = {
        "summary": "Data-minded engineer who builds SQL reports, Tableau dashboards and Python tools.",
        "bullets": {
            tableau_id: "Built SQL reports and Tableau dashboards for the operations team",
            api_id: "Built Snowflake pipelines serving 2 million rows",   # invented
            "b999": "ghost bullet",
        },
    }
    res = tailor.tailor(r, JOB, ollama=fake_ollama(reply), model="qwen2.5:7b")
    assert res.reworded_by == "qwen2.5:7b"
    new = rs.bullets(res.resume)
    assert new[tableau_id].startswith("Built SQL reports")
    assert new[api_id] == ids[api_id]   # kept original
    assert any(c.where == f"bullet {api_id}" and "snowflake" in c.why for c in res.rejected)
    assert res.resume["summary"].startswith("Data-minded")
    md = tailor.changes_markdown(res, JOB)
    assert "blocked" in md and "Snowflake" in md


def test_model_failure_still_reorders():
    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})
        return httpx.Response(200, json={"message": {"content": "not json"}})
    o = Ollama("http://x", client=httpx.Client(transport=httpx.MockTransport(handler)))
    res = tailor.tailor(rs.parse(RESUME), JOB, ollama=o, model="qwen2.5:7b")
    assert res.reworded_by is None and res.changes


# ---------- rendering ----------

def test_tex_escaping_and_render():
    r = rs.parse(RESUME)
    r["sections"][1]["entries"][0]["bullets"][0]["text"] = "Cut costs 50% & sped up C# jobs_1 by $5"
    tex = render.to_tex(r)
    assert r"Cut costs 50\% \& sped up C\# jobs\_1 by \$5" in tex
    assert tex.count(r"\begin{itemize}") == tex.count(r"\end{itemize}")
    assert r"\section*{Experience}" in tex and "Alex Rivera" in tex


def test_patch_user_tex_keeps_template():
    src = ("\\begin{itemize}\n  \\item Wrote \\textbf{SQL} reports\n"
           "  \\resumeItem{Built dashboards}\n  \\item Untouched line\n\\end{itemize}\n")
    out, missing = render.patch_user_tex(src, {
        "Wrote SQL reports": "Wrote SQL reports & dashboards",
        "Built dashboards": "Built Tableau dashboards",
        "Not in file": "x",
    })
    assert "\\item Wrote SQL reports \\& dashboards\n" in out
    assert "\\resumeItem{Built Tableau dashboards}\n" in out
    assert "\\item Untouched line" in out and "\\begin{itemize}" in out
    assert missing == ["Not in file"]


# ---------- end to end ----------

def test_tailor_job_writes_files(tmp_path, monkeypatch):
    (tmp_path / "resume.txt").write_text(RESUME)
    cfg = {"resume": str(tmp_path / "resume.txt"), "database": str(tmp_path / "jobs.db"),
           "output": str(tmp_path / "applications"), "profile": {}, "tailor": {"reword": False}}
    conn = db.connect(cfg["database"])
    from jobhunt.models import Job
    db.upsert_jobs(conn, [Job("greenhouse", "acme", "1", JOB["title"], "Remote", "https://x/1",
                              "https://x/1", JOB["description"])])
    monkeypatch.setattr(render, "tectonic_path", lambda: None)
    made = pipeline.tailor_job(conn, cfg, "greenhouse:acme:1")
    folder = Path(made["folder"])
    assert folder.name == "acme-data-analyst"
    assert (folder / "resume.tex").exists() and (folder / "changes.md").exists()
    assert (tmp_path / "resume.json").exists()   # parsed once, kept for editing
    assert made["pdf"] is None and "tectonic" in made["pdf_problem"].lower()
    assert db.application(conn, "greenhouse:acme:1")["state"] == "tailored"


def test_pdf_wrapped_bullets_are_joined():
    text = """Jordan Smith
jordan@example.com
Experience
Data Intern - Example Co Jan. 2025 - May 2025
Chicago, IL
• Cleaned and joined three sales datasets with pandas and SQL to find which regions were underperforming each
quarter, and shared the findings with the sales team
• Built a weekly dashboard
Analyst - Other Co Jun. 2025 - Present
• Wrote reports
Education
State University
• Relevant Coursework: Statistics, Machine Learning, Data Analytics, Data Modeling, Regression, Visualization,
Python
"""
    r = rs.parse(text)
    exp = r["sections"][0]
    assert [e["heading"].split(" - ")[0] for e in exp["entries"]] == ["Data Intern", "Analyst"]
    assert exp["entries"][0]["heading"].endswith("| Chicago, IL")
    first = exp["entries"][0]["bullets"][0]["text"]
    assert first.endswith("each quarter, and shared the findings with the sales team")
    assert len(exp["entries"][0]["bullets"]) == 2
    assert r["sections"][1]["lines"][-1].endswith("Visualization, Python")
