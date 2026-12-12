"""Ask me first, cover letters and the Telegram link. No browser and no network:
a fake form session and a fake Telegram client. All data here is made up."""

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from jobhunt import approvals, auto, cover, db, telegram
from jobhunt.apply.answers import Answer
from jobhunt.apply.fields import Field
from jobhunt.apply.session import FillReport
from jobhunt.models import Job

FIX = Path(__file__).parent / "fixtures"


def fake_pdf(tex_path, timeout=180):
    pdf = Path(tex_path).with_suffix(".pdf")
    pdf.write_bytes(b"%PDF-1.4 fake")
    return pdf


@pytest.fixture(autouse=True)
def no_latex(monkeypatch):
    from jobhunt import render
    monkeypatch.setattr(render, "compile_pdf", fake_pdf)


def setup(tmp_path, mode="ask", **extra):
    (tmp_path / "resume.txt").write_text((FIX / "sample_resume.txt").read_text())
    cfg = {"resume": str(tmp_path / "resume.txt"), "database": str(tmp_path / "jobs.db"), "profile": {},
           "output": str(tmp_path / "applications"), "deep": {}, "tailor": {"reword": False},
           "applicant": {}, "auto": {"mode": mode, "min_score": 85, "daily_cap": 5, **extra}}
    conn = db.connect(cfg["database"])
    jobs = [Job("greenhouse", "acme", str(n), f"Data Analyst {n}", "Chicago", "https://example.test/apply",
                "https://example.test/apply", "SQL, Tableau and Python reporting") for n in (1, 2)]
    db.upsert_jobs(conn, jobs)
    for j, s in zip(jobs, (92, 88)):
        db.save_score(conn, j.id, s, {})
    conn.commit()
    return conn, cfg


def answers(why="I like building clear dashboards.", sure=True, extra_question=False, required_empty=False):
    a = [Answer(Field("1", "text", "First name", required=True), "Pat", "sure", "profile"),
         Answer(Field("2", "email", "Email", required=True), "pat@example.com", "sure", "profile"),
         Answer(Field("3", "file", "Resume", required=True), "/tmp/resume.pdf", "sure", "rule"),
         Answer(Field("4", "textarea", "Why this team?"), why, "sure" if sure else "ask", "model"),
         Answer(Field("5", "select", "Will you need sponsorship?", options=["Yes", "No"]), "No", "sure", "profile",
                sensitive="sponsorship")]
    if extra_question:
        a.append(Answer(Field("6", "text", "Portfolio link"), None, "ask", "none"))
    if required_empty:
        a.append(Answer(Field("7", "text", "Security clearance", required=True), None, "ask", "none"))
    for x in a:
        x._filled = x.value not in (None, "", [])
    return a


class FakeSession:
    """Stands in for ApplySession: 'fills' a form, records submit."""

    def __init__(self, ans, captcha=False, error=None, confirm="Thank you for applying!"):
        self.answers = ans
        self.ready = threading.Event()
        self.ready.set()
        self.submit_clicked = False
        self.submitted = False
        self.confirmation = None
        self.screenshot_path = None
        self.restored = {}
        self._confirm = confirm
        self.report = self._report(captcha, error)

    def _report(self, captcha=False, error=None):
        rep = FillReport(url="https://example.test/apply", answers=self.answers, captcha=captcha, error=error)
        for a in self.answers:
            if a.sensitive and a.sensitive not in rep.sensitive:
                rep.sensitive.append(a.sensitive)
            if a.sure and a._filled:
                rep.filled += 1
            else:
                rep.ask.append({"label": a.field.label, "reason": "", "required": a.field.required})
        return rep

    def set_answers(self, values, remember=True):
        assert remember is False          # approved one-job drafts never go into answers.json
        for i, v in values.items():
            a = self.answers[int(i)]
            a.value, a.status, a.source, a._filled = v, "sure", "approved", True
            self.restored[int(i)] = v
        self.report = self._report()
        return self.report

    def finish(self, submit=False, timeout=60):
        if submit:
            self.submitted = True
            self.submit_clicked = True
            self.confirmation = self._confirm
        return self.report


def starter(*sessions):
    it = iter(sessions)
    calls = []

    def start(conn, cfg, jid, ollama=None, headless=True):
        calls.append(jid)
        return next(it)
    start.calls = calls
    return start


class Notes:
    def __init__(self):
        self.asked, self.said = [], []

    def __call__(self, conn, cfg, approval_id=None, text=None):
        (self.asked.append(approval_id) if approval_id else self.said.append(text))


