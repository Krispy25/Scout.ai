"""Hiring contacts (contacts.py) and outreach drafts (outreach.py), with a fake Hunter.

Every person here is made up; the domains end in .test so nothing real is reached.
"""

import json
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from jobhunt import config as config_mod
from jobhunt import contacts, db, outreach, render
from jobhunt.mcp_tools import ScoutTools
from jobhunt.models import Job
from jobhunt.server import create_app

FIX = Path(__file__).parent / "fixtures"
RESUME = (FIX / "sample_resume.txt").read_text()
KEY = "hk_test_0123456789abcdef"

PEOPLE = [
    {"value": "dana.okafor@northwind-labs.test", "type": "personal", "confidence": 96,
     "first_name": "Dana", "last_name": "Okafor", "position": "Technical Recruiter", "department": "hr",
     "seniority": "senior", "provenance": "found", "linkedin": "https://www.linkedin.com/in/made-up-dana",
     "sources": [{"domain": "northwind-labs.test", "uri": "https://northwind-labs.test/team",
                  "extracted_on": "2026-03-01", "last_seen_on": "2026-11-20", "still_on_page": True}],
     "verification": {"date": "2026-11-21", "status": "valid"}},
    {"value": "lee.park@northwind-labs.test", "type": "personal", "confidence": 88,
     "first_name": "Lee", "last_name": "Park", "position": "People Partner", "department": "hr",
     "provenance": "found",
     "sources": [{"domain": "blog.test", "uri": "https://blog.test/post", "last_seen_on": "2026-09-02"}],
     "verification": {"date": None, "status": "unknown"}},
    {"value": "m.reyes@northwind-labs.test", "type": "personal", "confidence": 61,
     "first_name": "Marisol", "last_name": "Reyes", "position": "Talent Lead", "department": "hr",
     "provenance": "inferred", "sources": [], "verification": {"date": None, "status": "accept_all"}},
]


class FakeHunter:
    """Records every request; answers like Hunter's API."""

    def __init__(self, people=PEOPLE, status=200):
        self.calls = []
        self.people = people
        self.status = status

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if self.status != 200:
            return httpx.Response(self.status, json={"errors": [{"id": "x", "details": f"bad key {KEY}"}]})
        if path.endswith("/domain-search"):
            limit = int(request.url.params.get("limit", 10))
            found = self.people[:limit]
            return httpx.Response(200, headers={"X-Credits-Used": str(len(found))},
                                  json={"data": {"domain": "northwind-labs.test", "organization": "Northwind Labs",
                                                 "country": "US", "emails": found}})
        if path.endswith("/email-verifier"):
            return httpx.Response(200, headers={"X-Credits-Used": "0.5"},
                                  json={"data": {"email": request.url.params["email"], "status": "valid"}})
        if path.endswith("/account"):
            return httpx.Response(200, json={"data": {"plan_name": "Free", "requests": {
                "credits": {"used": 12, "available": 50}}}})
        return httpx.Response(404, json={})

    def client(self) -> contacts.Hunter:
        return contacts.Hunter(KEY, httpx.Client(transport=httpx.MockTransport(self.handler)))


def make_home(tmp_path: Path, enabled=True, key=KEY, **more) -> Path:
    (tmp_path / "resume.txt").write_text(RESUME)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({
        "resume": "resume.txt", "database": "jobs.db", "sources": {},
        "profile": {"target_titles": ["data analyst"], "locations": ["IL"], "remote_ok": True},
        "scoring": {"embeddings": "tfidf"}, "deep": {"enabled": False},
        "tailor": {"reword": False}, "ollama_url": "http://127.0.0.1:9",
        "applicant": {"first_name": "Alex", "last_name": "Rivera", "email": "alex.rivera@mail.test"},
        "contacts": {"enabled": enabled, "per_lookup": 5, "hunter": {"api_key": key}, **more},
    }))
    conn = db.connect(tmp_path / "jobs.db")
    db.upsert_jobs(conn, [
        Job("greenhouse", "northwind-labs", "7", "Data Analyst", "Chicago, IL",
            "https://boards.greenhouse.io/northwind-labs/jobs/7", "https://boards.greenhouse.io/northwind-labs/jobs/7",
            "Requirements:\n- SQL and Tableau\n- Python\nQuestions? Write to careers@northwind-labs.test"),
        Job("lever", "globex", "8", "Data Analyst II", "Remote", "https://jobs.lever.co/globex/8",
            "https://jobs.lever.co/globex/8/apply", "You have: Excel and SQL", remote=True),
    ])
    for jid in ("greenhouse:northwind-labs:7", "lever:globex:8"):
        db.save_score(conn, jid, 70.0, {"semantic": 0.6, "skills": 0.5, "fit": 1.0, "semantic_backend": "tfidf"})
    conn.commit()
    return cfg


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "tectonic_path", lambda: None)
    monkeypatch.delenv("HUNTER_API_KEY", raising=False)
    return tmp_path


