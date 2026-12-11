import sys
import types

import httpx

from jobhunt import db, pipeline
from jobhunt.models import Job
from jobhunt.sources import _searches, dedupe, dedupe_key, fetch_adzuna, fetch_all, fetch_jobspy, fetch_usajobs

PROFILE = {"target_titles": ["data analyst"], "locations": ["Chicago", "IL"], "remote_ok": True,
           "exclude_titles": ["senior"]}

ADZUNA = {"results": [
    {"id": "4001", "title": "<strong>Data Analyst</strong>", "description": "SQL, Tableau and Python for reporting…",
     "redirect_url": "https://www.adzuna.com/land/ad/4001", "created": "2026-12-08T10:00:00Z",
     "location": {"display_name": "Chicago, Cook County"}, "company": {"display_name": "Acme Inc."},
     "salary_min": 60000, "salary_max": 75000},
    {"id": "4002", "title": "Senior Data Analyst", "description": "Lead analytics",
     "redirect_url": "https://www.adzuna.com/land/ad/4002", "created": "2026-12-08T10:00:00Z",
     "location": {"display_name": "Chicago"}, "company": {"display_name": "Globex"}},
]}

USAJOBS = {"SearchResult": {"SearchResultItems": [
    {"MatchedObjectId": "8123", "MatchedObjectDescriptor": {
        "PositionID": "VA-26-1", "PositionTitle": "Data Analyst", "PositionURI": "https://www.usajobs.gov/job/8123",
        "ApplyURI": ["https://www.usajobs.gov/job/8123/apply"], "PositionLocationDisplay": "Chicago, Illinois",
        "OrganizationName": "Veterans Health Administration", "QualificationSummary": "One year of specialized experience",
        "PublicationStartDate": "2026-12-01T00:00:00", "ApplicationCloseDate": "2027-01-15T23:59:59.9970",
        "PositionRemuneration": [{"MinimumRange": "86962.0", "MaximumRange": "113047.0", "RateIntervalCode": "PA",
                                  "Description": "Per Year"}],
        "UserArea": {"Details": {"JobSummary": "Analyze patient data with SQL.", "MajorDuties": ["Build reports", "Clean data"]}}}},
]}}


def client(seen: list | None = None):
    def handler(request: httpx.Request):
        if seen is not None:
            seen.append(request)
        if request.url.host == "api.adzuna.com":
            return httpx.Response(200, json=ADZUNA)
        if request.url.host == "data.usajobs.gov":
            assert request.headers["Authorization-Key"] == "k" and request.headers["User-Agent"] == "me@example.com"
            return httpx.Response(200, json=USAJOBS)
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json={"jobs": [{"id": 9, "title": "Data Analyst", "location": {"name": "Chicago, IL"},
                                                       "absolute_url": "https://boards.greenhouse.io/acme/jobs/9",
                                                       "content": "&lt;p&gt;Full posting: SQL&lt;/p&gt;"}]})
        return httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_searches_are_few():
    assert _searches(PROFILE, {}) == [("data analyst", "Chicago"), ("data analyst", "")]
    assert _searches({**PROFILE, "remote_ok": False}, {}) == [("data analyst", "Chicago")]


def test_adzuna_parses_and_sends_params():
    seen = []
    jobs = fetch_adzuna(client(seen), {"app_id": "a", "app_key": "b"}, PROFILE)
    j = next(x for x in jobs if x.source_id == "4001")
    assert j.title == "Data Analyst" and j.company == "Acme Inc." and j.extra["snippet"]
    assert j.id == "adzuna:acme-inc:4001"
    q = seen[0].url.params
    assert q["what_phrase"] == "data analyst" and q["where"] == "Chicago" and q["app_id"] == "a"


def test_usajobs_parses():
    jobs = fetch_usajobs(client(), {"api_key": "k", "email": "me@example.com"}, PROFILE)
    j = jobs[0]
    assert j.apply_url.endswith("/apply") and j.company == "Veterans Health Administration"
    assert "- Build reports" in j.description and "specialized experience" in j.description
    assert "Pay: $86,962 - $113,047 Per Year" in j.description and "Closes: 2027-01-15" in j.description


def test_search_sources_without_keys_are_skipped_quietly(monkeypatch):
    for k in ("ADZUNA_APP_ID", "ADZUNA_APP_KEY", "USAJOBS_API_KEY", "USAJOBS_EMAIL"):
        monkeypatch.delenv(k, raising=False)
    seen = []
    jobs, skipped = fetch_all({"adzuna": {}, "usajobs": {}, "jobspy": {"enabled": False}}, client(seen), PROFILE)
    assert jobs == [] and skipped == [] and seen == []


def test_jobspy_off_by_default_and_needs_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "jobspy", None)  # not installed
    jobs, skipped = fetch_all({"jobspy": {}}, client(), PROFILE)
    assert jobs == [] and skipped == []
    jobs, skipped = fetch_all({"jobspy": {"enabled": True}}, client(), PROFILE)
    assert skipped == ["jobspy"]


def test_jobspy_rows_become_manual_apply_jobs(monkeypatch):
    class DF:
        def to_dict(self, orient):
            return [{"id": "in-1", "site": "indeed", "title": "Data Analyst", "company": "Initech",
                     "location": "Chicago, IL", "job_url": "https://indeed.com/1", "job_url_direct": float("nan"),
                     "description": "SQL", "date_posted": "2026-12-09", "is_remote": False}]
    fake = types.ModuleType("jobspy")
    fake.scrape_jobs = lambda **kw: DF()
    monkeypatch.setitem(sys.modules, "jobspy", fake)
    jobs = fetch_jobspy(None, {"enabled": True}, PROFILE)
    assert jobs[0].extra["manual_apply"] and jobs[0].apply_url == "https://indeed.com/1"


