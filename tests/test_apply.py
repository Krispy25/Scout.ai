import json
from pathlib import Path

import httpx
import pytest

from jobhunt.apply.answers import SavedAnswers, decide, pick_option, sensitivity
from jobhunt.apply.fields import Field
from jobhunt.llm import Ollama

FIX = Path(__file__).parent / "fixtures"
APP = {"first_name": "Alex", "last_name": "Rivera", "email": "alex@example.com", "phone": "555-0100",
       "linkedin": "linkedin.com/in/example", "work_authorized": True, "needs_sponsorship": False}


def F(label, type="text", options=None, jh=None, required=False):
    F.n = getattr(F, "n", 0) + 1
    return Field(jh=jh or str(F.n), type=type, label=label, options=options or [], required=required)


@pytest.mark.parametrize("label,kind", [
    ("Desired salary", "salary"), ("Will you require visa sponsorship?", "sponsorship"),
    ("Are you legally authorized to work in the US?", "sponsorship"), ("Gender", "demographic"),
    ("Are you a protected veteran?", "demographic"), ("I certify the above is true", "legal"),
    ("First name", None), ("Why Acme?", None),
])
def test_sensitivity(label, kind):
    assert sensitivity(label) == kind


def test_pick_option():
    assert pick_option(["Yes", "No"], "yes") == "Yes"
    assert pick_option(["Yes, I am authorized", "No"], "Yes") == "Yes, I am authorized"
    assert pick_option(["Red", "Blue"], "green") is None


def test_decide_profile_saved_sensitive_and_unknown(tmp_path):
    saved = SavedAnswers(tmp_path / "answers.json")
    saved.set("How did you hear about this job?", "LinkedIn")
    fields = [
        F("First Name", required=True), F("Email"), F("Resume/CV", "file"),
        F("Are you legally authorized to work in the United States?", "select", ["Yes", "No"]),
        F("Will you require sponsorship for employment visa status?", "select", ["Yes", "No"]),
        F("How did you hear about this job?"),
        F("Gender", "radio", ["Male", "Female", "I don't wish to answer"]),
        F("I certify that the information above is true", "checkbox"),
        F("Why do you want to work at Acme?", "textarea"),
        F("Expected salary"),
    ]
    by = {a.field.label: a for a in decide(fields, APP, saved, resume_pdf="/tmp/r.pdf")}
    assert by["First Name"].value == "Alex" and by["First Name"].sure
    assert by["Resume/CV"].value == "/tmp/r.pdf"
    assert by["Are you legally authorized to work in the United States?"].value == "Yes"
    assert by["Will you require sponsorship for employment visa status?"].value == "No"
    assert by["Will you require sponsorship for employment visa status?"].sensitive == "sponsorship"
    assert by["How did you hear about this job?"].source == "saved"
    assert by["Gender"].value == "I don't wish to answer" and by["Gender"].sensitive == "demographic"
    assert by["I certify that the information above is true"].status == "ask"
    assert by["Why do you want to work at Acme?"].status == "ask"   # no model: left for you
    assert by["Expected salary"].status == "ask" and by["Expected salary"].sensitive == "salary"


def test_model_drafts_are_never_sure_for_free_text(tmp_path):
    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})
        body = json.loads(req.content)
        qid = body["messages"][1]["content"].split("QUESTIONS:\n")[1].split(":")[0]
        return httpx.Response(200, json={"message": {"content": json.dumps(
            {"answers": {qid: {"answer": "I like the analytics team's work on pricing.", "sure": True}}})}})
    o = Ollama("http://x", client=httpx.Client(transport=httpx.MockTransport(handler)))
    [a] = decide([F("Why do you want to work here?", "textarea")], APP, SavedAnswers(tmp_path / "a.json"),
                 ollama=o, model="qwen2.5:7b")
    assert a.value.startswith("I like") and a.status == "ask" and a.source == "model"


# ---------- in a real (headless) browser ----------