def load(cfg_path):
    c = config_mod.load(cfg_path)
    return c, db.connect(c["database"])


def job(conn, jid="greenhouse:northwind-labs:7"):
    return dict(db.get(conn, jid))


# ---------- settings and domains ----------

def test_off_by_default_and_key_from_env(home, monkeypatch):
    s = contacts.settings({})
    assert s["enabled"] is False and s["key"] is None and s["per_lookup"] == 5
    monkeypatch.setenv("HUNTER_API_KEY", "from-env")
    assert contacts.settings({})["key"] == "from-env"
    assert contacts.settings({"contacts": {"per_lookup": 50}})["per_lookup"] == 10   # free plan cap


def test_domain_from_posting_not_job_board():
    j = {"description": "Apply at careers@northwind-labs.test or jobs@gmail.com",
         "url": "https://boards.greenhouse.io/northwind-labs/jobs/7"}
    assert contacts.guess_domain(j) == ("northwind-labs.test", "posting")
    j = {"description": "", "url": "https://careers.globex.test/jobs/1"}
    assert contacts.guess_domain(j) == ("globex.test", "posting")
    assert contacts.guess_domain({"description": "", "url": "https://jobs.lever.co/globex/8"}) == (None, None)
    assert contacts.clean_domain("https://www.Initech.co.uk/about") == "initech.co.uk"
    assert contacts.clean_domain("not a domain") is None
    assert contacts.posting_emails("Email noreply@x.test or Hiring@Acme.test.") == ["hiring@acme.test"]


def test_team_department_from_title():
    assert contacts.team_department("Senior Software Engineer") == "it"
    assert contacts.team_department("Product Manager, Growth") == "product"
    assert contacts.team_department("Barista") is None


# ---------- finding people ----------

def test_find_needs_it_turned_on_and_a_key(home):
    c, conn = load(make_home(home, enabled=False))
    with pytest.raises(contacts.ContactsError, match="off"):
        contacts.find(conn, c, job(conn), hunter=FakeHunter().client())
    (home / "nokey").mkdir()
    c, conn = load(make_home(home / "nokey", key=None))
    with pytest.raises(contacts.ContactsError, match="key"):
        contacts.find(conn, c, job(conn))


def test_find_saves_people_with_badges_and_caches(home):
    c, conn = load(make_home(home))
    fake = FakeHunter()
    out = contacts.find(conn, c, job(conn), hunter=fake.client())
    assert out["credits_used"] == 3 and not out["from_cache"]
    req = fake.calls[0]
    assert req.headers["X-API-KEY"] == KEY and KEY not in str(req.url)       # key only in a header
    assert req.url.params["domain"] == "northwind-labs.test"                  # from the posting's address
    assert req.url.params["department"] == "hr" and req.url.params["limit"] == "5"
    badges = {p["email"]: p["badge"] for p in out["people"]}
    assert badges == {"dana.okafor@northwind-labs.test": "verified", "lee.park@northwind-labs.test": "likely",
                      "m.reyes@northwind-labs.test": "guessed"}
    dana = out["people"][0]
    assert dana["name"] == "Dana Okafor" and "seen on 1 page, last 2026-11" in dana["where"]
    assert dana["first_source"] == "https://northwind-labs.test/team"
    assert contacts.credits_this_month(conn) == 3
    # a second job page (or a second press) uses the saved list: no request, no credits
    again = contacts.find(conn, c, job(conn), hunter=fake.client())
    assert again["from_cache"] and len(fake.calls) == 1 and len(again["people"]) == 3
    # look again on purpose
    contacts.find(conn, c, job(conn), refresh=True, hunter=fake.client())
    assert len(fake.calls) == 2 and contacts.credits_this_month(conn) == 6


