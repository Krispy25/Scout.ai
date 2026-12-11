# Scout gets better the more you use it

Plan written and built 2026-12-11. It follows [PLAN.md](PLAN.md), which made Ask
Scout answer from your own data and added the test set and the learned score.
This part closes the loop: what you do in Scout becomes the data that makes it
more accurate, with checks so a bad update can't make it worse.

## Summary

- **Scout keeps a private log of what you do.** Each save, apply and hide is
  stored with the score and board position the job had at that moment. Each
  Ask Scout answer can be rated **Good answer** or **Wrong** (with the right
  answer, if you want). Fields you fix on a filled application are counted.
  All of it stays in `jobs.db` on your computer.
- **The score retrains itself, but only switches when it wins.** With
  "Learn from my choices" on (Settings, step 7), Scout trains a new score after
  a search once 10 more jobs are marked. It uses the new one only if it ranks
  jobs it has never seen better than the fixed formula, and no worse than the
  learned score in use. Every version is kept; `learn --rollback` goes back one.
  If the score in use starts losing to the fixed formula, Scout goes back to the
  formula by itself.
- **Your ratings become test questions.** `python -m jobhunt eval --mine`
  replays every answer you rated: good answers must keep finding the passage
  they cited, wrong ones should now contain your correction.
- **Accuracy is tracked over time.** `python -m jobhunt progress` (and the
  "Getting better" panel on the To do page) shows, week by week, how often a
  top-10 job was one you kept, how well the score separated keepers from hidden
  jobs, how many Ask Scout answers you rated good, and how many form fields you
  had to fix. Every `eval` run is stored and compared with the last one, and a
  drop is printed as "WORSE THAN LAST TIME".

## 1. Signals (what Scout learns from)

| You do | Scout stores | Used for |
| --- | --- | --- |
| Save, apply, hide (dashboard or Claude) | job, choice, score and rank shown then, the pass-1 numbers | training labels, weekly accuracy |
| Auto mode applies | the same, marked `auto` | nothing: auto mode's own picks would teach the score to trust itself |
| Move a job back to New | the change | un-labels that job (your latest choice counts) |
| Good answer / Wrong under an Ask Scout answer | question, job on screen, passages sent and cited, reply, model, time, your rating and correction | your own test set, weekly answer quality |
| Fix a field Scout filled on a form | fields Scout was sure of, and how many you changed | weekly form accuracy |

Tables: `events`, `ask_turns`, `metrics` (in `jobs.db`). Unrated Ask Scout
questions are trimmed to the newest 2,000. `learning.log: false` stops logging
questions. `python -m jobhunt progress --forget` deletes the whole log (jobs,
statuses and scores stay).

A job's features are saved when you mark it, so a job whose posting later
changed (and whose score was cleared) still counts. The training feature for the
fixed formula now reads `score_details.formula_score` when the learned score is
on, so a learned score never trains on its own output.

## 2. Retraining with a guard (`feedback.retrain`)

1. **Enough data**: 30 marked jobs, at least 10 kept and 10 hidden; and at
   least 10 newly marked jobs since the last check (`learning.min_new_labels`).
2. **A fixed held-out part**: a quarter of your jobs, picked by job id, are
   never used to train a kept model. A job never changes sides, so every model
   is checked on jobs it has never seen, and old and new models can be compared
   fairly on the same jobs. The check waits until that part has at least 3
   kept and 3 hidden jobs.
3. **Promote only a winner**: the candidate must beat the fixed formula's AUC by
   `learning.margin` (0.01) and be no worse than the learned score in use
   (within 0.005).
4. **Retire a loser**: if the learned score in use falls below the formula by the
   margin (your taste changed, or the jobs did), Scout goes back to the formula.
5. **Keep everything**: every candidate is written to `scorer_history/vNNNN.json`
   with its numbers and verdict (promoted, kept, retired); the one in use is
   `learned_scorer.json`. Files are written whole or not at all.
   `learn --history` lists them, `learn --rollback` goes back one promoted
   version, then to the formula.
6. **Re-score**: when the score in use changes and `scoring.learned` is on, the
   board is re-scored in the same run.

The Settings switch sets both `learning.auto` (retrain after each search) and
`scoring.learned` (use the winner). Both are off by default.

## 3. Your own test set (`eval --mine`)

| Rated | Checked without a model | Checked with `--model` |
| --- | --- | --- |
| Good answer | the passage it cited is still among those sent (`kept_sources`) | still answered, with the same numbers (`still_good`) |
| Wrong, with a correction | the passages contain the correction's numbers or words (`reachable`) | the new answer contains them (`fixed`) |
| Wrong, no correction | listed as open | listed as open |

Questions about a job that's gone, or citing a resume section that changed, are
marked out of date rather than failed. Replays are not logged, so they don't
rate themselves. These questions hold your real data, so they live only in your
`jobs.db`, never in the repo; the made-up `eval/golden.jsonl` stays the shared
test set.

## 4. Tracking and regressions

- `python -m jobhunt eval` (with config.yaml present) stores each run in
  `metrics` and compares it with the last run of the same model and search mode.
  Limits: retrieval hit and recall may drop 0.02, MRR 0.03, accuracy 0.03,
  false refusals may rise 0.05, made-up answers may not rise at all, p95
  latency may not grow by half.
- `eval --mine` does the same for your own questions.
- Every retrain is stored too, so `progress` shows the trend.
- The test suite still enforces retrieval hit 0.95 on the made-up set, and
  `tests/test_feedback.py` covers logging, labels, promotion, rollback,
  retiring, replay and the settings switch.

## What you run on your computer

```bash
./start.sh                                  # restart Scout to load the new code
# Settings > 7. Learn from my choices > on (or leave it off and run learn by hand)
python -m jobhunt progress                  # any time
python -m jobhunt eval --model qwen2.5:7b   # after updating Scout or changing models
python -m jobhunt eval --mine --model qwen2.5:7b   # once you've rated some answers
python -m jobhunt learn --history           # see each learned score
python -m jobhunt learn --rollback          # if the board feels worse
```

## Not built yet (next)

- Use the deep score (pass 2) as a training feature once enough jobs have one.
- Let a wrong-rated answer tune Ask Scout itself: for example, add the
  passages that held the correction to the question's search, or loosen the
  number check when your corrections show it refusing right answers.
- Learn titles you keep searching for and suggest them (PLAN.md part 5).
- Show the weekly trend as a small chart on the To do page.