# ---------- modes ----------

def test_mode_reads_old_and_new_settings():
    assert approvals.mode({}) == "off"
    assert approvals.mode({"auto": {"enabled": True}}) == "auto"
    assert approvals.mode({"auto": {"enabled": True, "mode": "ask"}}) == "ask"
    assert approvals.mode({"auto": {"mode": False}}) == "off"     # yaml reads a bare off as False


def test_off_does_nothing(tmp_path):
    conn, cfg = setup(tmp_path, mode="off")
    rep = auto.run(conn, cfg, start=starter(), notify=Notes())
    assert rep.skipped_reason == "auto mode is off" and not rep.asked


def test_ask_mode_fills_then_asks_and_never_submits(tmp_path):
    conn, cfg = setup(tmp_path, mode="ask")
    s1, s2 = FakeSession(answers()), FakeSession(answers())
    notes = Notes()
    rep = auto.run(conn, cfg, start=starter(s1, s2), notify=notes)
    assert len(rep.asked) == 2 and not rep.sent and not s1.submitted and not s2.submitted
    assert notes.asked == rep.asked
    rows = approvals.pending(conn)
    assert {r["job_id"] for r in rows} == {"greenhouse:acme:1", "greenhouse:acme:2"}
    assert db.application(conn, "greenhouse:acme:1")["state"] == "asked"
    # a tailored resume and a cover letter were made for each
    folder = Path(db.application(conn, "greenhouse:acme:1")["folder"])
    assert (folder / "cover_letter.txt").exists()
    # the next run doesn't ask about the same jobs again
    assert auto.run(conn, cfg, start=starter(), notify=notes).asked == []


def test_auto_mode_asks_when_a_field_needs_a_look(tmp_path):
    conn, cfg = setup(tmp_path, mode="auto")
    clean = answers()[:4]                      # no sponsorship question, all sure
    unsure = answers(sure=False)
    notes = Notes()
    rep = auto.run(conn, cfg, start=starter(FakeSession(clean), FakeSession(unsure)), notify=notes)
    assert rep.sent == ["greenhouse:acme:1"] and len(rep.asked) == 1
    assert "Auto-apply sent" in notes.said[0]
    app = db.application(conn, "greenhouse:acme:1")
    assert app["state"] == "submitted" and app["how"] == "auto" and app["confirmation"]


def test_hard_stops_go_to_to_do(tmp_path):
    conn, cfg = setup(tmp_path, mode="ask")
    rep = auto.run(conn, cfg, start=starter(FakeSession(answers(), captcha=True),
                                            FakeSession(answers(required_empty=True))), notify=Notes())
    assert not rep.asked and len(rep.queued) == 2
    reasons = dict(rep.queued)
    assert "CAPTCHA" in reasons["greenhouse:acme:1"]
    assert "required field" in reasons["greenhouse:acme:2"]


def test_hard_stop_rules():
    assert approvals.hard_stop(None)
    assert "login" in approvals.hard_stop(FillReport(url="x", filled=0))
    legal = answers() + [Answer(Field("9", "checkbox", "I certify this is true", required=True), True, "sure",
                                "rule", sensitive="legal")]
    for a in legal:
        a._filled = True
    assert "certify" in approvals.hard_stop(FakeSession(legal).report)
    assert approvals.hard_stop(FakeSession(answers()).report) is None


def test_daily_cap_counts_requests_in_ask_mode(tmp_path):
    conn, cfg = setup(tmp_path, mode="ask", daily_cap=1)
    rep = auto.run(conn, cfg, start=starter(FakeSession(answers()), FakeSession(answers())), notify=Notes())
    assert len(rep.asked) == 1
    assert "cap" in auto.run(conn, cfg, start=starter(), notify=Notes()).skipped_reason


# ---------- your answer ----------

def _one(tmp_path, ans=None):
    conn, cfg = setup(tmp_path, mode="ask", daily_cap=1)
    auto.run(conn, cfg, start=starter(FakeSession(ans or answers())), notify=Notes())
    return conn, cfg, approvals.pending(conn)[0]


def test_apply_restores_approved_answers_and_submits(tmp_path):
    conn, cfg, row = _one(tmp_path)
    # the model words its draft differently the second time: the approved one goes back in
    again = FakeSession(answers(why="Something else entirely."))
    out = approvals.apply(conn, cfg, row["id"], row["nonce"], via="telegram", start=starter(again))
    assert out["state"] == "sent" and again.submitted
    assert again.restored == {3: "I like building clear dashboards."}
    app = db.application(conn, row["job_id"])
    assert app["state"] == "submitted" and app["how"] == "phone" and "Thank you" in app["confirmation"]
    assert db.get(conn, row["job_id"])["status"] == "applied"
    assert approvals.get(conn, row["id"])["state"] == "sent"
    # a second tap does nothing
    assert approvals.apply(conn, cfg, row["id"], row["nonce"], start=starter())["state"] == "refused"