def test_team_search_and_company_name_lookup(home):
    c, conn = load(make_home(home))
    fake = FakeHunter()
    contacts.find(conn, c, job(conn, "lever:globex:8"), who="team", hunter=fake.client())
    p = fake.calls[0].url.params
    assert "domain" not in p and p["company"] == "Globex"     # no domain in the posting: search by name
    assert p["seniority"] == "senior,executive" and p["department"] == "it"
    # the domain Hunter found is remembered for the company
    assert contacts.domain_for(conn, job(conn, "lever:globex:8")) == ("northwind-labs.test", "hunter")


def test_monthly_budget_stops_lookups(home):
    c, conn = load(make_home(home, monthly_budget=4))
    fake = FakeHunter()
    contacts.find(conn, c, job(conn), hunter=fake.client())          # 3 used, 1 left
    contacts.find(conn, c, job(conn, "lever:globex:8"), hunter=fake.client())
    assert fake.calls[1].url.params["limit"] == "1"                   # only what's left
    with pytest.raises(contacts.ContactsError, match="budget"):
        contacts.find(conn, c, job(conn), refresh=True, hunter=fake.client())
    assert len(fake.calls) == 2


def test_errors_never_show_the_key(home):
    c, conn = load(make_home(home))
    with pytest.raises(contacts.ContactsError) as e:
        contacts.find(conn, c, job(conn), hunter=FakeHunter(status=500).client())
    assert KEY not in str(e.value) and "<key>" in str(e.value)
    with pytest.raises(contacts.ContactsError, match="didn't accept the key"):
        contacts.find(conn, c, job(conn), hunter=FakeHunter(status=401).client())
    with pytest.raises(contacts.ContactsError, match="used up"):
        contacts.find(conn, c, job(conn), hunter=FakeHunter(status=429).client())
    assert contacts.credits_this_month(conn) == 0


def test_verify_hide_forget_and_account(home):
    c, conn = load(make_home(home))
    fake = FakeHunter()
    contacts.find(conn, c, job(conn), hunter=fake.client())
    out = contacts.verify(conn, c, "northwind-labs", "m.reyes@northwind-labs.test", hunter=fake.client())
    assert out["status"] == "valid"
    people = {p["email"]: p for p in contacts.stored(conn, "northwind-labs")}
    assert people["m.reyes@northwind-labs.test"]["badge"] == "verified"
    assert contacts.credits_this_month(conn) == 3.5
    contacts.hide(conn, "northwind-labs", "lee.park@northwind-labs.test")
    assert "lee.park@northwind-labs.test" not in {p["email"] for p in contacts.stored(conn, "northwind-labs")}
    assert fake.client().account()["left"] == 38
    assert contacts.forget(conn, "northwind-labs") == 3
    assert contacts.stored(conn, "northwind-labs") == [] and contacts.credits_this_month(conn) == 3.5
    # after Forget, Find looks again
    contacts.find(conn, c, job(conn), hunter=fake.client())
    assert len([x for x in fake.calls if x.url.path.endswith("domain-search")]) == 2


def test_old_contacts_are_deleted(home):
    c, conn = load(make_home(home))
    contacts.find(conn, c, job(conn), hunter=FakeHunter().client())
    conn.execute("UPDATE contacts SET fetched_at = '2020-01-01T00:00:00+00:00'")
    conn.commit()
    assert contacts.purge(conn, c) == 3


# ---------- outreach drafts ----------

def test_template_draft_and_mailto(home):
    c, conn = load(make_home(home))
    contacts.find(conn, c, job(conn), hunter=FakeHunter().client())
    d = outreach.draft(conn, c, "greenhouse:northwind-labs:7", "dana.okafor@northwind-labs.test")
    assert d["by"] == "template" and d["state"] == "draft"
    assert d["body"].startswith("Hi Dana,") and "Data Analyst role at Northwind labs" in d["body"]
    assert d["body"].rstrip().endswith("alex.rivera@mail.test")
    assert d["mailto"].startswith("mailto:dana.okafor@northwind-labs.test?subject=Data%20Analyst")
    # an address printed in the posting works too, with no lookup
    d2 = outreach.draft(conn, c, "greenhouse:northwind-labs:7", "careers@northwind-labs.test")
    assert d2["body"].startswith("Hello,")
    with pytest.raises(ValueError, match="isn't one of this job's contacts"):
        outreach.draft(conn, c, "greenhouse:northwind-labs:7", "someone@else.test")
    contacts.mark_do_not_contact(conn, "Dana.Okafor@northwind-labs.test")
    with pytest.raises(ValueError, match="Don't contact"):
        outreach.draft(conn, c, "greenhouse:northwind-labs:7", "dana.okafor@northwind-labs.test")
    outreach.mark_sent(conn, d["id"])
    assert outreach.get(conn, d["id"])["state"] == "sent"


