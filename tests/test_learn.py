"""Training the pass-1 score on good/bad fits (synthetic data, no network)."""
import csv
import json
import random

from jobhunt import cli, db, learn, pipeline
from jobhunt.models import Job
from test_server import RESUME

SKILLS = ["python", "sql", "tableau", "java", "react", "aws", "docker", "kubernetes", "spark", "excel",
          "pytorch", "go", "rust", "airflow", "snowflake", "node.js"]


def _pairs(path, n=240, seed=3):
    rnd = random.Random(seed)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["resume_text", "job_description_text", "label"])
        for i in range(n):
            have = rnd.sample(SKILLS, 5)
            good = rnd.random() < 0.5
            need = rnd.sample(have, 3) if good else rnd.sample([s for s in SKILLS if s not in have], 3)
            resume = f"Engineer {i}\nSKILLS\n" + ", ".join(have) + "\nBuilt things with " + " and ".join(have)
            job = (f"Engineer role {i}\nRequirements:\n" + "\n".join(f"- {s}" for s in need)
                   + "\nWe work on " + rnd.choice(["payments", "games", "health", "retail"]))
            label = "Good Fit" if good else rnd.choice(["No Fit", "Potential Fit"])
            w.writerow([resume, job, label])


def test_learns_from_labelled_pairs(tmp_path):
    p = tmp_path / "pairs.csv"
    _pairs(p)
    X, y, ids = learn.labels_from_pairs(p)
    assert len(X) == len(y) and 0 < sum(y) < len(y) and len(X[0]) == len(learn.FEATURES)
    res = learn.evaluate(X, y, ids)
    assert res["ok"] and res["auc_learned"] > 0.8 and res["model"]["n"] == len(X)
    assert 0 <= learn.predict(res["model"], X[0]) <= 1


def test_auc():
    assert learn.auc([1, 1, 0, 0], [0.9, 0.8, 0.2, 0.1]) == 1.0
    assert learn.auc([1, 0], [0.5, 0.5]) == 0.5


def test_board_labels_and_learned_scores_in_pipeline(tmp_path):
    conn = db.connect(tmp_path / "jobs.db")
    jobs = [Job("greenhouse", "co", str(i), "Data Analyst", "Chicago, IL", f"https://x/{i}", f"https://x/{i}",
                "Requirements:\n- SQL\n- Tableau" if i % 2 else "Requirements:\n- Kubernetes\n- Rust\n- Go") for i in range(40)]
    db.upsert_jobs(conn, jobs)
    cfg = {"profile": {"level": "entry", "years_experience": 1}, "scoring": {"embeddings": "tfidf"},
           "database": str(tmp_path / "jobs.db")}
    pipeline.score(conn, cfg, RESUME)
    for i, j in enumerate(jobs):
        db.set_status(conn, j.id, "saved" if i % 2 else "hidden")
    X, y, ids = learn.labels_from_board(conn)
    assert len(y) == 40 and sum(y) == 20 and learn.enough(y) is None
    assert "needs at least" in learn.enough(y[:5])
    res = learn.evaluate(X, y, ids)
    learn.model_path(cfg).write_text(json.dumps(res["model"]))
    assert learn.load(cfg) is None            # off until scoring.learned: true
    cfg["scoring"]["learned"] = True
    n, backend = pipeline.score(conn, cfg, RESUME, rescore_all=True)
    assert backend.endswith("+learned")
    row = db.get(conn, jobs[1].id)
    assert "formula_score" in json.loads(row["score_details"]) and row["score"] > db.get(conn, jobs[0].id)["score"]


def test_learn_command_with_pairs(tmp_path, capsys):
    p = tmp_path / "pairs.csv"
    _pairs(p)
    assert cli.main(["learn", "--pairs", str(p)]) == 0
    out = capsys.readouterr().out
    assert "fixed formula:  AUC" in out and "learned score:  AUC" in out
