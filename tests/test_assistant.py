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


# ---------- speed: streaming, shorter prompt, one index per database ----------

class StreamingOllama(FakeOllama):
    """Writes its JSON a few characters at a time, like Ollama with stream: true."""

    def chat_stream(self, model, messages, temperature=0.2):
        self.seen = messages
        text = json.dumps(self.reply)
        for i in range(0, len(text), 5):
            yield text[i:i + 5]


def test_partial_reply_reads_unfinished_json():
    assert assistant.partial_reply('{"rep') == ""
    assert assistant.partial_reply('{"reply": "Acme fits') == "Acme fits"
    assert assistant.partial_reply('{"reply": "Acme fits best [S') == "Acme fits best"
    assert assistant.partial_reply('{"reply": "Acme [S1]. Line\\nTwo \\"quoted\\" \\u00e9", "sources"') == \
        'Acme. Line\nTwo "quoted" é'
    assert assistant.partial_reply('{"reply": "half an escape \\') == "half an escape "


def test_stream_shows_drafts_then_the_checked_answer(home):
    cfg, conn, c, (acme, globex) = setup(home)
    fake = StreamingOllama({"reply": "Acme fits best because it asks for SQL and Tableau [S1].", "sources": ["S1"],
                            "answerable": True, "actions": [{"type": "save_job", "job_id": acme}]})
    events = list(assistant.ask_stream(fake, "m", conn, c, "resume text", "which job fits?"))
    partial = [e["text"] for e in events if e["type"] == "partial"]
    assert len(partial) > 3 and partial[-1].startswith("Acme fits best because")
    assert all("[S" not in t for t in partial)
    done = events[-1]
    assert done["type"] == "done" and done["reply"] == "Acme fits best because it asks for SQL and Tableau."
    assert done["actions"][0]["type"] == "save_job" and done["turn_id"]
    # a reply with a number no source has is still replaced after the draft was shown
    fake = StreamingOllama({"reply": "Acme pays $500k [S1].", "sources": ["S1"], "answerable": True})
    events = list(assistant.ask_stream(fake, "m", conn, c, "", "what does acme pay?"))
    assert any("500k" in e.get("text", "") for e in events if e["type"] == "partial")
    assert events[-1]["reply"] == assistant.CANT_CONFIRM


def test_stream_errors_and_models_without_streaming(home):
    cfg, conn, c, _ = setup(home)

    class Broken(StreamingOllama):
        def chat_stream(self, model, messages, temperature=0.2):
            yield '{"reply": "Half'
            raise TimeoutError("timed out")
    events = list(assistant.ask_stream(Broken({}), "m", conn, c, "", "hi"))
    assert events[-1]["offline"] and "took too long" in events[-1]["reply"]
    events = list(assistant.ask_stream(FakeOllama({"reply": "Hello!"}), "m", conn, c, "", "hi"))
    assert [e["type"] for e in events] == ["done"] and events[0]["reply"] == "Hello!"
    events = list(assistant.ask_stream(FakeOllama(up=False), "m", conn, c, "", "remote jobs"))
    assert events[-1]["offline"] and events[-1]["actions"][0]["type"] == "search"


def test_shorter_prompt(home):
    cfg, conn, c, (acme, _) = setup(home)
    fake = FakeOllama({"reply": "Hi."})
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " + "x" * 3000} for i in range(10)]
    assistant.ask(fake, "m", conn, c, "resume text", "and the next one?", history=history, job_id=acme)
    assert len(fake.seen) == 1 + assistant.HISTORY_TURNS + 1
    assert all(len(m["content"]) <= assistant.HISTORY_CHARS for m in fake.seen[1:-1])
    assert fake.seen[1]["content"].startswith("turn 6")
    sources = fake.seen[0]["content"].split("SOURCES", 1)[1]
    assert sources.count("[S") <= assistant.MAX_SOURCES and "resume text" in sources


def test_stream_route(home, monkeypatch):
    cfg, conn, c, (acme, _) = setup(home)
    fake = StreamingOllama({"reply": "Acme fits best [S1].", "sources": ["S1"], "answerable": True})
    monkeypatch.setattr("jobhunt.server.Ollama", lambda url: fake)
    client = TestClient(create_app(cfg, schedule=False))
    r = client.post("/assistant/stream", json={"message": "which job fits?", "job_id": acme})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in r.text.splitlines() if line]
    assert events[0]["type"] == "partial" and events[-1]["type"] == "done"
    assert events[-1]["reply"] == "Acme fits best."


def test_index_is_reused_across_connections_and_query_embedded_once(home):
    from jobhunt import rag
    cfg, conn, c, _ = setup(home)

    class Emb:
        model = "nomic-embed-text"
        calls = 0

        def docs(self, chunks):
            return [[1.0, 0.0] for _ in chunks]

        def query(self, text):
            Emb.calls += 1
            return [1.0, 0.0]
    rag._CACHE.clear()
    emb = Emb()
    first = rag.build(db.connect(home / "jobs.db"), "resume text", assistant.APP_FACTS, emb)
    again = rag.build(db.connect(home / "jobs.db"), "resume text", assistant.APP_FACTS, emb)
    assert first is again                        # a new connection to the same file reuses the index
    assistant.gather(db.connect(home / "jobs.db"), c, "resume text", "remote sql", None,
                     conn.execute("SELECT id FROM jobs LIMIT 1").fetchone()[0], emb)
    assert Emb.calls == 1                        # several searches, one embedding of the question


def test_ollama_chat_stream_reads_ndjson():
    import httpx
    from jobhunt.llm import Ollama
    lines = [{"message": {"content": '{"reply": '}, "done": False},
             {"message": {"content": '"Hi."}'}, "done": False},
             {"message": {"content": ""}, "done": True}]

    def handler(request):
        body = json.loads(request.content)
        assert body["stream"] is True and body["format"] == "json"
        return httpx.Response(200, text="\n".join(json.dumps(x) for x in lines) + "\n")
    o = Ollama("http://ollama.test", httpx.Client(transport=httpx.MockTransport(handler)))
    assert "".join(o.chat_stream("m", [{"role": "user", "content": "hi"}])) == '{"reply": "Hi."}'
