import json
from pathlib import Path

import httpx
import pytest

from jobhunt import db, filters, pipeline, scoring, skills
from jobhunt.deep import deep_score
from jobhunt.sources import fetch_all, fetch_ashby, fetch_greenhouse, fetch_lever

FIX = Path(__file__).parent / "fixtures"
RESUME = (FIX / "sample_resume.txt").read_text()

PROFILE = {
    "target_titles": ["software engineer", "data analyst", "data scientist", "data engineer",
                      "machine learning engineer"],
    "exclude_titles": ["staff", "principal", "director", "manager"],
    "locations": ["Chicago", "Illinois", "IL"],
    "remote_ok": True,
    "level": "entry",
    "years_experience": 1,
}


def mock_client():
    routes = {
        "boards-api.greenhouse.io/v1/boards/acme/jobs": "greenhouse_acme.json",
        "api.lever.co/v0/postings/globex": "lever_globex.json",
        "api.ashbyhq.com/posting-api/job-board/initech": "ashby_initech.json",
    }

    def handler(request: httpx.Request):
        key = request.url.host + request.url.path
        if key in routes:
            return httpx.Response(200, json=json.loads((FIX / routes[key]).read_text()))
        return httpx.Response(404, json={"error": "not found"})

    return httpx.Client(transport=httpx.MockTransport(handler))


# ---------- sources ----------

def test_greenhouse_parses_escaped_html():
    jobs = fetch_greenhouse(mock_client(), "acme")
    assert len(jobs) == 4
    j = jobs[0]
    assert j.id == "greenhouse:acme:101"
    assert j.remote is True
    assert "<" not in j.description and "What you'll need" in j.description
    assert "- Python or Java" in j.description


def test_lever_includes_lists_and_dates():
    jobs = fetch_lever(mock_client(), "globex")
    ds = next(j for j in jobs if j.source_id == "bbb-222")
    assert ds.remote and ds.posted_at.startswith("2026-12-02")
    assert "scikit-learn" in ds.description and "Bonus points" in ds.description
    assert ds.apply_url.endswith("/apply")


def test_ashby_skips_unlisted():
    jobs = fetch_ashby(mock_client(), "initech")
    assert [j.source_id for j in jobs] == ["c0ffee-1"]


def test_fetch_all_skips_missing_boards():
    jobs, skipped = fetch_all(
        {"greenhouse": ["acme", "nope"], "lever": ["globex"], "ashby": ["initech"]},
        client=mock_client(),
    )
    assert len(jobs) == 4 + 2 + 1
    assert skipped == ["greenhouse/nope"]


# ---------- filters ----------

def test_filters_titles_and_locations():
    jobs, _ = fetch_all({"greenhouse": ["acme"], "lever": ["globex"], "ashby": ["initech"]}, client=mock_client())
    kept = {j.title for j in jobs if filters.keep(j, PROFILE)}
    assert kept == {"Software Engineer, New Grad", "Data Analyst", "Data Scientist I"}
    # Staff ML (excluded title), Account Exec (not a target), Austin/NYC on-site (location)


# ---------- skills ----------

def test_required_vs_preferred_sections():
    text = "Requirements:\n- Python and SQL\nNice to have:\n- Docker\n- Experience with Kafka is a plus"
    found = skills.job_skills(text)
    assert found["python"] == "required" and found["sql"] == "required"
    assert found["docker"] == "preferred" and found["kafka"] == "preferred"


def test_inline_plus_marks_preferred():
    found = skills.job_skills("Qualifications\n- SQL\nExperience with dbt is a plus.")
    assert found == {"sql": "required", "dbt": "preferred"}


def test_or_lines_become_one_requirement():
    units = dict(skills.requirement_units("Requirements:\n- Tableau or Power BI\n- SQL and Python"))
    assert units[frozenset({"tableau", "power bi"})] == "required"
    assert units[frozenset({"sql"})] == "required" and units[frozenset({"python"})] == "required"
    res = scoring.score_jobs(RESUME, [{"title": "Data Analyst", "location": "", "remote": True,
                                       "description": "Requirements:\n- Tableau or Power BI\n- SQL"}], PROFILE)
    assert res[0].details["skills"] == 1.0  # resume has Tableau, so the Power BI line is met


def test_skill_edges():
    assert "java" not in skills.find_skills("JavaScript only")
    assert "c++" in skills.find_skills("Modern C++ and Rust")
    assert "quantitative analysis" not in skills.find_skills("large quantity of data")


# ---------- scoring helpers ----------

@pytest.mark.parametrize("title,level", [
    ("Software Engineer, New Grad", 1), ("Data Scientist I", 1), ("Software Engineer II", 2),
    ("Senior Data Engineer", 3), ("Staff ML Engineer", 4), ("Software Engineering Intern", 0),
    ("Backend Engineer", None), ("Associate Director, Data", 4),
])
def test_job_level(title, level):
    assert scoring.job_level(title) == level


