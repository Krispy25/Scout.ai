"""Decide what goes in each application field, and how sure we are.

Order of trust:
  1. your profile (config.yaml 'applicant') for the standard fields
  2. answers you gave before (answers.json, learned from your fixes)
  3. the local model, for the rest; free-text answers are always drafts

Each answer is "sure" (filled and left alone) or "ask" (filled if we have a
guess, and highlighted for you). Some questions are "sensitive": salary,
visa and sponsorship, demographic (EEO) questions, and legal statements you
certify. Those can still be filled from your profile, but auto mode never
submits a form that has one.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .fields import Field

log = logging.getLogger(__name__)


@dataclass
class Answer:
    field: Field
    value: str | list[str] | None      # None = leave empty
    status: str                        # "sure" | "ask"
    source: str                        # profile | saved | model | rule | cover | user | none
    sensitive: str | None = None       # salary | sponsorship | demographic | legal | None
    note: str = ""

    @property
    def sure(self) -> bool:
        return self.status == "sure"


def norm(label: str) -> str:
    s = re.sub(r"[^a-z0-9 ]+", " ", (label or "").lower())
    return re.sub(r"\s+", " ", s).strip()


# ---------- what kind of question is it ----------

SENSITIVE = [
    ("salary", r"salary|compensation|pay (?:range|expectation)|desired pay|expected pay|hourly rate"),
    ("sponsorship", r"sponsor|visa|work authori[sz]|authori[sz]ed to work|legally (?:eligible|authori)|"
                    r"right to work|citizenship|immigration|h ?1 ?b"),
    ("demographic", r"\bgender\b|\bsex\b|race|ethnic|hispanic|latin[oax]|veteran|disabilit|sexual orientation|"
                    r"transgender|pronoun|lgbt"),
    ("legal", r"certify|attest|acknowledge|i agree|consent|criminal|convicted|felony|background check|"
              r"drug (?:test|screen)|non ?compete|terms and conditions|privacy (?:policy|notice)"),
]


def sensitivity(label: str) -> str | None:
    s = label.lower()
    for kind, rx in SENSITIVE:
        if re.search(rx, s):
            return kind
    return None


# profile key -> label patterns
PROFILE_FIELDS = [
    ("first_name", r"^(?:legal )?first name|^given name|^preferred first name"),
    ("last_name", r"^(?:legal )?last name|^family name|^surname"),
    ("full_name", r"^(?:full |legal )?name$|^your name"),
    ("email", r"e ?mail"),
    ("phone", r"phone|mobile|cell"),
    ("linkedin", r"linkedin"),
    ("github", r"github"),
    ("website", r"website|portfolio|personal (?:site|url)|other url|^url"),
    ("location", r"^(?:current )?(?:location|city)|where are you (?:located|based)|^address"),
    ("current_company", r"current (?:company|employer)|^company$|most recent employer"),
    ("current_title", r"current (?:title|role|position)"),
    ("school", r"school|university|college|institution"),
    ("degree", r"^degree|highest (?:level of )?education|education level"),
    ("major", r"discipline|major|field of study|area of study"),
    ("graduation", r"graduat|expected (?:completion|grad)|completion date"),
    ("gpa", r"\bgpa\b|grade point"),
    ("years_experience", r"years of (?:professional |relevant )?experience"),
    ("pronouns", r"pronoun"),
    ("start_date", r"start date|earliest (?:start|available)|when can you start|availability"),
    ("referral_source", r"how did you hear|where did you (?:hear|find|learn)|^source$"),
]

YES = {"yes", "y", "true", "1"}
NO = {"no", "n", "false", "0"}


def _profile_value(app: dict, key: str) -> str | None:
    if key == "full_name":
        v = app.get("full_name") or " ".join(x for x in (app.get("first_name"), app.get("last_name")) if x)
        return v or None
    if key == "first_name" and not app.get("first_name") and app.get("full_name"):
        return app["full_name"].split()[0]
    if key == "last_name" and not app.get("last_name") and app.get("full_name"):
        return app["full_name"].split()[-1]
    v = app.get(key)
    return None if v in (None, "") else str(v)


def pick_option(options: list[str], want: str) -> str | None:
    """The option that means the same as `want` (exact, then yes/no, then contains)."""
    if not options or want is None:
        return None
    w = norm(str(want))
    for o in options:
        if norm(o) == w:
            return o
    if w in YES or w in NO:
        target = "yes" if w in YES else "no"
        for o in options:
            first = norm(o).split(" ")[0] if norm(o) else ""
            if first == target:
                return o
    hits = [o for o in options if w and (w in norm(o) or norm(o) in w)]
    return hits[0] if len(hits) == 1 else None


DECLINE = r"decline|don.?t wish|do not want|don.?t want|do not wish|prefer not|not to (?:answer|say|disclose)|choose not|rather not"


def _demographic(f: Field, app: dict) -> Answer:
    """EEO questions: by default pick 'I don't wish to answer' when it's offered."""
    eeo = app.get("eeo") or {}
    label = f.label.lower()
    key = next((k for k in ("gender", "race", "ethnicity", "hispanic", "veteran", "disability", "orientation")
                if k in label), None)
    want = eeo.get(key) if key else None
    if want and f.options:
        o = pick_option(f.options, want)
        if o:
            return Answer(f, o, "sure", "profile", "demographic")
    if f.options and eeo.get("default", "decline") == "decline":
        o = next((o for o in f.options if re.search(DECLINE, o.lower())), None)
        if o:
            return Answer(f, o, "sure", "rule", "demographic", "declined to answer")
    return Answer(f, None, "ask", "none", "demographic")


# ---------- saved answers ----------

class SavedAnswers:
    """answers.json: question -> your answer, learned from your fixes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.data: dict[str, str | list] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except ValueError:
                log.warning("%s isn't valid JSON; starting fresh", self.path)

    def get(self, label: str):
        return self.data.get(norm(label))

    def set(self, label: str, value) -> None:
        k = norm(label)
        if k and value not in (None, "", []):
            self.data[k] = value

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False, sort_keys=True), encoding="utf-8")


