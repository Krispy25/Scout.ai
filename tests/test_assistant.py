"""Ask Scout: the chat assistant. Ollama is mocked."""
import json

import yaml
from fastapi.testclient import TestClient

from jobhunt import assistant, db
from jobhunt.server import create_app
from test_server import make_config, home  # noqa: F401  (fixture)


class FakeOllama:
    def __init__(self, reply=None, up=True, model=True):
        self.reply, self.up, self.model, self.seen = reply, up, model, None

    def available(self):
        return self.up

    def has_model(self, m):
        return self.model

    def chat(self, model, messages, temperature=0.2):
        self.seen = messages
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def setup(home):
    cfg = make_config(home)
    conn = db.connect(home / "jobs.db")
    ids = [r[0] for r in conn.execute("SELECT id FROM jobs ORDER BY company")]
    return cfg, conn, yaml.safe_load(cfg.read_text()), ids


def test_reply_and_only_valid_actions(home):
    cfg, conn, c, (acme, globex) = setup(home)
    fake = FakeOllama({"reply": "Acme fits best [S1].", "actions": [
        {"type": "save_job", "job_id": acme},
        {"type": "save_job", "job_id": "greenhouse:made-up:999"},   # not a real job: dropped
        {"type": "delete_everything"},                              # not an action: dropped
        {"type": "search", "q": "data analyst", "remote": True},
        {"type": "add_title", "title": "data analyst"},             # already a title: dropped
        {"type": "add_title", "title": "marketing analyst"},
    ]})
    out = assistant.ask(fake, "m", conn, c, "resume text", "which job fits?", job_id=acme)
    assert out["reply"] == "Acme fits best." and not out["offline"] and out["answered"]
    assert out["sources"][0]["label"] == "Your board in Scout"   # citation markers become source links
    acts = out["actions"]
    assert [a["type"] for a in acts] == ["save_job", "search", "add_title"]
    save, search, add = acts
    assert save["confirm"] and save["method"] == "post" and save["url"] == f"/job/{acme}/status"
    assert save["fields"]["status"] == "saved" and "Data Analyst" in save["label"]
    assert not search["confirm"] and search["url"].startswith("/?") and "remote=true" in search["url"]
    assert add["confirm"] and add["fields"] == {"title": "marketing analyst"}
    # the model saw the jobs, the resume and the job being viewed
    system = fake.seen[0]["content"]
    assert acme in system and globex in system and "resume text" in system and "looking at this job" in system


def test_offline_falls_back_to_search(home):
    cfg, conn, c, _ = setup(home)
    out = assistant.ask(FakeOllama(up=False), "m", conn, c, "", "remote sql jobs")
    assert out["offline"] and "isn't running" in out["reply"]
    assert out["actions"][0]["type"] == "search" and "remote+sql+jobs" in out["actions"][0]["url"]
    out = assistant.ask(FakeOllama(model=False), "qwen", conn, c, "", "hi")
    assert "ollama pull qwen" in out["reply"]


def test_bad_model_reply_is_handled(home):
    cfg, conn, c, _ = setup(home)
    out = assistant.ask(FakeOllama(ValueError("not json")), "m", conn, c, "", "hi")
    assert "didn't give a usable answer" in out["reply"] and out["actions"] == []


def test_assistant_route_and_title_removal(home, monkeypatch):
    cfg, conn, c, (acme, _) = setup(home)
    fake = FakeOllama({"reply": "Sure.", "actions": [{"type": "remove_title", "title": "data analyst"}]})
    monkeypatch.setattr("jobhunt.server.Ollama", lambda url: fake)
    client = TestClient(create_app(cfg, schedule=False))
    r = client.post("/assistant", json={"message": "stop showing analyst jobs", "history": [{"role": "user", "content": "hi"}]})
    out = r.json()
    assert out["reply"] == "Sure." and out["actions"][0]["url"] == "/titles/remove"
    assert fake.seen[1] == {"role": "user", "content": "hi"} and fake.seen[-1]["content"] == "stop showing analyst jobs"
    client.post("/titles/remove", data={"title": "Data Analyst"})
    assert yaml.safe_load(cfg.read_text())["profile"]["target_titles"] == []
    # the page has the chat panel, and job pages tell it which job is open
    page = client.get(f"/job/{acme}").text
    assert 'id="ask"' in page and f'data-job="{acme}"' in page


def test_status_route_rejects_unknown_values(home):
    cfg, conn, c, (acme, _) = setup(home)
    client = TestClient(create_app(cfg, schedule=False))
    r = client.post(f"/job/{acme}/status", data={"status": "deleted"}, follow_redirects=False)
    assert r.status_code == 400


def test_ready_check_and_slow_model(home, monkeypatch):
    cfg, conn, c, _ = setup(home)
    fake = FakeOllama(model=False)
    monkeypatch.setattr("jobhunt.server.Ollama", lambda url: fake)
    client = TestClient(create_app(cfg, schedule=False))
    r = client.get("/assistant/ready").json()
    assert not r["ready"] and "ollama pull" in r["why"]
    fake.model = True
    assert client.get("/assistant/ready").json() == {"ready": True, "why": ""}
    # a model that times out gets a plain message, not silence
    import httpx
    fake.reply = httpx.ReadTimeout("read timed out")
    out = client.post("/assistant", json={"message": "hi"}).json()
    assert out["offline"] and "took too long" in out["reply"]


def test_status_says_when_restart_needed(home, monkeypatch):
    cfg, conn, c, _ = setup(home)
    client = TestClient(create_app(cfg, schedule=False))
    assert client.get("/status").json()["restart_needed"] is False
    monkeypatch.setattr("jobhunt.server._code_stamp", lambda: 9e12)  # code changed on disk
    assert client.get("/status").json()["restart_needed"] is True
