from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from jobhunt import db, render
from jobhunt.models import Job
from jobhunt.server import create_app

FIX = Path(__file__).parent / "fixtures"
RESUME = (FIX / "sample_resume.txt").read_text()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "tectonic_path", lambda: None)
    return tmp_path


def make_config(home: Path) -> Path:
    (home / "resume.txt").write_text(RESUME)
    cfg = home / "config.yaml"
    cfg.write_text(yaml.safe_dump({
        "resume": "resume.txt", "database": "jobs.db", "sources": {},
        "profile": {"target_titles": ["data analyst"], "locations": ["TN"], "remote_ok": True},
        "scoring": {"embeddings": "tfidf"}, "deep": {"enabled": False},
        "tailor": {"reword": False}, "ollama_url": "http://127.0.0.1:9",
    }))
    conn = db.connect(home / "jobs.db")
    jobs = [
        Job("greenhouse", "acme", "1", "Data Analyst", "Nashville, TN", "https://x/1", "https://x/1",
            "Requirements:\n- SQL and Tableau\n- Python\n- Snowflake"),
        Job("lever", "globex", "2", "Data Analyst II", "Remote", "https://y/2", "https://y/2/apply",
            "You have: Excel and SQL", remote=True),
    ]
    db.upsert_jobs(conn, jobs)
    db.save_score(conn, jobs[0].id, 82.0, {"semantic": 0.7, "skills": 0.75, "fit": 1.0,
                                           "fit_parts": {"seniority": 1, "years": 1, "location": 1},
                                           "missing_required": ["snowflake"], "semantic_backend": "tfidf"})
    db.save_score(conn, jobs[1].id, 64.0, {})
    conn.commit()
    return cfg


def client(cfg: Path) -> TestClient:
    return TestClient(create_app(cfg, schedule=False))


def test_first_run_goes_to_setup(home):
    c = client(home / "config.yaml")
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"
    r = c.get("/setup")
    assert r.status_code == 200 and "Set up jobhunt" in r.text


def test_setup_saves_config_and_resume(home):
    c = client(home / "config.yaml")
    r = c.post("/setup", data={
        "target_titles": "Data Analyst\nData Scientist", "exclude_titles": "senior",
        "locations": "Nashville, TN", "remote_ok": "on", "level": "entry", "years_experience": "1",
        "src_greenhouse": "acme\n", "src_lever": "", "src_ashby": "",
    }, files={"resume_file": ("my resume.txt", RESUME.encode(), "text/plain")}, follow_redirects=False)
    assert r.status_code == 303
    raw = yaml.safe_load((home / "config.yaml").read_text())
    assert raw["profile"]["target_titles"] == ["Data Analyst", "Data Scientist"]
    assert raw["profile"]["locations"] == ["Nashville", "TN"]
    assert raw["sources"]["greenhouse"] == ["acme"] and raw["sources"]["lever"] == []
    assert raw["resume"] == "resume.txt" and (home / "resume.txt").read_text() == RESUME
    assert raw["auto"]["enabled"] is False


def test_setup_rejects_other_file_types(home):
    c = client(home / "config.yaml")
    r = c.post("/setup", data={"level": "entry"}, files={"resume_file": ("cv.docx", b"x", "application/octet-stream")},
               follow_redirects=False)
    assert "must+be" in r.headers["location"] or "must%20be" in r.headers["location"]


def test_list_filters_and_status(home):
    c = client(make_config(home))
    r = c.get("/")
    assert r.status_code == 200 and "Data Analyst II" in r.text and "missing: snowflake" in r.text
    assert "Data Analyst II" not in c.get("/?min_score=70").text
    assert "Nashville" not in c.get("/?remote=true").text.split("<table>")[-1]
    c.post("/job/lever:globex:2/status", data={"status": "hidden", "back": "/"})
    assert "Data Analyst II" not in c.get("/").text
    assert "Data Analyst II" in c.get("/?status=hidden").text


def test_job_page_tailor_edit_approve(home):
    c = client(make_config(home))
    jid = "greenhouse:acme:1"
    r = c.get(f"/job/{jid}")
    assert r.status_code == 200 and "Tailor my resume" in r.text
    r = c.post(f"/job/{jid}/tailor", data={"reword": "false"}, follow_redirects=False)
    assert r.status_code == 303
    r = c.get(r.headers["location"])
    assert "Review it below" in r.text and "Tectonic" in r.text
    assert "snowflake" in r.text.lower()   # listed as a gap in changes
    # edit one bullet and approve
    conn = db.connect(home / "jobs.db")
    folder = Path(db.application(conn, jid)["folder"])
    r = c.post(f"/job/{jid}/edit", data={"summary": "SQL and Tableau analyst.", "bullet_b2": "Wrote SQL reports",
                                         "approve": "1"}, follow_redirects=False)
    assert r.status_code == 303
    assert db.application(conn, jid)["approved"] == 1
    assert "Wrote SQL reports\n" in (folder / "resume.tex").read_text()
    assert "SQL and Tableau analyst." in (folder / "resume.tex").read_text()
    assert c.get(f"/job/{jid}/file/resume.tex").status_code == 200
    assert c.get(f"/job/{jid}/file/config.yaml").status_code == 404


def test_resume_page_edit_and_bad_json(home):
    c = client(make_config(home))
    r = c.get("/resume")
    assert r.status_code == 200 and "Alex Rivera" in r.text
    r = c.post("/resume", data={"resume_json": "{not json", "action": "save"}, follow_redirects=False)
    assert "valid" in r.headers["location"]
    r = c.post("/resume", data={"resume_json": '{"name": "A", "sections": []}', "action": "save"})
    assert (home / "resume.json").read_text().startswith('{\n  "name": "A"')


def test_status_endpoint(home):
    c = client(make_config(home))
    s = c.get("/status").json()
    assert s["running"] is False and s["last_message"] == "Not run yet."