def test_years_required():
    assert scoring.years_required("You have 3+ years of experience in Python") == 3
    assert scoring.years_required("0-2 years of experience") == 0  # a range counts by its low end
    assert scoring.years_required("2-4 years of professional experience") == 2
    assert scoring.years_required("We were founded 10 years ago") is None
    assert scoring.years_required("10+ years of experience; or 5 years industry") == 5


# ---------- pass 1 end to end ----------

def score_fixture_jobs():
    jobs, _ = fetch_all({"greenhouse": ["acme"], "lever": ["globex"], "ashby": ["initech"]}, client=mock_client())
    rows = [{"title": j.title, "description": j.description, "location": j.location, "remote": j.remote}
            for j in jobs]
    res = scoring.score_jobs(RESUME, rows, PROFILE)
    return {j.title: r for j, r in zip(jobs, res)}


def test_scores_rank_sensibly():
    s = score_fixture_jobs()
    good = [s["Data Analyst"].score, s["Data Scientist I"].score, s["Software Engineer, New Grad"].score]
    bad = [s["Staff Machine Learning Engineer"].score, s["Senior Data Engineer"].score, s["Account Executive"].score]
    assert min(good) > max(bad), {k: v.score for k, v in s.items()}
    for v in s.values():
        assert 0 <= v.score <= 100


def test_score_details_explain_gaps():
    d = score_fixture_jobs()["Senior Data Engineer"].details
    assert "spark" in d["missing_required"] and "airflow" in d["missing_required"]
    assert d["years_required"] == 5 and d["job_level"] == 3


def test_no_known_skills_reweights():
    res = scoring.score_jobs(RESUME, [{"title": "Analyst", "description": "Great culture.", "location": "", "remote": True}], PROFILE)
    assert res[0].details["skills"] is None and 0 <= res[0].score <= 100


# ---------- db + pipeline ----------

def test_pipeline_fetch_score_and_rescore_on_change(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    cfg = {"sources": {"greenhouse": ["acme"], "lever": ["globex"], "ashby": ["initech"]},
           "profile": PROFILE, "scoring": {"embeddings": "tfidf"}, "deep": {}}
    rep = pipeline.fetch(conn, cfg, client=mock_client())
    assert (rep.fetched, rep.kept, rep.new) == (7, 3, 3)
    n, backend = pipeline.score(conn, cfg, RESUME)
    assert (n, backend) == (3, "tfidf")
    assert pipeline.fetch(conn, cfg, client=mock_client()).new == 0
    assert pipeline.score(conn, cfg, RESUME)[0] == 0  # nothing new to score
    conn.execute("UPDATE jobs SET description='old text' WHERE id='greenhouse:acme:103'")
    conn.commit()
    pipeline.fetch(conn, cfg, client=mock_client())  # description differs again -> re-score
    assert pipeline.score(conn, cfg, RESUME)[0] == 1
    top = db.top(conn, 10)
    assert len(top) == 3 and top[0]["score"] >= top[-1]["score"]


def test_closed_jobs_drop_out(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    cfg = {"sources": {"greenhouse": ["acme"]}, "profile": PROFILE, "scoring": {}, "deep": {}}
    pipeline.fetch(conn, cfg, client=mock_client())
    conn.execute("INSERT INTO jobs (id, source, company, title, first_seen, last_seen) VALUES "
                 "('greenhouse:acme:999','greenhouse','acme','Data Analyst','x','x')")
    conn.commit()
    assert pipeline.fetch(conn, cfg, client=mock_client()).closed == 1


def test_empty_board_is_reported_and_its_jobs_close(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    cfg = {"sources": {"greenhouse": ["acme"]}, "profile": PROFILE, "scoring": {}, "deep": {}}
    pipeline.fetch(conn, cfg, client=mock_client())
    open_before = conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1").fetchone()[0]
    assert open_before > 0
    empty = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"jobs": []})))
    rep = pipeline.fetch(conn, cfg, client=empty)
    assert rep.skipped_boards == ["greenhouse/acme (no open jobs)"]
    assert rep.closed == open_before
    # a board that errors (404, timeout) closes nothing
    pipeline.fetch(conn, cfg, client=mock_client())
    gone = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    assert pipeline.fetch(conn, cfg, client=gone).closed == 0


# ---------- pass 2 ----------

class FakeOllama:
    def __init__(self, reply):
        self.reply = reply

    def available(self):
        return True

    def has_model(self, m):
        return True

    def chat_json(self, model, system, user):
        assert "RESUME:" in user and "JOB DESCRIPTION:" in user
        return self.reply