def test_apply_refuses_when_the_form_changed(tmp_path):
    conn, cfg, row = _one(tmp_path)
    changed = FakeSession(answers(extra_question=True))
    out = approvals.apply(conn, cfg, row["id"], row["nonce"], start=starter(changed))
    assert out["state"] == "changed" and not changed.submitted
    assert db.application(conn, row["job_id"])["state"] == "queued"


def test_apply_refuses_a_captcha_on_the_second_visit(tmp_path):
    conn, cfg, row = _one(tmp_path)
    s = FakeSession(answers(), captcha=True)
    out = approvals.apply(conn, cfg, row["id"], row["nonce"], start=starter(s))
    assert out["state"] == "changed" and "CAPTCHA" in out["message"] and not s.submitted


def test_wrong_nonce_and_expired_are_refused(tmp_path):
    conn, cfg, row = _one(tmp_path)
    assert approvals.apply(conn, cfg, row["id"], "not-it", start=starter())["state"] == "refused"
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    conn.execute("UPDATE approvals SET expires_at=? WHERE id=?", (past, row["id"]))
    conn.commit()
    assert approvals.apply(conn, cfg, row["id"], row["nonce"], start=starter())["state"] == "refused"
    assert approvals.expire(conn) == [row["id"]]
    assert db.application(conn, row["job_id"])["state"] == "queued"


def test_skip_hides_the_job_and_teaches_the_score(tmp_path):
    conn, cfg, row = _one(tmp_path)
    out = approvals.skip(conn, row["id"], row["nonce"], via="telegram")
    assert out["state"] == "skipped"
    job = db.get(conn, row["job_id"])
    assert job["status"] == "hidden"
    assert approvals.rate_by_band(conn) == [{"band": "90+", "answered": 1, "applied": 0}]


def test_summary_hides_personal_values(tmp_path):
    conn, cfg, row = _one(tmp_path)
    s = approvals.summary_lines(conn, row)
    text = json.dumps(s)
    assert "pat@example.com" not in text and "Pat" not in text
    assert any("from your profile" in x for x in s["filled"])
    assert any("work authorization" in x for x in s["check"])
    assert any("dashboards" in x for x in s["filled"])          # a draft is shown so you can read it


# ---------- cover letters ----------

def test_cover_letter_drops_claims_not_on_the_resume():
    resume_text = "Built SQL reports and Tableau dashboards for 3 teams."
    ok = cover.check_sentence("I built SQL reports for 3 teams.", resume_text, {"sql", "tableau"}, {})
    bad = cover.check_sentence("I led Kubernetes migrations for 40 teams.", resume_text, {"sql", "tableau"}, {})
    assert ok is None and bad


# ---------- Telegram ----------

class FakeTG:
    def __init__(self):
        self.sent, self.edits, self.taps = [], [], []

    def send(self, chat_id, text, buttons=None):
        self.sent.append((str(chat_id), text, buttons))
        return len(self.sent)

    def edit(self, chat_id, message_id, text, buttons=None):
        self.edits.append((str(chat_id), message_id, text))

    def answer_tap(self, cid, text=""):
        self.taps.append(text)

    def me(self):
        return {"username": "made_up_scout_bot"}


def _tap(data, chat=111, user=111):
    return {"update_id": 1, "callback_query": {"id": "q", "data": data, "from": {"id": user},
                                               "message": {"message_id": 5, "chat": {"id": chat}}}}


def test_pairing_links_only_with_the_code(tmp_path):
    conn, cfg = setup(tmp_path)
    cfg["telegram"] = {"bot_token": "123:made-up"}
    tg = FakeTG()
    out = telegram.start_pairing(conn, cfg, tg)
    assert out["link"] == f"https://t.me/made_up_scout_bot?start={out['code']}"
    saved = []
    msg = lambda text, chat=222: {"update_id": 1, "message": {"text": text, "chat": {"id": chat, "type": "private"}}}
    assert telegram.handle(conn, cfg, msg("/start wrong"), tg, save_chat=saved.append, run_apply=None) == "ignored"
    assert telegram.handle(conn, cfg, msg(f"/start {out['code']}"), tg, save_chat=saved.append,
                           run_apply=None) == "linked"
    assert saved == ["222"]
    # the code works once
    assert telegram.handle(conn, cfg, msg(f"/start {out['code']}", 333), tg, save_chat=saved.append,
                           run_apply=None) == "ignored"