def _browser_or_skip():
    try:
        from playwright.sync_api import sync_playwright
        p = sync_playwright().start()
        try:
            b = p.chromium.launch(channel="chrome", args=["--no-sandbox"])
        except Exception:
            b = p.chromium.launch(args=["--no-sandbox"])
        return p, b
    except Exception as e:
        pytest.skip(f"no browser available: {e}")


def test_fill_greenhouse_style_form_and_learn(tmp_path):
    from jobhunt.apply.fields import read_fields
    from jobhunt.apply.session import fill_page, learn

    p, b = _browser_or_skip()
    try:
        page = b.new_page()
        page.goto((FIX / "greenhouse_form.html").as_uri())
        fields = read_fields(page)
        labels = [f.label for f in fields]
        assert "First Name" in labels and "Gender" in labels and "Resume/CV" in labels
        resume = tmp_path / "resume.pdf"; resume.write_bytes(b"%PDF-1.4 fake")
        saved = SavedAnswers(tmp_path / "answers.json")
        answers = decide(fields, APP, saved, resume_pdf=str(resume))
        rep = fill_page(page, answers)
        assert page.input_value("#first_name") == "Alex"
        assert page.input_value("#email") == "alex@example.com"
        assert page.eval_on_selector("#q2", "e => e.options[e.selectedIndex].text") == "Yes"
        assert page.eval_on_selector("#q3", "e => e.options[e.selectedIndex].text") == "No"
        assert page.is_checked("input[value=d]")
        assert page.eval_on_selector("#resume", "e => e.files.length") == 1
        assert not page.is_checked("#certify")                      # legal: left for you
        assert page.locator(".jh-note").count() >= 2                # highlighted
        assert page.get_attribute("body", "data-submitted") is None  # never submitted
        assert {"sponsorship", "demographic", "legal"} <= set(rep.sensitive)
        asked = {x["label"] for x in rep.ask}
        assert "Why do you want to work at Acme?" in asked
        # you answer a question; it's remembered next time
        page.fill("#q4", "Your pricing team's work is the kind of analysis I want to do.")
        page.fill("#q5", "A friend")
        assert learn(page, answers, saved) == 2
        again = SavedAnswers(tmp_path / "answers.json")
        assert again.get("How did you hear about this job?") == "A friend"
    finally:
        b.close(); p.stop()


def test_apply_session_end_to_end(tmp_path):
    _p, _b = _browser_or_skip(); _b.close(); _p.stop()
    from jobhunt import db, pipeline
    from jobhunt.models import Job
    (tmp_path / "resume.txt").write_text((FIX / "sample_resume.txt").read_text())
    cfg = {"resume": str(tmp_path / "resume.txt"), "database": str(tmp_path / "jobs.db"), "profile": {},
           "applicant": {"work_authorized": True, "needs_sponsorship": False}, "deep": {}, "tailor": {}}
    conn = db.connect(cfg["database"])
    url = (FIX / "greenhouse_form.html").as_uri()
    db.upsert_jobs(conn, [Job("greenhouse", "acme", "5", "Data Analyst", "Chicago", url, url, "SQL")])
    s = pipeline.start_apply(conn, cfg, "greenhouse:acme:5", headless=True)
    assert s.ready.wait(60)
    rep = s.report
    assert rep.error is None and rep.filled >= 5     # name and email came from the resume
    assert any(a["label"].startswith("Why do you want") for a in rep.ask)
    pipeline.finish_apply(conn, s, submitted=True)
    assert db.get(conn, "greenhouse:acme:5")["status"] == "applied"
    assert db.application(conn, "greenhouse:acme:5")["state"] == "submitted"
    assert s.submit_clicked is False


def test_applicant_profile_from_resume(tmp_path):
    from jobhunt import pipeline
    (tmp_path / "resume.txt").write_text((FIX / "sample_resume.txt").read_text())
    app = pipeline.applicant_profile({"resume": str(tmp_path / "resume.txt"), "database": str(tmp_path / "j.db"),
                                      "applicant": {"phone": "555"}})
    assert app["full_name"] == "Alex Rivera" and app["email"] == "alex@example.com" and app["phone"] == "555"
    assert app["github"] == "https://github.com/example"