def test_dedupe_prefers_company_board():
    board = Job("greenhouse", "acme", "9", "Data Analyst", "Chicago, IL", "https://gh/9", "https://gh/9", "full")
    adz = Job("adzuna", "Acme Inc.", "4001", "Data Analyst", "Chicago, Cook County", "https://adz", "https://adz", "snip")
    spy = Job("jobspy", "ACME", "in-1", "Data Analyst (Remote OK)", "Chicago", "https://indeed", "https://indeed", "x")
    other = Job("adzuna", "Acme Inc.", "4003", "Data Engineer", "Chicago", "u", "u", "x")
    assert dedupe_key(board) == dedupe_key(adz) == dedupe_key(spy)
    out = dedupe([adz, spy, board, other])
    assert {j.id for j in out} == {board.id, other.id}
    assert {x["source"] for x in board.extra["also_on"]} == {"adzuna", "jobspy"}


def test_pipeline_mixes_sources_and_keeps_search_jobs_open(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    cfg = {"sources": {"greenhouse": ["acme"], "adzuna": {"app_id": "a", "app_key": "b"},
                       "usajobs": {"api_key": "k", "email": "me@example.com"}},
           "profile": PROFILE, "scoring": {"embeddings": "tfidf"}, "deep": {}}
    rep = pipeline.fetch(conn, cfg, client=client())
    ids = {r["id"] for r in db.active(conn)}
    # Acme's Adzuna copy folds into the Greenhouse job; Globex's senior role is filtered out
    assert ids == {"greenhouse:acme:9", "usajobs:veterans-health-administration:8123"}
    assert rep.closed == 0
    # a search that doesn't return a job this time doesn't close it
    cfg["sources"] = {"usajobs": {"api_key": "k", "email": "me@example.com"}}
    USAJOBS_backup = USAJOBS["SearchResult"]["SearchResultItems"]
    USAJOBS["SearchResult"]["SearchResultItems"] = []
    try:
        pipeline.fetch(conn, cfg, client=client())
    finally:
        USAJOBS["SearchResult"]["SearchResultItems"] = USAJOBS_backup
    assert "usajobs:veterans-health-administration:8123" in {r["id"] for r in db.active(conn)}


def test_old_database_gets_new_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, source TEXT NOT NULL, company TEXT NOT NULL, title TEXT NOT NULL,"
              " location TEXT, remote INTEGER DEFAULT 0, url TEXT, apply_url TEXT, description TEXT, posted_at TEXT,"
              " first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, active INTEGER DEFAULT 1, score REAL,"
              " score_details TEXT, deep_score REAL, deep_details TEXT, status TEXT DEFAULT 'new')")
    c.commit(); c.close()
    conn = db.connect(path)
    assert "extra" in {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}


def test_ashby_hybrid_is_not_remote_and_extra_places_count():
    from jobhunt import filters
    from jobhunt.sources import fetch_ashby
    jobs_json = {"jobs": [
        {"id": "h1", "title": "Data Analyst", "location": "Austin, TX", "isRemote": True,
         "workplaceType": "Hybrid", "descriptionPlain": "SQL."},
        {"id": "h2", "title": "Data Scientist", "location": "Austin, TX", "isRemote": True,
         "workplaceType": "Hybrid", "descriptionPlain": "Python.",
         "secondaryLocations": [{"location": "Remote (US)"}, {"location": "Portland, OR"}]},
        {"id": "h3", "title": "Data Engineer", "location": "Boise, ID", "isRemote": True,
         "workplaceType": "Remote", "descriptionPlain": "Spark."},
        {"id": "h4", "title": "Data Analyst II", "location": "Austin, TX", "isRemote": True,
         "descriptionPlain": "No workplaceType: fall back to isRemote."},
    ]}
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=jobs_json)))
    jobs = {j.source_id: j for j in fetch_ashby(c, "acme")}
    assert [jobs[k].remote for k in ("h1", "h2", "h3", "h4")] == [False, True, True, True]
    assert jobs["h2"].location == "Austin, TX; Remote (US); Portland, OR"
    portland = {"locations": ["Portland"], "remote_ok": False}
    assert not filters.location_ok(jobs["h1"], portland)
    assert filters.location_ok(jobs["h2"], portland)


def test_lever_lists_every_location():
    from jobhunt.sources import fetch_lever
    data = [{"id": "x1", "text": "Data Scientist", "workplaceType": "hybrid",
             "categories": {"location": "Denver, CO", "allLocations": ["Denver, CO", "Columbus, OH"]}}]
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data)))
    j = fetch_lever(c, "acme")[0]
    assert j.location == "Denver, CO; Columbus, OH" and j.remote is False


def test_remote_jobs_abroad_are_dropped_unless_you_listed_the_place():
    from jobhunt import filters
    def job(loc):
        return Job(source="greenhouse", company="acme", source_id=loc, title="Data Analyst",
                   location=loc, url="", apply_url="", description="", posted_at="", remote=True)
    us = {"locations": ["Columbus", "Ohio"], "remote_ok": True}
    keep = lambda loc, prof=us: filters.location_ok(job(loc), prof)  # noqa: E731
    assert not keep("Remote - India")
    assert not keep("Remote - Canada")
    assert not keep("London, UK; Remote (Europe)")
    assert keep("Remote - USA")
    assert keep("Remote")
    assert keep("New York, NY (HQ); Remote (Canada); Remote (US)")
    assert keep("Remote (Canada) or Columbus, OH")
    assert keep("Remote - Canada", {"locations": ["Canada"], "remote_ok": True})
