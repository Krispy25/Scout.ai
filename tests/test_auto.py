from pathlib import Path

import pytest

from jobhunt import auto, db
from jobhunt.apply.session import FillReport
from jobhunt.models import Job

FIX = Path(__file__).parent / "fixtures"


def setup(tmp_path, jobs, auto_cfg):
    (tmp_path / "resume.txt").write_text((FIX / "sample_resume.txt").read_text())
    (tmp_path / "resume.pdf").write_bytes(b"%PDF-1.4 fake")
    cfg = {"resume": str(tmp_path / "resume.txt"), "database": str(tmp_path / "jobs.db"), "profile": {},
           "output": str(tmp_path / "applications"), "deep": {}, "tailor": {"reword": False},
           "applicant": {}, "auto": auto_cfg}
    conn = db.connect(cfg["database"])
    db.upsert_jobs(conn, jobs)
    for j, s in zip(jobs, [95, 90, 88, 70][: len(jobs)]):
        db.save_score(conn, j.id, s, {})
    conn.commit()
    return conn, cfg


def job(n, url, source="greenhouse", **kw):
    return Job(source, "acme", str(n), f"Data Analyst {n}", "Chicago", url, url, "SQL and Tableau", **kw)


def test_why_not_rules():
    assert auto.why_not(None)
    assert "CAPTCHA" in auto.why_not(FillReport(url="x", filled=5, captcha=True))
    assert "work authorization" in auto.why_not(FillReport(url="x", filled=5, sensitive=["sponsorship"]))
    assert "need you" in auto.why_not(FillReport(url="x", filled=5, ask=[{"label": "Why?", "reason": "", "required": True}]))
    assert auto.why_not(FillReport(url="x", filled=5)) is None


def test_off_by_default(tmp_path):
    conn, cfg = setup(tmp_path, [job(1, "https://x")], {})
    rep = auto.run(conn, cfg)
    assert rep.skipped_reason == "auto mode is off" and not rep.sent


def test_candidates_skip_scraped_low_and_applied(tmp_path):
    jobs = [job(1, "u"), job(2, "u", source="jobspy", extra={"manual_apply": True}), job(3, "u"), job(4, "u")]
    conn, cfg = setup(tmp_path, jobs, {"enabled": True})
    db.set_status(conn, jobs[2].id, "applied")
    ids = [r["id"] for r in auto.candidates(conn, 85)]
    assert ids == [jobs[0].id]   # 2 is scraped, 3 applied, 4 scores 70


def _browser_or_skip():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            try:
                p.chromium.launch(channel="chrome", args=["--no-sandbox"]).close()
            except Exception:
                p.chromium.launch(args=["--no-sandbox"]).close()
    except Exception as e:
        pytest.skip(f"no browser: {e}")


def fake_pdf(tex_path, timeout=180):
    pdf = Path(tex_path).with_suffix(".pdf")
    pdf.write_bytes(b"%PDF-1.4 fake")
    return pdf


def test_auto_sends_simple_form_and_queues_the_rest(tmp_path, monkeypatch):
    _browser_or_skip()
    from jobhunt import render
    monkeypatch.setattr(render, "compile_pdf", fake_pdf)
    simple = (FIX / "simple_form.html").as_uri()
    gh = (FIX / "greenhouse_form.html").as_uri()
    conn, cfg = setup(tmp_path, [job(1, simple), job(2, gh)], {"enabled": True, "min_score": 85, "daily_cap": 5})
    rep = auto.run(conn, cfg, headless=True)
    assert rep.sent == ["greenhouse:acme:1"]
    assert [j for j, _ in rep.queued] == ["greenhouse:acme:2"]
    assert db.get(conn, "greenhouse:acme:1")["status"] == "applied"
    q = auto.queue(conn)
    assert [r["id"] for r in q] == ["greenhouse:acme:2"] and "needs you" in q[0]["app_note"]
    assert auto.sent_today(conn) == 1
    s = auto.summary(conn)
    assert s["sent_auto"] == 1 and s["waiting"] == 1
    assert "Data Analyst 1" in auto.summary_text(s)
    # nothing new to do on the next run; the cap counts what was sent
    rep2 = auto.run(conn, cfg, headless=True)
    assert rep2.sent == [] and rep2.queued == []


def test_daily_cap(tmp_path):
    conn, cfg = setup(tmp_path, [job(1, "u")], {"enabled": True, "daily_cap": 1})
    db.set_application_state(conn, "greenhouse:acme:1", "submitted", "auto: sent by auto mode")
    rep = auto.run(conn, cfg)
    assert "cap" in rep.skipped_reason
