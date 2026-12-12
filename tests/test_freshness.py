"""Only jobs posted in the last max_posted_days (default 90). The clock is pinned
to 2026-12-10 in conftest. Every company and person here is made up."""

from datetime import datetime, timezone

import httpx
import yaml
from fastapi.testclient import TestClient

from jobhunt import db, filters, freshness, pipeline
from jobhunt.models import Job
from jobhunt.server import create_app

PROFILE = {"target_titles": ["data analyst"], "locations": [], "remote_ok": True}


def test_reads_every_date_shape_the_sources_use():
    want = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for v in ("2026-12-01T00:00:00Z", "2026-12-01T00:00:00.000Z", "2026-12-01", "2026-12-01 00:00:00",
              "2026-11-30T19:00:00-05:00", "Tue, 01 Dec 2026 00:00:00 +0000",
              1796083200, "1796083200", 1796083200000):
        assert freshness.parse_posted(v) == want, v
    for v in ("", None, "None", "NaT", "nan", "soon", 0):
        assert freshness.parse_posted(v) is None, v


def test_ninety_days_by_default_and_setting():
    assert freshness.max_days({}) == 90 and freshness.max_days(None) == 90
    assert freshness.max_days({"max_posted_days": 30}) == 30
    assert freshness.max_days({"max_posted_days": 0}) == 0
    assert freshness.max_days({"max_posted_days": "lots"}) == 90
    assert freshness.too_old("2026-09-01", 90) and not freshness.too_old("2026-09-20", 90)
    assert not freshness.too_old("2020-01-01", 0)          # 0 = no limit
    assert not freshness.too_old("", 90)                    # no date: can't tell, kept


def job(n, posted, title=None, source="greenhouse", company="acme"):
    title = title or f"Data Analyst {n}"
    return Job(source, company, str(n), title, "Remote", f"https://x/{n}", f"https://x/{n}",
               "SQL and Tableau", posted_at=posted, remote=True)


def test_keep_drops_old_jobs_from_any_source():
    for src in ("greenhouse", "lever", "ashby", "himalayas", "themuse", "jobicy", "careers",
                "adzuna", "usajobs", "jobspy"):
        assert filters.keep(job(1, "2026-11-20", source=src), PROFILE)
        assert not filters.keep(job(2, "2026-08-01", source=src), PROFILE)
    assert filters.keep(job(3, ""), PROFILE)
    assert filters.keep(job(4, "2025-01-01"), {**PROFILE, "max_posted_days": 0})
    assert not filters.keep(job(5, "2026-11-20", title="Chef"), PROFILE)


def board_client(postings):
    def handler(request):
        if request.url.path.endswith("/boards/acme/jobs"):
            return httpx.Response(200, json={"jobs": postings})
        return httpx.Response(404, json={})
    return httpx.Client(transport=httpx.MockTransport(handler))


def gh(n, posted):
    return {"id": n, "title": f"Data Analyst {n}", "location": {"name": "Remote"},
            "absolute_url": f"https://x/{n}", "content": "SQL", "first_published": posted}


def test_fetch_skips_old_jobs_and_retires_stored_ones_but_keeps_your_history(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    # already stored from earlier runs, before the limit existed
    db.upsert_jobs(conn, [job(1, "2026-07-01"), job(2, "2026-07-01"), job(3, "2026-07-01"),
                          job(4, "2026-07-01"), job(5, "", company="beta", source="lever")])
    db.set_status(conn, "greenhouse:acme:2", "saved")
    db.set_status(conn, "greenhouse:acme:3", "applied")
    db.save_tailored(conn, "greenhouse:acme:4", str(tmp_path / "out"))
    conn.execute("UPDATE jobs SET first_seen='2026-08-01T00:00:00+00:00' WHERE id='lever:beta:5'")
    conn.commit()
    cfg = {"sources": {"greenhouse": ["acme"]}, "profile": PROFILE}
    client = board_client([gh(n, "2026-07-01T00:00:00Z") for n in (1, 2, 3, 4)] +
                          [gh(10, "2026-12-01T00:00:00Z"), gh(11, "2026-06-01T00:00:00Z"), gh(12, None)])
    rep = pipeline.fetch(conn, cfg, client=client)
    active = {r["id"] for r in conn.execute("SELECT id FROM jobs WHERE active=1")}
    assert "greenhouse:acme:10" in active and "greenhouse:acme:12" in active     # new, and undated
    assert db.get(conn, "greenhouse:acme:11") is None                           # old: never stored
    assert "greenhouse:acme:1" not in active                                     # old, untouched: off the list
    assert {"greenhouse:acme:2", "greenhouse:acme:3", "greenhouse:acme:4"} <= active   # saved, applied, tailored
    assert "lever:beta:5" not in active             # no date, but Scout has known it since August
    assert db.get(conn, "greenhouse:acme:1") is not None                        # hidden, not deleted
    assert rep.closed == 0                          # still on the board: old, not closed


def test_no_limit_keeps_everything(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    cfg = {"sources": {"greenhouse": ["acme"]}, "profile": {**PROFILE, "max_posted_days": 0}}
    pipeline.fetch(conn, cfg, client=board_client([gh(11, "2020-06-01T00:00:00Z")]))
    assert db.get(conn, "greenhouse:acme:11")["active"] == 1
    assert db.retire_old(conn, 0) == 0


def test_settings_page_saves_the_limit(tmp_path):
    (tmp_path / "resume.txt").write_text("Data analyst. SQL, Tableau.")
    cfgp = tmp_path / "config.yaml"
    cfgp.write_text(yaml.safe_dump({"resume": "resume.txt", "database": "jobs.db", "sources": {},
                                    "profile": {"target_titles": ["data analyst"]}, "deep": {"enabled": False},
                                    "ollama_url": "http://127.0.0.1:9"}))
    db.connect(tmp_path / "jobs.db")
    c = TestClient(create_app(cfgp, schedule=False))
    assert 'name="max_posted_days" value="90"' in c.get("/setup").text
    c.post("/setup", data={"target_titles": "Data Analyst", "level": "entry", "years_experience": "1",
                           "max_posted_days": "45", "auto_mode": "off"}, follow_redirects=False)
    assert yaml.safe_load(cfgp.read_text())["profile"]["max_posted_days"] == 45
    c.post("/setup", data={"target_titles": "Data Analyst", "level": "entry", "years_experience": "1",
                           "auto_mode": "off"}, follow_redirects=False)      # a form without the field keeps it
    assert yaml.safe_load(cfgp.read_text())["profile"]["max_posted_days"] == 45
    assert 'value="45"' in c.get("/setup").text
