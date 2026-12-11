"""Company career pages read with Scrapling (jobhunt/careers.py)."""

import json
from pathlib import Path

import httpx
import pytest

pytest.importorskip("scrapling")

from jobhunt import careers, db, pipeline
from jobhunt.sources import fetch_all
from test_jobhunt import PROFILE

FIX = Path(__file__).parent / "fixtures"

LD_PAGE = """<html><head><script type="application/ld+json">
{"@context":"https://schema.org","@graph":[
  {"@type":"Organization","name":"Northwind Health"},
  {"@type":"JobPosting","title":"Data Analyst","identifier":{"@type":"PropertyValue","value":"NW-101"},
   "url":"/jobs/nw-101","datePosted":"2026-12-01",
   "hiringOrganization":{"@type":"Organization","name":"Northwind Health"},
   "jobLocation":{"@type":"Place","address":{"addressLocality":"Omaha","addressRegion":"NE"}},
   "description":"<p>Build dashboards in <b>SQL</b> and Python.</p>"},
  {"@type":"JobPosting","title":"Data Scientist","url":"/jobs/nw-102","jobLocationType":"TELECOMMUTE",
   "description":"Forecasting with pandas."}
]}</script></head><body><h1>Careers</h1></body></html>"""

BOARD_PAGE = """<html><body><h1>Join us</h1>
<a href="https://boards.greenhouse.io/acme">See open roles</a></body></html>"""

LIST_V1 = """<html><body><main><section>
<div class="job-card"><h3>Data Analyst</h3><a href="/j/1">View</a><span class="loc">Tucson, AZ</span></div>
<div class="job-card"><h3>Data Engineer</h3><a href="/j/2">View</a><span class="loc">Remote</span></div>
</section></main></body></html>"""
LIST_V2 = LIST_V1.replace("job-card", "opening-tile")  # the site's redesign
DETAIL = "<html><body><nav>menu</nav><main><h1>{t}</h1><p>We use SQL and Tableau daily.</p></main></body></html>"

CHALLENGE = "<html><head><title>Just a moment...</title></head><body><div id='cf-chl-widget'></div></body></html>"


def client_for(pages: dict, robots: dict | None = None):
    calls = []

    def handler(request: httpx.Request):
        url = str(request.url)
        calls.append(url)
        if request.url.path == "/robots.txt":
            body = (robots or {}).get(request.url.host)
            return httpx.Response(200, text=body) if body else httpx.Response(404)
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=json.loads((FIX / "greenhouse_acme.json").read_text()))
        if url in pages:
            status, body = pages[url] if isinstance(pages[url], tuple) else (200, pages[url])
            return httpx.Response(status, text=body)
        return httpx.Response(404, text="not found")

    c = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    c.calls = calls
    return c


def test_built_in_job_data_is_read_directly():
    client = client_for({"https://northwind.example/careers": LD_PAGE})
    jobs, skipped = fetch_all({"careers": ["https://northwind.example/careers"]}, client=client)
    assert skipped == []
    by = {j.title: j for j in jobs}
    a = by["Data Analyst"]
    assert a.source == "careers" and a.company == "Northwind Health" and a.source_id == "NW-101"
    assert a.location == "Omaha, NE" and a.url == "https://northwind.example/jobs/nw-101"
    assert "SQL" in a.description and "<b>" not in a.description and a.posted_at == "2026-12-01"
    assert a.extra["manual_apply"] is True
    assert by["Data Scientist"].remote and by["Data Scientist"].location.startswith("Remote")


def test_linked_board_is_read_as_a_board_once():
    client = client_for({"https://acme.example/careers": BOARD_PAGE})
    jobs, skipped = fetch_all({"greenhouse": [], "careers": ["https://acme.example/careers"]}, client=client)
    assert skipped == [] and jobs and all(j.source == "greenhouse" and j.company == "acme" for j in jobs)
    assert jobs[0].extra["found_via"] == "https://acme.example/careers"
    # already on the board list: not fetched twice
    client2 = client_for({"https://acme.example/careers": BOARD_PAGE})
    jobs2, _ = fetch_all({"greenhouse": ["acme"], "careers": ["https://acme.example/careers"]}, client=client2)
    assert len(jobs2) == len(jobs)
    assert sum("boards-api.greenhouse.io" in u for u in client2.calls) == 1


