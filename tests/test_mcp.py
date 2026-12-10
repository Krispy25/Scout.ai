"""The optional Claude connection: mcp_tools.py and the real MCP server over stdio."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from jobhunt import pipeline, render
from jobhunt.mcp_tools import ScoutTools
from test_jobhunt import PROFILE, RESUME, mock_client

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def tools(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "tectonic_path", lambda: None)  # no PDF build in tests
    (tmp_path / "resume.txt").write_text(RESUME)
    cfg = {"sources": {"greenhouse": ["acme"], "lever": ["globex"], "ashby": ["initech"]},
           "profile": PROFILE, "scoring": {"embeddings": "tfidf"}, "deep": {}, "tailor": {"reword": False},
           "resume": str(tmp_path / "resume.txt"), "database": str(tmp_path / "jobs.db"),
           "output": str(tmp_path / "applications")}
    t = ScoutTools(cfg, client=mock_client())
    t.refresh_jobs()
    return t


def test_refresh_search_and_get(tools):
    jobs = tools.search_jobs(limit=10)
    assert len(jobs) == 3 and jobs[0]["fast_score"] >= jobs[-1]["fast_score"]
    assert [j["title"] for j in tools.search_jobs(text="analyst")] == ["Data Analyst"]
    job = tools.get_job(jobs[0]["id"])
    assert job["description"] and job["review"] is None and job["application"] is None
    assert job["open_in_scout"].startswith("http://localhost:8765/job/")
    with pytest.raises(ValueError):
        tools.get_job("nope")
    with pytest.raises(ValueError):
        tools.search_jobs(status="maybe")


def test_profile_has_bullet_ids(tools):
    prof = tools.get_profile()
    assert prof["bullets_by_id"] and all(k.startswith("b") for k in prof["bullets_by_id"])
    assert "Python" in prof["resume_text"] and prof["level"] == "entry"


def test_claude_review_ranks_and_status_hides(tools):
    last = tools.search_jobs()[-1]["id"]
    tools.save_review(last, 97, "Strong fit", ["SQL"], ["dbt"], ["Tableau work"])
    top = tools.search_jobs()
    assert top[0]["id"] == last and top[0]["review_score"] == 97
    assert tools.get_job(last)["review"]["model"] == "claude"
    with pytest.raises(ValueError):
        tools.save_review(last, 140, "x")
    tools.set_job_status(last, "hidden")
    assert last not in [j["id"] for j in tools.search_jobs()]
    assert last in [j["id"] for j in tools.search_jobs(status="hidden")]


def test_tailor_with_claude_rewrites_blocks_invented(tools):
    job_id = tools.search_jobs(text="analyst")[0]["id"]
    bullets = tools.get_profile()["bullets_by_id"]
    bid, text = next(iter(bullets.items()))
    other = list(bullets)[1]
    out = tools.tailor_resume(job_id, {
        bid: text.rstrip(".") + ", for the analytics team",          # safe reword
        other: bullets[other] + " using Kubernetes across 40 teams",  # invents a skill and a number
    })
    assert out["changes_applied"] >= 1 and out["pdf"] is None
    blocked = {b["where"]: b["why"] for b in out["blocked_rewrites"]}
    assert f"bullet {other}" in blocked
    folder = Path(out["folder"])
    assert "Reworded by Claude" in (folder / "changes.md").read_text()
    assert ", for the analytics team" in (folder / "resume.tex").read_text()
    assert tools.get_job(job_id)["application"]["state"] == "tailored"


def test_brain_claude_skips_local_review(tools):
    done, problem = pipeline.deep(tools.conn, {**tools.cfg, "brain": "claude"}, RESUME, ollama=None)
    assert done == 0 and "Claude" in problem


def test_mcp_server_over_stdio(tools, tmp_path):
    """Start the real server the way Claude does and talk JSON-RPC to it."""
    pytest.importorskip("mcp")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(tools.cfg))
    proc = subprocess.Popen(
        [sys.executable, "-m", "jobhunt.mcp_server", "--config", str(cfg_path)],
        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def recv(want_id):
        while True:
            line = proc.stdout.readline()
            assert line, proc.stderr.read()
            msg = json.loads(line)
            if msg.get("id") == want_id:
                return msg

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}})
        init = recv(1)["result"]
        assert init["serverInfo"]["name"] == "scout" and "Scout" in init.get("instructions", "")
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in recv(2)["result"]["tools"]}
        assert names == {"refresh_jobs", "search_jobs", "get_job", "get_profile", "save_review",
                         "set_job_status", "tailor_resume"}
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "search_jobs", "arguments": {"limit": 2}}})
        res = recv(3)["result"]
        assert not res.get("isError") and "Data Scientist I" in json.dumps(res)
        send({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
              "params": {"name": "get_job", "arguments": {"job_id": "nope"}}})
        assert recv(4)["result"].get("isError") is True
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=5)


def test_claude_setup_prints_working_settings(capsys, tmp_path):
    from jobhunt import cli
    assert cli.main(["-c", str(tmp_path / "config.yaml"), "claude-setup"]) == 0
    out = capsys.readouterr().out
    snippet = json.loads(out[out.index("{"): out.index("\nClaude Code")])
    scout = snippet["mcpServers"]["scout"]
    assert scout["args"][:2] == ["-m", "jobhunt.mcp_server"] and scout["env"]["PYTHONPATH"] == str(ROOT)
    assert "claude mcp add scout" in out
