"""Jobs without typing company names: the company directory and free keyless job sites."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from jobhunt import db, directory, pipeline, sources
from test_jobhunt import PROFILE

PROF = {**PROFILE, "target_titles": ["data analyst", "data scientist"], "locations": ["Boise", "ID"]}

DIRECTORY_CSV = """ats_vendor,company_name,board_slug,last_crawled
greenhouse,Juniper Bakery Co,juniperbakery,2026-08-01
lever,Fjord Freight,fjordfreight,2026-08-01
ashby,Mesa Robotics,mesarobotics,2026-07-17
greenhouse,Gone Corp,gonecorp,2026-08-01
workday,Not Supported,nope,2026-08-01
greenhouse,Juniper Bakery Co,JuniperBakery,2026-08-01
"""

GH_LIST = {"jobs": [
    {"id": 1, "title": "Data Analyst", "location": {"name": "Boise, ID"}, "absolute_url": "https://gh/1"},
    {"id": 2, "title": "Pastry Chef", "location": {"name": "Boise, ID"}, "absolute_url": "https://gh/2"},
]}
GH_ONE = {"id": 1, "content": "&lt;p&gt;SQL and Tableau&lt;/p&gt;"}
LEVER = [{"id": "lv1", "text": "Data Scientist", "categories": {"location": "Remote"}, "workplaceType": "remote",
          "descriptionPlain": "Python, pandas", "hostedUrl": "https://lever/lv1"}]
ASHBY = {"jobs": [{"id": "as1", "title": "Robot Wrangler", "location": "Mesa, AZ", "descriptionPlain": "Robots",
                   "jobUrl": "https://ashby/as1"}]}


def make_client(calls=None, directory_status=200):
    calls = calls if calls is not None else []

    def handler(request: httpx.Request):
        url = str(request.url)
        calls.append(url)
        host, path = request.url.host, request.url.path
        if host == "datahub.io":
            return httpx.Response(directory_status, text=DIRECTORY_CSV)
        if host == "boards-api.greenhouse.io":
            if "/juniperbakery/jobs/1" in path:
                return httpx.Response(200, json=GH_ONE)
            if path.endswith("/juniperbakery/jobs"):
                return httpx.Response(200, json=GH_LIST)
            return httpx.Response(404)
        if host == "api.lever.co" and path.endswith("/fjordfreight"):
            return httpx.Response(200, json=LEVER)
        if host == "api.ashbyhq.com" and path.endswith("/mesarobotics"):
            return httpx.Response(200, json=ASHBY)
        if host == "himalayas.app":
            return httpx.Response(200, json={"jobs": [
                {"guid": "hm-1", "title": f"Data Analyst ({request.url.params.get('q')})", "companyName": "Quill",
                 "locationRestrictions": ["United States"], "description": "<p>SQL</p>", "pubDate": 1765000000,
                 "applicationLink": "https://himalayas.app/companies/quill/jobs/data-analyst"}]})
        if host == "www.themuse.com":
            page = int(request.url.params.get("page", 0))
            rows = [{"id": 900 + page, "name": "Data Scientist", "contents": "<p>Python</p>",
                     "publication_date": "2026-12-01T00:00:00Z", "locations": [{"name": "Boise, ID"}],
                     "levels": [{"name": "Entry Level"}], "company": {"name": "Sagebrush Health"},
                     "refs": {"landing_page": f"https://www.themuse.com/jobs/sagebrush/{page}"}}]
            return httpx.Response(200, json={"page": page, "page_count": 2, "results": rows})
        if host == "jobicy.com":
            return httpx.Response(200, json={"jobs": [
                {"id": 77, "url": "https://jobicy.com/jobs/77", "jobTitle": "Data Analyst", "companyName": "Tern",
                 "jobGeo": "USA", "jobDescription": "<p>Excel</p>", "pubDate": "2026-12-02 10:00:00"}]})
        return httpx.Response(404)

    c = httpx.Client(transport=httpx.MockTransport(handler))
    c.calls = calls
    return c


# ---------- free job sites, no key ----------

def test_keyless_sites_are_on_by_default(monkeypatch):
    monkeypatch.setattr(sources, "KEYLESS_ON_BY_DEFAULT", True)
    monkeypatch.setattr(sources, "_LAST_RUN", {})
    jobs, skipped = sources.fetch_all({}, client=make_client(), profile=PROF)
    assert skipped == []
    by = {j.source: j for j in jobs}
    assert set(by) == {"himalayas", "themuse", "jobicy"}
    assert by["himalayas"].remote and by["himalayas"].location == "Remote (United States)"
    assert by["himalayas"].url.startswith("https://himalayas.app/")          # their link, as they ask
    assert by["themuse"].company == "Sagebrush Health" and "Python" in by["themuse"].description
    assert all(j.extra["manual_apply"] and j.extra["site"] for j in jobs)
    # can be switched off in config
    jobs, _ = sources.fetch_all({"himalayas": {"enabled": False}, "themuse": {"enabled": False},
                                 "jobicy": {"enabled": False}}, client=make_client(), profile=PROF)
    assert jobs == []


def test_jobicy_is_asked_at_most_once_an_hour(monkeypatch):
    monkeypatch.setattr(sources, "_LAST_RUN", {})
    c = make_client()
    assert sources.fetch_jobicy(c, {}, PROF)
    assert sources.fetch_jobicy(c, {}, PROF) == []


def test_the_muse_reads_every_page_for_each_place(monkeypatch):
    calls = []
    sources.fetch_themuse(make_client(calls), {}, PROF)
    muse = [u for u in calls if "themuse" in u]
    assert any("Boise" in u for u in muse) and any("Flexible" in u for u in muse)
    assert len(muse) == 4     # 2 pages each for Boise and remote


# ---------- the company directory ----------

def test_directory_parses_and_keeps_a_copy(tmp_path):
    rows = directory.parse(DIRECTORY_CSV)
    assert ("greenhouse", "juniperbakery", "Juniper Bakery Co") in rows
    assert len(rows) == 4                                    # workday skipped, duplicate skipped
    assert directory.load(make_client(), tmp_path) == rows
    # a month later the download fails: the old copy is still used
    old = (datetime.now() - timedelta(days=40)).timestamp()
    import os
    os.utime(tmp_path / directory.FILE, (old, old))
    assert directory.load(make_client(directory_status=503), tmp_path) == rows


def test_sweep_reads_due_boards_and_schedules_the_next_look(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    calls = []
    entries = directory.parse(DIRECTORY_CSV)
    jobs, n = directory.sweep(conn, make_client(calls), entries, PROF, per_run=10)
    assert n == 4
    titles = {j.title: j for j in jobs}
    assert titles["Data Analyst"].description == "SQL and Tableau"     # matching job: full text fetched
    assert titles["Pastry Chef"].description == ""                    # not for you: list only
    assert not any("/jobs/2" in u for u in calls)
    when = {(r["source"], r["board"]): (r["status"], r["next_check"])
            for r in conn.execute("SELECT * FROM board_checks")}
    now = datetime.now(timezone.utc)
    def hours(t): return (datetime.fromisoformat(t) - now).total_seconds() / 3600
    assert when[("greenhouse", "gonecorp")][0] == "gone" and hours(when[("greenhouse", "gonecorp")][1]) > 24 * 29
    assert 5 < hours(when[("greenhouse", "juniperbakery")][1]) < 7      # had a match: soon
    assert hours(when[("ashby", "mesarobotics")][1]) > 24 * 2           # nothing for you: in 3 days
    # nothing is due right after
    assert directory.sweep(conn, make_client(), entries, PROF) == ([], 0)


def test_sweep_respects_the_batch_size_and_listed_boards(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    entries = directory.parse(DIRECTORY_CSV)
    _, n = directory.sweep(conn, make_client(), entries, PROF, per_run=2,
                           skip={("lever", "fjordfreight")})
    assert n == 2
    _, n = directory.sweep(conn, make_client(), entries, PROF, per_run=10, skip={("lever", "fjordfreight")})
    assert n == 1                                                       # the rest; the listed one never


def test_pipeline_uses_the_directory_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "DIRECTORY_ON_BY_DEFAULT", True)
    conn = db.connect(tmp_path / "jobs.db")
    cfg = {"sources": {}, "profile": PROF, "database": str(tmp_path / "jobs.db")}
    rep = pipeline.fetch(conn, cfg, client=make_client())
    kept = {r["title"] for r in conn.execute("SELECT title FROM jobs WHERE active=1")}
    assert kept == {"Data Analyst", "Data Scientist"} and rep.new == 2
    assert (tmp_path / directory.FILE).exists()
    # turned off in config: no directory at all
    cfg2 = {"sources": {"directory": {"enabled": False}}, "profile": PROF, "database": str(tmp_path / "j2.db")}
    calls = []
    pipeline.fetch(db.connect(tmp_path / "j2.db"), cfg2, client=make_client(calls))
    assert not any("greenhouse" in u for u in calls)


def test_settings_page_turns_sources_off_and_on(tmp_path):
    from fastapi.testclient import TestClient
    from jobhunt import config as config_mod
    from jobhunt.server import create_app
    from test_server import make_config

    cfg_path = make_config(tmp_path)
    c = TestClient(create_app(cfg_path, schedule=False))
    page = c.get("/setup").text
    assert "about 10,000 companies" in page and "Himalayas" in page
    c.post("/setup", data={"target_titles": "data analyst", "keyless_shown": "1", "directory_shown": "1",
                           "himalayas_enabled": "on", "jobicy_enabled": "on"}, follow_redirects=False)
    src = config_mod.load_raw(cfg_path)["sources"]
    assert src["himalayas"]["enabled"] and src["jobicy"]["enabled"]
    assert src["themuse"]["enabled"] is False and src["directory"]["enabled"] is False