def test_selectors_survive_a_redesign(tmp_path):
    entry = {"url": "https://saguaro.example/jobs", "company": "Saguaro Labs",
             "item": ".job-card", "title": "h3", "link": "a", "location": ".loc"}
    details = {"https://saguaro.example/j/1": DETAIL.format(t="Data Analyst"),
               "https://saguaro.example/j/2": DETAIL.format(t="Data Engineer")}
    first, skipped = fetch_all({"careers": [entry]}, client=client_for({entry["url"]: LIST_V1, **details}),
                               data_dir=tmp_path)
    assert skipped == [] and [j.title for j in first] == ["Data Analyst", "Data Engineer"]
    assert first[0].location == "Tucson, AZ" and "Tableau" in first[0].description
    assert "menu" not in first[0].description            # main text only
    assert first[1].remote
    # the site renames its classes; Scrapling finds the same jobs again
    again, skipped = fetch_all({"careers": [entry]}, client=client_for({entry["url"]: LIST_V2, **details}),
                               data_dir=tmp_path)
    assert skipped == [] and [j.id for j in again] == [j.id for j in first]


def test_robots_and_bot_checks_are_respected():
    pages = {"https://closed.example/careers": LD_PAGE, "https://walled.example/careers": CHALLENGE,
             "https://refuses.example/careers": (403, "no")}
    client = client_for(pages, robots={"closed.example": "User-agent: *\nDisallow: /careers"})
    jobs, skipped = fetch_all({"careers": list(pages)}, client=client)
    assert jobs == []
    assert sorted(skipped) == ["careers/closed.example", "careers/refuses.example", "careers/walled.example"]
    assert "https://closed.example/careers" not in client.calls      # never fetched
    reader = careers.Reader(client_for({"https://walled.example/careers": CHALLENGE}), "jobhunt")
    with pytest.raises(careers.Blocked, match="bot check"):
        reader.get("https://walled.example/careers")


def test_page_without_jobs_says_what_to_do():
    reader = careers.Reader(client_for({"https://plain.example/careers": "<html><body>Hi</body></html>"}), "jobhunt")
    with pytest.raises(ValueError, match="selectors"):
        careers.fetch_career_page(reader, "https://plain.example/careers")


def test_jobs_gone_from_a_career_page_close(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    prof = {**PROFILE, "target_titles": ["data analyst", "data scientist"], "locations": []}
    cfg = {"sources": {"careers": ["https://northwind.example/careers"]}, "profile": prof,
           "database": str(tmp_path / "jobs.db")}
    rep = pipeline.fetch(conn, cfg, client=client_for({"https://northwind.example/careers": LD_PAGE}))
    assert rep.new == 2
    fewer = LD_PAGE.replace('"title":"Data Scientist"', '"title":"Sales Lead"')
    rep = pipeline.fetch(conn, cfg, client=client_for({"https://northwind.example/careers": fewer}))
    assert rep.closed == 1


def test_settings_page_lists_and_keeps_career_pages(tmp_path):
    import yaml
    from fastapi.testclient import TestClient
    from jobhunt import config as config_mod
    from jobhunt.server import create_app
    from test_server import make_config

    cfg_path = make_config(tmp_path)
    raw = config_mod.load_raw(cfg_path)
    keep = {"url": "https://saguaro.example/jobs", "item": ".job-card", "title": "h3", "link": "a"}
    raw.setdefault("sources", {})["careers"] = ["https://northwind.example/careers", keep]
    config_mod.save(cfg_path, raw)
    c = TestClient(create_app(cfg_path, schedule=False))
    page = c.get("/setup").text
    assert "https://northwind.example/careers" in page and "https://saguaro.example/jobs" in page
    c.post("/setup", data={"src_careers": "https://saguaro.example/jobs\nhttps://newco.example/careers",
                           "target_titles": "data analyst"}, follow_redirects=False)
    saved = config_mod.load_raw(cfg_path)["sources"]["careers"]
    assert saved == [keep, "https://newco.example/careers"]   # selectors kept, removed page gone
