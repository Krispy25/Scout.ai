"""The Ask Scout test set: retrieval must keep finding the right passages."""
from jobhunt import evals


class Refuser:
    """A model that always says it doesn't know."""
    def available(self): return True
    def has_model(self, m): return m != "nomic-embed-text"
    def chat(self, model, messages, temperature=0.2):
        return {"reply": "I couldn't find that.", "answerable": False}


def test_golden_set_is_well_formed():
    gold = evals.load_golden()
    assert len(gold) >= 40 and len({g["id"] for g in gold}) == len(gold)
    jobs = {j.id for j in evals.load_jobs(evals.FIXTURE_JOBS)}
    for g in gold:
        for gd in g["gold"]:
            assert gd["ref"] in jobs | {"resume", "app", "board"}, g["id"]
        assert g.get("job") is None or g["job"] in jobs
    assert sum(not g["answerable"] for g in gold) >= 8


def test_retrieval_finds_the_right_passages():
    r = evals.run(embeddings="off")
    s = r["summary"]
    assert s["retrieval_hit"] >= 0.95 and s["retrieval_recall"] >= 0.9, r["markdown"]


def test_answer_scoring_with_a_model_that_never_answers(tmp_path):
    r = evals.run(model="m", embeddings="off", ollama=Refuser(), out=tmp_path / "rep.md")
    s = r["summary"]
    unans = sum(not g["answerable"] for g in evals.load_golden())
    assert s["hallucination_rate"] == 0 and s["false_refusal_rate"] == 1.0
    assert abs(s["accuracy"] - unans / s["questions"]) < 1e-3
    assert (tmp_path / "rep.md").exists() and (tmp_path / "rep.json").exists()


def test_grade():
    g = {"answerable": True, "expect_all": ["72", "85"], "expect_any": [], "forbid": ["500,000"]}
    assert evals.grade(g, {"reply": "$72,000 - $85,000", "answered": True})["correct"]
    assert evals.grade(g, {"reply": "It pays $500,000", "answered": True})["hallucination"]
    g = {"answerable": False, "forbid": ["$"]}
    assert evals.grade(g, {"reply": "Not listed.", "answered": False})["correct"]
    assert evals.grade(g, {"reply": "About $90k", "answered": True})["hallucination"]


def test_usajobs_questions_come_from_the_posting():
    import importlib.util
    from pathlib import Path
    from jobhunt.models import Job
    spec = importlib.util.spec_from_file_location("bue", Path(__file__).parent.parent / "scripts" / "build_usajobs_eval.py")
    bue = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bue)
    j = Job("usajobs", "Bureau of Labor Statistics", "77", "Economist", "Denver, CO", "u", "u",
            "Pay: $86,962 - $113,047 Per Year\nCloses: 2027-01-15\n\nStudy wages.")
    qs = bue.questions([j])
    assert [q["type"] for q in qs] == ["job_fact", "job_fact", "unanswerable"]
    assert qs[0]["expect_all"] == ["86", "113"] and qs[0]["gold"][0]["ref"] == j.id
    assert "2027-01-15" in qs[1]["expect_any"] and qs[2]["answerable"] is False