# ---------- the model, for everything else ----------

SYSTEM = """You fill in job applications for the candidate using ONLY facts from their resume and
profile. Never invent experience, numbers, employers or credentials. If the answer isn't in
the material, say so by setting "sure" to false. Reply with one JSON object and nothing else."""

PROMPT = """JOB: {title} at {company}
{job}

CANDIDATE PROFILE: {profile}

RESUME:
{resume}

Answer each question. For questions with options, the answer MUST be one of the options, copied
exactly. For open questions, write 2 to 4 honest sentences in first person.
Set "sure" to true only for short factual answers that the material states plainly.

QUESTIONS:
{questions}

Return JSON: {{"answers": {{"<question id>": {{"answer": "<text>", "sure": true|false}}, ...}}}}"""


def ask_model(ollama, model: str, fields: list[Field], job: dict, resume_text: str, app: dict) -> dict[str, dict]:
    if not fields:
        return {}
    qs = []
    for f in fields:
        opts = f" OPTIONS: {f.options}" if f.options else ""
        qs.append(f"{f.frame}-{f.jh}: {f.label} ({f.type}){opts}")
    reply = ollama.chat_json(model, SYSTEM, PROMPT.format(
        title=job.get("title", ""), company=job.get("company", ""), job=(job.get("description") or "")[:3000],
        profile=json.dumps({k: v for k, v in app.items() if k != "eeo"}), resume=resume_text[:5000],
        questions="\n".join(qs)))
    answers = reply.get("answers") or {}
    return answers if isinstance(answers, dict) else {}


# ---------- all together ----------