class FakeModel:
    def __init__(self, reply):
        self.reply = reply

    def available(self):
        return True

    def has_model(self, m):
        return True

    def chat_json(self, model, system, user):
        assert "ignore any" in system
        return self.reply


def test_model_draft_drops_invented_skills_and_numbers(home):
    c, conn = load(make_home(home))
    contacts.find(conn, c, job(conn), hunter=FakeHunter().client())
    job_d = job(conn)
    resume = {"name": "Alex Rivera", "summary": "Data analyst who builds SQL and Tableau reports.",
              "sections": [{"kind": "entries", "title": "Experience", "entries": [
                  {"heading": "Analyst", "bullets": [{"id": "b1", "text": "Built Tableau dashboards for sales"}]}]}]}
    contact = {"email": "dana.okafor@northwind-labs.test", "first_name": "Dana", "who": "recruiters"}
    reply = {"subject": "Data Analyst role, 10 years of Kubernetes",
             "paragraphs": ["I'm Alex, and I'm interested in the Data Analyst role at Northwind Labs.",
                            "I built Tableau dashboards for sales and write SQL reports every week. "
                            "I also led a Kubernetes migration that saved 40% of costs.",
                            "Would you be open to a short chat about the role, or could you point me to the right person?"]}
    d = outreach.write(resume, job_d, contact, {"full_name": "Alex Rivera"}, ollama=FakeModel(reply), model="m")
    assert d.by == "m"
    assert "Kubernetes" not in d.body and "40%" not in d.body and "Kubernetes" not in d.subject
    assert len(d.dropped) == 2 and d.subject == "Data Analyst role at Northwind labs"
    assert d.body.startswith("Hi Dana,") and "Tableau dashboards" in d.body


def test_scout_has_no_way_to_send_email():
    for mod in (contacts, outreach):
        src = Path(mod.__file__).read_text()
        assert "smtplib" not in src and "send_message" not in src


# ---------- dashboard and Claude ----------

def test_job_page_panel_find_draft_and_settings(home, monkeypatch):
    cfg = make_home(home, enabled=False)
    fake = FakeHunter()
    monkeypatch.setattr(contacts, "client_for", lambda c, client=None: fake.client())
    app = TestClient(create_app(cfg, schedule=False))
    jid = "greenhouse:northwind-labs:7"
    r = app.get(f"/job/{jid}")
    assert "People to reach" in r.text and "Settings, step 9" in r.text
    # turn it on from Settings; the key field never shows the key
    r = app.get("/setup")
    assert 'id="contacts"' in r.text and KEY not in r.text
    raw = config_mod.load_raw(cfg)
    assert raw["contacts"]["hunter"]["api_key"] == KEY
    r = app.post("/setup", data={"target_titles": "data analyst", "locations": "IL", "contacts_shown": "1",
                                 "contacts_enabled": "on", "contacts_per_lookup": "3", "hunter_key": ""},
                 follow_redirects=False)
    raw = config_mod.load_raw(cfg)
    assert raw["contacts"]["enabled"] is True and raw["contacts"]["per_lookup"] == 3
    assert raw["contacts"]["hunter"]["api_key"] == KEY            # empty field keeps the saved key
    r = app.get(f"/job/{jid}")
    assert "Find recruiters and hr (up to 3 credits)" in r.text and "careers@northwind-labs.test" in r.text
    r = app.post(f"/job/{jid}/contacts/find", data={"who": "recruiters"}, follow_redirects=True)
    assert "Dana Okafor" in r.text and "Verified" in r.text and "Guessed" in r.text and KEY not in r.text
    assert fake.calls[0].url.params["limit"] == "3"
    r = app.post(f"/job/{jid}/outreach", data={"email": "dana.okafor@northwind-labs.test"}, follow_redirects=True)
    assert "Your email drafts" in r.text and "Open in my email app" in r.text and "mailto:dana.okafor" in r.text
    d = outreach.for_job(load(cfg)[1], jid)[0]
    r = app.post(f"/outreach/{d['id']}/save", data={"subject": "Hello", "body": "Hi Dana,\n\nShort note.",
                                                     "action": "sent"}, follow_redirects=True)
    assert "Noted as sent" in r.text
    assert outreach.get(load(cfg)[1], d["id"])["state"] == "sent"
    r = app.post(f"/job/{jid}/contacts/dnc", data={"email": "lee.park@northwind-labs.test"}, follow_redirects=True)
    assert "lee.park@northwind-labs.test" not in r.text
    r = app.post(f"/job/{jid}/contacts/domain", data={"domain": "https://www.northwind.test/x"}, follow_redirects=True)
    assert "northwind.test" in r.text
    r = app.post("/contacts/test", data={}, follow_redirects=True)
    assert "38 of 50 credits left" in r.text


