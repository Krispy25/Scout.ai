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
        "profile": {"target_titles": ["data analyst"], "locations": ["IL"], "remote_ok": True},
        "scoring": {"embeddings": "tfidf"}, "deep": {"enabled": False},
        "tailor": {"reword": False}, "ollama_url": "http://127.0.0.1:9",
    }))
    conn = db.connect(home / "jobs.db")
    jobs = [
        Job("greenhouse", "acme", "1", "Data Analyst", "Chicago, IL", "https://x/1", "https://x/1",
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
    assert r.status_code == 200 and "Set up <em>Scout</em>" in r.text


def test_setup_saves_config_and_resume(home):
    c = client(home / "config.yaml")
    r = c.post("/setup", data={
        "target_titles": "Data Analyst\nData Scientist", "exclude_titles": "senior",
        "locations": "Chicago, IL", "remote_ok": "on", "level": "entry", "years_experience": "1",
        "src_greenhouse": "acme\n", "src_lever": "", "src_ashby": "", "auto_mode": "off",
    }, files={"resume_file": ("my resume.txt", RESUME.encode(), "text/plain")}, follow_redirects=False)
    assert r.status_code == 303
    raw = yaml.safe_load((home / "config.yaml").read_text())
    assert raw["profile"]["target_titles"] == ["Data Analyst", "Data Scientist"]
    assert raw["profile"]["locations"] == ["Chicago", "IL"]
    assert raw["sources"]["greenhouse"] == ["acme"] and raw["sources"]["lever"] == []
    assert raw["resume"] == "resumes/my resume.txt" and (home / "resumes" / "my resume.txt").read_text() == RESUME
    assert raw["auto"]["enabled"] is False and raw["auto"]["mode"] == "off"


def test_setup_rejects_other_file_types(home):
    c = client(home / "config.yaml")
    r = c.post("/setup", data={"level": "entry"}, files={"resume_file": ("cv.docx", b"x", "application/octet-stream")},
               follow_redirects=False)
    assert "must+be" in r.headers["location"] or "must%20be" in r.headers["location"]


def test_list_filters_and_status(home):
    c = client(make_config(home))
    r = c.get("/")
    assert r.status_code == 200 and "Data Analyst II" in r.text and "no snowflake" in r.text
    assert "Data Analyst II" not in c.get("/?min_score=70").text
    remote_page = c.get("/?remote=true").text
    assert "Data Analyst II" in remote_page and 'href="/job/greenhouse:acme:1"' not in remote_page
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


def test_search_matches_every_word_anywhere(home):
    c = client(make_config(home))
    r = c.get("/", params={"q": "analyst tableau"})  # "tableau" is only in the description
    assert "acme" in r.text.lower() and "globex" not in r.text.lower()
    r = c.get("/", params={"q": "data remote"})
    assert "globex" in r.text.lower() and "acme" not in r.text.lower()
    r = c.get("/", params={"q": '"data analyst ii"'})
    assert "globex" in r.text.lower() and "acme" not in r.text.lower()
    assert 'id="results"' in r.text  # the list the page swaps in place


def test_search_offers_to_look_for_new_titles(home):
    cfg = make_config(home)
    c = client(cfg)
    r = c.get("/", params={"q": "marketing"})
    assert "Look for “marketing” jobs" in r.text
    assert "Look for “" not in c.get("/", params={"q": "data analyst"}).text  # already a title
    assert "Look for “" not in c.get("/", params={"q": "analyst sql"}).text  # a skill search, not a new title
    r = c.post("/titles/add", data={"title": "marketing"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/?q=marketing")
    raw = yaml.safe_load(cfg.read_text())
    assert raw["profile"]["target_titles"] == ["data analyst", "marketing"]
    c.post("/titles/add", data={"title": "Marketing"})
    assert yaml.safe_load(cfg.read_text())["profile"]["target_titles"] == ["data analyst", "marketing"]


def test_resume_versions_upload_switch_remove(home):
    cfg = make_config(home)
    c = client(cfg)
    r = c.get("/resume")
    assert "Add a resume" in r.text and "resume.txt" in r.text and "In use" in r.text
    # an edit to the first version's resume.json survives switching away and back
    c.get("/resume")
    data = __import__("json").loads((home / "resume.json").read_text())
    data["name"] = "Edited Name"
    (home / "resume.json").write_text(__import__("json").dumps(data))

    new = RESUME.replace("Python", "Rust")
    r = c.post("/resume/upload", files={"resume_file": ("Resume v2!.txt", new.encode(), "text/plain")},
               follow_redirects=False)
    assert r.status_code == 303 and "switched" in r.headers["location"]
    raw = yaml.safe_load(cfg.read_text())
    assert raw["resume"] == "resumes/Resume v2.txt"
    assert (home / "resumes" / "Resume v2.txt").read_text() == new
    assert not (home / "resume.json").exists()  # rebuilt from the new file

    r = c.get("/resume")
    assert "Resume v2.txt" in r.text and "Use this one" in r.text

    assert "resume.txt" in r.text  # the setup one was kept in the list
    c.post("/resume/use", data={"path": "resumes/resume.txt"})
    assert yaml.safe_load(cfg.read_text())["resume"] == "resumes/resume.txt"
    assert "Edited Name" in (home / "resume.json").read_text()

    # can't remove the one in use, or anything outside the folder
    r = c.post("/resume/remove", data={"path": "resumes/resume.txt"}, follow_redirects=False)
    assert (home / "resumes" / "resume.txt").exists()
    r = c.post("/resume/use", data={"path": "../etc/passwd"}, follow_redirects=False)
    assert "No+such" in r.headers["location"] or "No%20such" in r.headers["location"]
    c.post("/resume/remove", data={"path": "resumes/Resume v2.txt"})
    assert not (home / "resumes" / "Resume v2.txt").exists()
    assert (home / "resumes" / ".removed" / "Resume v2.txt").exists()


def test_resume_upload_rejects_bad_files(home):
    cfg = make_config(home)
    c = client(cfg)
    r = c.post("/resume/upload", files={"resume_file": ("cv.docx", b"x", "application/octet-stream")},
               data={"back": "/"}, follow_redirects=False)
    assert r.headers["location"].startswith("/?msg=") and yaml.safe_load(cfg.read_text())["resume"] == "resume.txt"


def test_board_columns(home):
    cfg = make_config(home)
    c = client(cfg)
    conn = db.connect(home / "jobs.db")
    jid = conn.execute("SELECT id FROM jobs WHERE company='globex'").fetchone()[0]
    db.set_status(conn, jid, "saved")
    r = c.get("/")
    assert 'class="board"' in r.text
    new_col = r.text.split('aria-label="New"')[1].split('aria-label="Saved"')[0]
    saved_col = r.text.split('aria-label="Saved"')[1].split('aria-label="Tailored"')[0]
    assert "Acme" in new_col and "Globex" not in new_col
    assert "Globex" in saved_col
    r = c.get("/", params={"status": "saved"})  # a status shows a plain grid
    assert 'class="board"' not in r.text and "Globex" in r.text and "Acme" not in r.text


def test_logo_files_are_served(home):
    client = TestClient(create_app(make_config(home), schedule=False))
    assert client.get("/favicon.ico").status_code == 200
    page = client.get("/").text
    for f in ("favicon.svg", "favicon-32.png", "apple-touch-icon.png"):
        assert f in page and client.get(f"/static/{f}").status_code == 200
    assert page.count('class="lg-cloth"') >= 3  # header, Ask Scout button and chat head


def test_long_lists_page_through_every_job(home):
    cfg = make_config(home)
    conn = db.connect(home / "jobs.db")
    many = [Job("lever", "initech", str(n), f"Data Analyst {n}", "Remote", f"https://z/{n}", f"https://z/{n}",
                "SQL", remote=True) for n in range(250)]
    db.upsert_jobs(conn, many)
    for n, j in enumerate(many):
        db.save_score(conn, j.id, 50.0 - n / 10, {})
    conn.commit()
    app = client(cfg)
    r = app.get("/?status=new")
    assert "Showing 1–100 of 252" in r.text and "Page 1 of 3" in r.text and "Next 100" in r.text
    assert r.text.count('href="/job/') >= 100
    r = app.get("/?status=new&page=3")
    assert "Showing 201–252 of 252" in r.text and "Previous 100" in r.text and "Next" not in r.text
    assert "Data Analyst 249" in r.text                       # the lowest score is reachable
    r = app.get("/?status=new&q=analyst&remote=true&page=2")
    assert "Showing 101–200 of 251" in r.text and "q=analyst" in r.text and "page=3" in r.text
    assert "Showing all 1" in app.get("/?status=new&q=chicago").text
    # the board counts every new job, not just the first 2000 or 100
    assert "All 252 new" in app.get("/").text
    # pages never overlap or skip a job
    ids = [r["id"] for p in range(3) for r in db.search(conn, status="new", limit=100, offset=p * 100)]
    assert len(ids) == len(set(ids)) == db.search_count(conn, status="new") == 252