def test_taps_from_another_chat_are_ignored(tmp_path):
    conn, cfg, row = _one(tmp_path)
    cfg["telegram"] = {"bot_token": "123:made-up", "chat_id": "111"}
    ran = []
    tg = FakeTG()
    out = telegram.handle(conn, cfg, _tap(f"a:{row['id']}:{row['nonce']}", chat=999, user=999), tg,
                          save_chat=None, run_apply=lambda *a: ran.append(a))
    assert out == "ignored" and not ran and not tg.sent


def test_apply_tap_runs_the_application(tmp_path):
    conn, cfg, row = _one(tmp_path)
    cfg["telegram"] = {"bot_token": "123:made-up", "chat_id": "111"}
    ran = []
    tg = FakeTG()
    out = telegram.handle(conn, cfg, _tap(f"a:{row['id']}:{row['nonce']}"), tg, save_chat=None,
                          run_apply=lambda aid, nonce, done: ran.append((aid, nonce)))
    assert out == "apply:started" and ran == [(row["id"], row["nonce"])]
    # an old button with the wrong nonce does nothing
    assert telegram.handle(conn, cfg, _tap(f"a:{row['id']}:old"), tg, save_chat=None,
                           run_apply=lambda *a: ran.append(a)) == "apply:refused"
    assert len(ran) == 1


def test_skip_and_cover_taps(tmp_path):
    conn, cfg, row = _one(tmp_path)
    cfg["telegram"] = {"bot_token": "123:made-up", "chat_id": "111"}
    tg = FakeTG()
    assert telegram.handle(conn, cfg, _tap(f"c:{row['id']}:{row['nonce']}"), tg, save_chat=None,
                           run_apply=None) == "cover"
    assert "Dear Hiring Team" in tg.sent[-1][1]
    assert telegram.handle(conn, cfg, _tap(f"s:{row['id']}:{row['nonce']}"), tg, save_chat=None,
                           run_apply=None) == "skip:skipped"
    assert approvals.get(conn, row["id"])["state"] == "skipped"


def test_request_message_has_buttons_and_no_personal_values(tmp_path):
    conn, cfg, row = _one(tmp_path)
    text = telegram.request_text(conn, row)
    assert "Data Analyst" in text and "pat@example.com" not in text and "Nothing is sent until you tap Apply" in text
    datas = [b["callback_data"] for line in telegram.buttons(row) for b in line]
    assert datas == [f"a:{row['id']}:{row['nonce']}", f"s:{row['id']}:{row['nonce']}", f"c:{row['id']}:{row['nonce']}"]
    assert all(len(d.encode()) <= 64 for d in datas)     # Telegram's limit


def test_token_never_shows_in_errors():
    class Boom:
        def post(self, url, json=None):
            raise RuntimeError(f"connect failed for {url}")
    tg = telegram.Telegram("123:secret-made-up", client=Boom())
    with pytest.raises(telegram.TelegramError) as e:
        tg.me()
    assert "secret-made-up" not in str(e.value)


def test_server_routes(tmp_path):
    from fastapi.testclient import TestClient
    from jobhunt.server import create_app
    import yaml
    conn, cfg, row = _one(tmp_path)
    raw = {"resume": cfg["resume"], "database": cfg["database"], "output": cfg["output"],
           "auto": {"mode": "ask"}, "telegram": {"bot_token": "123:made-up", "chat_id": "111"}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(raw))
    c = TestClient(create_app(tmp_path / "config.yaml", schedule=False))
    r = c.get("/queue")
    assert r.status_code == 200 and "Ready for your" in r.text and "Data Analyst" in r.text
    r = c.get("/setup")
    assert "123:made-up" not in r.text and "Token saved" in r.text
    r = c.post(f"/approvals/{row['id']}/skip", data={"nonce": "wrong"}, follow_redirects=False)
    assert approvals.get(conn, row["id"])["state"] == "pending"
    r = c.post(f"/approvals/{row['id']}/skip", data={"nonce": row["nonce"]}, follow_redirects=False)
    assert r.status_code == 303 and approvals.get(conn, row["id"])["state"] == "skipped"
    r = c.post("/telegram/unlink", follow_redirects=False)
    assert yaml.safe_load((tmp_path / "config.yaml").read_text())["telegram"]["chat_id"] is None