def test_deep_score_counts_only_requirements_the_resume_shows():
    reply = {"score": 75,  # a number from the model is ignored when it lists requirements
             "requirements": [
                 {"need": "SQL", "evidence": "SQL"},
                 {"need": "Python", "evidence": "Python"},
                 {"need": "Kubernetes", "evidence": "Deployed services on Kubernetes clusters"},  # not on the resume
                 {"need": "Spark", "evidence": "N/A"},
                 {"need": "sql", "evidence": "SQL"},  # repeated: counted once
             ],
             "level": "fits", "field": "same", "verdict": "Good", "gaps": ["Spark"]}
    s, d = deep_score(FakeOllama(reply), "m", RESUME, {"title": "Data Analyst", "description": "SQL"})
    assert [r["shown"] for r in d["requirements"]] == [True, True, False, False]
    assert s == round(100 * (0.5 * 0.5 + 0.25 + 0.25), 1)
    s2, _ = deep_score(FakeOllama({**reply, "level": "too senior", "field": "different"}), "m", RESUME,
                       {"title": "Staff Engineer", "description": "Go"})
    assert s2 < s - 40


def test_deep_score_parses_and_clamps():
    s, d = deep_score(FakeOllama({"score": 140, "verdict": "Strong", "strengths": ["SQL"], "gaps": [], "highlight": ["x"]}),
                      "m", RESUME, {"title": "Data Analyst", "description": "SQL"})
    assert s == 100 and d["verdict"] == "Strong"
    with pytest.raises(ValueError):
        deep_score(FakeOllama({"verdict": "no score"}), "m", RESUME, {"title": "t", "description": "d"})


def test_pipeline_deep_only_shortlist(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    cfg = {"sources": {"greenhouse": ["acme"], "lever": ["globex"], "ashby": ["initech"]},
           "profile": PROFILE, "scoring": {}, "deep": {"top_n": 2}}
    pipeline.fetch(conn, cfg, client=mock_client())
    pipeline.score(conn, cfg, RESUME)
    done, problem = pipeline.deep(conn, cfg, RESUME, FakeOllama({"score": 77, "verdict": "ok"}))
    assert (done, problem) == (2, None)
    assert pipeline.deep(conn, cfg, RESUME, FakeOllama({"score": 77}))[0] == 0  # already done


# ---------- Ollama client (mocked HTTP) ----------

def ollama_mock():
    from jobhunt.llm import Ollama

    def handler(request: httpx.Request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "nomic-embed-text:latest"}, {"name": "qwen2.5:7b"}]})
        body = json.loads(request.content)
        if request.url.path == "/api/embed":
            # toy embedding: counts of a few words, so related texts point the same way
            vocab = ["python", "sql", "data", "sales", "kubernetes"]
            return httpx.Response(200, json={"embeddings": [[t.lower().count(w) + 0.01 for w in vocab] for t in body["input"]]})
        if request.url.path == "/api/chat":
            assert body["format"] == "json" and body["options"]["temperature"] == 0
            return httpx.Response(200, json={"message": {"content": '{"score": 81, "verdict": "Good fit"}'}})
        return httpx.Response(404)

    return Ollama(client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_ollama_embeddings_used_when_available():
    o = ollama_mock()
    assert o.available() and o.has_model("nomic-embed-text") and o.has_model("qwen2.5:7b")
    assert not o.has_model("llama3.1:8b")
    m = scoring.pick_matcher({"scoring": {"embeddings": "auto"}}, ["x"], o)
    assert m.name == "ollama"
    sims = m.similarities("python sql data", ["python sql data role", "sales kubernetes"])
    assert sims[0] > sims[1]
    assert scoring.pick_matcher({"scoring": {"embeddings": "tfidf"}}, ["x"], o).name == "tfidf"


def test_ollama_chat_json_through_deep():
    s, d = deep_score(ollama_mock(), "qwen2.5:7b", RESUME, {"title": "Data Analyst", "description": "SQL"})
    assert s == 81 and d["verdict"] == "Good fit"


def test_too_senior_jobs_keep_only_part_of_their_score():
    desc = "Requirements:\n- Python, SQL, statistics\n"
    base = {"description": desc, "location": "", "remote": True}
    res = scoring.score_jobs(RESUME, [{**base, "title": "Data Analyst"},
                                      {**base, "title": "Senior Data Analyst"},
                                      {**base, "title": "Data Analyst", "description": desc + "8+ years of experience"}],
                             {**PROFILE, "level": "entry", "years_experience": 1})
    assert [r.details["reach"] for r in res] == [1.0, 0.6, 0.6]
    assert res[1].score < 0.65 * res[0].score and res[2].score < 0.65 * res[0].score


def test_years_written_as_yoe():
    assert scoring.years_required("PhD or Master's degree w/ 3+ YOE in Computer Science") == 3
    assert scoring.years_required("Join our yoeman team of 5 people") is None