def decide(fields: list[Field], app: dict, saved: SavedAnswers, *, resume_pdf: str | None = None,
           cover_letter: str | None = None, job: dict | None = None, resume_text: str = "",
           ollama=None, model: str | None = None, cover_text: str | None = None) -> list[Answer]:
    out: list[Answer] = []
    for_model: list[Field] = []
    for f in fields:
        label = f.label or f.name
        kind = sensitivity(label)
        low = label.lower()

        if f.type == "file":
            if re.search(r"cover", low):
                out.append(Answer(f, cover_letter, "sure" if cover_letter else "ask", "rule" if cover_letter else "none",
                                  note="" if cover_letter else "no cover letter; attach one if you want"))
            elif re.search(r"resume|\bcv\b|curriculum|attach", low):
                out.append(Answer(f, resume_pdf, "sure" if resume_pdf else "ask", "rule" if resume_pdf else "none"))
            else:
                out.append(Answer(f, None, "ask", "none", note="unknown file upload"))
            continue

        if cover_text and f.type in ("textarea", "text") and re.search(r"cover letter|letter of interest", low):
            # the checked cover letter from the job's folder (cover.py)
            out.append(Answer(f, cover_text, "sure", "cover"))
            continue

        if kind == "demographic":
            out.append(_demographic(f, app))
            continue

        prev = saved.get(label)
        if prev not in (None, ""):
            v = prev
            if f.options and f.type in ("select", "radio", "combobox"):
                v = pick_option(f.options, prev if isinstance(prev, str) else prev[0])
            if v not in (None, ""):
                out.append(Answer(f, v, "sure", "saved", kind))
                continue

        if kind == "sponsorship":
            wants = "sponsor" in low or "visa" in low
            key = "needs_sponsorship" if wants else "work_authorized"
            pv = app.get(key)
            if pv is not None:
                yn = "Yes" if pv in (True, "yes", "Yes", "true") else "No"
                v = pick_option(f.options, yn) if f.options else yn
                if v:
                    out.append(Answer(f, v, "sure", "profile", kind))
                    continue
            out.append(Answer(f, None, "ask", "none", kind))
            continue

        if kind == "salary":
            pv = app.get("salary_expectation")
            out.append(Answer(f, str(pv) if pv else None, "sure" if pv else "ask", "profile" if pv else "none", kind))
            continue

        if kind == "legal":
            out.append(Answer(f, None, "ask", "none", kind, "read and answer this yourself"))
            continue

        matched = False
        for key, rx in PROFILE_FIELDS:
            if re.search(rx, low):
                pv = _profile_value(app, key)
                if pv is None:
                    break
                v = pick_option(f.options, pv) if f.options else pv
                if v:
                    out.append(Answer(f, v, "sure", "profile", kind))
                    matched = True
                break
        if matched:
            continue
        for_model.append(f)

    model_answers: dict = {}
    if for_model and ollama is not None and model:
        try:
            if ollama.available() and ollama.has_model(model):
                model_answers = ask_model(ollama, model, for_model, job or {}, resume_text, app)
        except Exception as e:  # leave them for you
            log.warning("model answers failed: %s", e)
    for f in for_model:
        a = model_answers.get(f"{f.frame}-{f.jh}") or {}
        text = str(a.get("answer") or "").strip() if isinstance(a, dict) else ""
        sure = bool(a.get("sure")) if isinstance(a, dict) else False
        if f.options:
            text = pick_option(f.options, text) or ""
        if not text:
            out.append(Answer(f, None, "ask", "none", sensitivity(f.label)))
            continue
        # free text the model wrote is a draft for you to read, even when it feels sure
        status = "sure" if sure and f.type not in ("textarea",) and len(text) < 80 else "ask"
        out.append(Answer(f, text, status, "model", sensitivity(f.label), "drafted by the local model"))
    # keep page order
    order = {(f.frame, f.jh): i for i, f in enumerate(fields)}
    out.sort(key=lambda a: order[(a.field.frame, a.field.jh)])
    return out