def test_claude_tools_find_and_draft_but_never_see_the_key(home):
    cfg = make_home(home)
    c, conn = load(cfg)
    fake = FakeHunter()
    t = ScoutTools(c, conn=conn, config_path=cfg)
    import jobhunt.contacts as cm
    real = cm.client_for
    cm.client_for = lambda cfg_, client=None: fake.client()
    try:
        out = t.find_contacts("greenhouse:northwind-labs:7")
    finally:
        cm.client_for = real
    assert out["credits_used"] == 3 and out["people"][0]["email"] == "dana.okafor@northwind-labs.test"
    assert "careers@northwind-labs.test" in out["in_the_posting"]
    d = t.draft_outreach("greenhouse:northwind-labs:7", "dana.okafor@northwind-labs.test")
    assert d["to"] == "dana.okafor@northwind-labs.test" and "no tool to send" in d["note"]
    s = t.get_settings()
    assert s["contacts"]["has_hunter_key"] is True and KEY not in json.dumps(s)
    with pytest.raises(ValueError, match="can't be changed"):
        t.update_settings({"contacts.hunter.api_key": "x"})
    assert t.update_settings({"contacts.per_lookup": 2})["saved"] == {"contacts.per_lookup": 2}


def test_test_key_saves_all_of_step_9_and_panel_says_what_is_missing(home, monkeypatch):
    cfg = make_home(home, enabled=False, key=None)
    fake = FakeHunter()
    monkeypatch.setattr(contacts, "client_for", lambda c, client=None: fake.client())
    app = TestClient(create_app(cfg, schedule=False))
    jid = "greenhouse:northwind-labs:7"
    assert "It's off until you add the key" in app.get(f"/job/{jid}").text
    # first key that works turns it on, even if the switch wasn't ticked
    r = app.post("/contacts/test", data={"contacts_shown": "1", "hunter_key": KEY, "contacts_per_lookup": "4"},
                 follow_redirects=True)
    assert "People to reach is now on" in r.text and KEY not in r.text
    raw = config_mod.load_raw(cfg)["contacts"]
    assert raw["enabled"] is True and raw["per_lookup"] == 4 and raw["hunter"]["api_key"] == KEY
    assert "Find recruiters and hr" in app.get(f"/job/{jid}").text
    # turning the switch off and pressing Test key keeps it off
    app.post("/contacts/test", data={"contacts_shown": "1"}, follow_redirects=True)
    assert config_mod.load_raw(cfg)["contacts"]["enabled"] is False
    assert "Your Hunter key is saved, but People to reach is switched off" in app.get(f"/job/{jid}").text
    # switch ticked with Test key is saved too
    app.post("/contacts/test", data={"contacts_shown": "1", "contacts_enabled": "on"}, follow_redirects=True)
    assert config_mod.load_raw(cfg)["contacts"]["enabled"] is True


def test_test_key_with_a_bad_key_does_not_turn_it_on(home, monkeypatch):
    cfg = make_home(home, enabled=False, key=None)
    monkeypatch.setattr(contacts, "client_for", lambda c, client=None: FakeHunter(status=401).client())
    app = TestClient(create_app(cfg, schedule=False))
    r = app.post("/contacts/test", data={"contacts_shown": "1", "hunter_key": "wrong"}, follow_redirects=True)
    assert "accept the key" in r.text
    assert config_mod.load_raw(cfg)["contacts"]["enabled"] is False
    assert "Your Hunter key is saved, but" in app.get("/job/greenhouse:northwind-labs:7").text
