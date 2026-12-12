"""Retrieval for Ask Scout: find the few passages that can answer a question.

Instead of pasting the whole board into one prompt (and hoping the model
doesn't fill gaps from imagination), Scout cuts everything it knows into small
numbered passages ("chunks"), finds the handful that match the question, and
gives only those to the model. The model must cite them, and assistant.py
checks every citation and number against the passages before showing a reply.

What gets indexed
  resume   one chunk per section of the active resume (long sections split)
  job      one or more chunks per posting, each starting with
           "Title at Company (place)" so a chunk makes sense on its own
  app      one chunk per fact about how Scout works (assistant.APP_FACTS)

How passages are found (all on this computer, nothing to install)
  1. BM25 keyword search (the classic search-engine formula), always on.
  2. Meaning search with the local embedding model (nomic-embed-text through
     Ollama) when it is downloaded. Vectors are cached in jobs.db, so a posting
     is embedded once, not on every question.
  3. The two ranked lists are merged with reciprocal rank fusion (RRF).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass

log = logging.getLogger(__name__)

JOB_CHUNK_CHARS = 900       # about 200 words: one requirements list, one benefits block
RESUME_CHUNK_CHARS = 900
RRF_K = 60

_WORD = re.compile(r"[a-z0-9][a-z0-9+#.]*[a-z0-9+#]|[a-z0-9]")
# a small stopword list: unlike scoring, questions need words like "years", "pay", "remote"
_STOP = frozenset(
    """a an and are as at be by can do does for from has have how i if in is it its me my
    of on or so that the their them there these they this to was what when where which who
    why will with would you your yours am did i'm im any about tell show give list please""".split()
)
_HEADING = re.compile(
    r"(?im)^\s*(?:#+\s*)?(about (?:the )?(?:role|job|team|us|you)|what you(?:'ll| will) do|responsibilities|"
    r"requirements|qualifications|minimum qualifications|preferred qualifications|nice to have|"
    r"bonus points|you have|you are|what we offer|benefits|perks|compensation|pay|salary|"
    r"location|duties|how to apply|summary)\s*:?\s*$"
)


def tok(text: str) -> list[str]:
    """Lowercase search words, numbers kept (a question may be about '5 years' or '$90,000')."""
    out = []
    for w in _WORD.findall((text or "").lower().replace(",", "")):
        w = w.strip(".")
        if w and w not in _STOP:
            out.append(w)
    return out


@dataclass(frozen=True)
class Chunk:
    id: str        # stable: resume:2, job:<job id>:0, app:3
    kind: str      # resume | job | app
    ref: str       # what it belongs to: "resume", a job id, or "app"
    label: str     # how the user sees it cited: "Your resume", "Data Analyst at Acme"
    text: str
    url: str = ""


# ---------- cutting text into chunks ----------

def _pack(blocks: list[str], limit: int) -> list[str]:
    """Join paragraphs into pieces of at most ~limit characters, never splitting a line."""
    out, cur = [], ""
    for b in blocks:
        b = b.strip()
        if not b:
            continue
        if len(b) > limit:  # one huge paragraph: split on lines, then hard-split
            lines = b.split("\n")
            if len(lines) == 1:
                lines = [b[i:i + limit] for i in range(0, len(b), limit)]
            sub = _pack(lines, limit) if len(lines) > 1 else lines
            if cur:
                out.append(cur)
                cur = ""
            out.extend(sub[:-1])
            cur = sub[-1] if sub else ""
            continue
        if cur and len(cur) + len(b) + 2 > limit:
            out.append(cur)
            cur = b
        else:
            cur = f"{cur}\n\n{b}" if cur else b
    if cur:
        out.append(cur)
    return out


def _split_sections(text: str) -> list[str]:
    """Split a posting at headings like 'Requirements' so each chunk holds one topic."""
    text = (text or "").replace("\r", "")
    starts = [m.start() for m in _HEADING.finditer(text)]
    if not starts or starts[0] != 0:
        starts = [0] + starts
    parts = [text[a:b] for a, b in zip(starts, starts[1:] + [len(text)])]
    return [p.strip() for p in parts if p.strip()]


def chunk_job(job: dict) -> list[Chunk]:
    """Chunks for one posting. job needs id, title, company; location, remote, description, url optional."""
    from .assistant import company_name  # late import: assistant imports this module

    company = company_name(job.get("company", ""))
    place = job.get("location") or ("Remote" if job.get("remote") else "location not listed")
    if job.get("remote") and "remote" not in place.lower():
        place += ", remote"
    label = f"{job.get('title', '').strip()} at {company}"
    head = f"{label} ({place}) [job id {job['id']}]"
    pieces = []
    for sec in _split_sections(job.get("description") or ""):
        pieces.extend(_pack(sec.split("\n\n"), JOB_CHUNK_CHARS))
    if not pieces:
        pieces = ["(no description)"]
    return [Chunk(f"job:{job['id']}:{i}", "job", job["id"], label, f"{head}\n{p}", job.get("url") or "")
            for i, p in enumerate(pieces)]


_RES_HEADING = re.compile(r"^[A-Z][A-Z &/]{2,40}:?$|^(?:summary|experience|education|skills|projects|"
                          r"work experience|technical skills|certifications|awards|leadership)\s*:?$", re.I)


def chunk_resume(text: str) -> list[Chunk]:
    """One chunk per resume section (Experience, Skills, ...), long ones split."""
    lines = (text or "").replace("\r", "").split("\n")
    sections: list[list[str]] = [[]]
    for line in lines:
        s = line.strip()
        if s and _RES_HEADING.match(s) and len(s) <= 40 and sections[-1]:
            sections.append([])
        sections[-1].append(line)
    out = []
    for sec in sections:
        body = "\n".join(sec).strip()
        if not body:
            continue
        title = body.split("\n", 1)[0].strip().rstrip(":")
        paras = re.split(r"\n\s*\n", body)
        for piece in _pack(paras, RESUME_CHUNK_CHARS):
            if not piece.startswith(title):
                piece = f"{title} (continued)\n{piece}"
            out.append(piece)
    return [Chunk(f"resume:{i}", "resume", "resume", "Your resume", f"From your resume:\n{p}")
            for i, p in enumerate(out)]


def app_chunks(facts: str) -> list[Chunk]:
    """One chunk per '- ' line of the app facts (continuation lines stay with their fact)."""
    items: list[str] = []
    for line in facts.split("\n"):
        s = line.strip()
        if s.startswith("- "):
            items.append(s[2:])
        elif s and items:
            items[-1] += " " + s
    return [Chunk(f"app:{i}", "app", "app", "How Scout works", f"About Scout: {t}") for i, t in enumerate(items)]


# ---------- search ----------

class BM25:
    def __init__(self, docs: list[list[str]], k1: float = 1.4, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tfs = [Counter(d) for d in docs]
        self.lens = [len(d) for d in docs]
        self.avg = (sum(self.lens) / len(docs)) if docs else 1.0
        df: Counter = Counter()
        for d in docs:
            df.update(set(d))
        n = len(docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def scores(self, query: list[str]) -> list[float]:
        q = [t for t in dict.fromkeys(query) if t in self.idf]
        out = []
        for tf, ln in zip(self.tfs, self.lens):
            s = 0.0
            for t in q:
                f = tf.get(t)
                if f:
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * ln / self.avg))
            out.append(s)
        return out


@dataclass
class Hit:
    chunk: Chunk
    score: float       # fused score (higher is better)
    keyword: float     # raw BM25
    meaning: float | None = None   # cosine, when embeddings are on


VECTOR_TABLE = """CREATE TABLE IF NOT EXISTS chunk_vectors (
    id TEXT NOT NULL, model TEXT NOT NULL, hash TEXT NOT NULL, vec TEXT NOT NULL,
    PRIMARY KEY (id, model))"""


class Embedder:
    """Local embeddings through Ollama, cached in jobs.db by chunk text hash."""

    def __init__(self, ollama, model: str, conn=None):
        self.ollama, self.model, self.conn = ollama, model, conn
        if conn is not None:
            conn.execute(VECTOR_TABLE)

    def _prefix(self, kind: str) -> str:
        return (f"{kind}: " if "nomic" in self.model else "")

    def docs(self, chunks: list[Chunk]) -> list[list[float]]:
        out: list[list[float] | None] = [None] * len(chunks)
        todo = []
        for i, c in enumerate(chunks):
            h = hashlib.sha1(c.text.encode()).hexdigest()[:16]
            row = None
            if self.conn is not None:
                row = self.conn.execute("SELECT hash, vec FROM chunk_vectors WHERE id=? AND model=?",
                                        (c.id, self.model)).fetchone()
            if row is not None and row[0] == h:
                out[i] = json.loads(row[1])
            else:
                todo.append((i, h))
        for s in range(0, len(todo), 16):
            batch = todo[s:s + 16]
            vecs = self.ollama.embed(self.model, [self._prefix("search_document") + chunks[i].text[:4000] for i, _ in batch])
            for (i, h), v in zip(batch, vecs):
                out[i] = v
                if self.conn is not None:
                    self.conn.execute("INSERT OR REPLACE INTO chunk_vectors (id, model, hash, vec) VALUES (?,?,?,?)",
                                      (chunks[i].id, self.model, h, json.dumps([round(x, 6) for x in v])))
        if self.conn is not None and todo:
            self.conn.commit()
        return out  # type: ignore[return-value]

    def query(self, text: str) -> list[float]:
        return self.ollama.embed(self.model, [self._prefix("search_query") + text[:2000]])[0]


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


class Index:
    def __init__(self, chunks: list[Chunk], embedder: Embedder | None = None):
        self.chunks = chunks
        self.bm25 = BM25([tok(c.text) for c in chunks])
        self.embedder = embedder
        self.vecs = None
        self._qvecs: dict[str, list[float]] = {}   # one embedding per question, not one per search
        if embedder is not None and chunks:
            try:
                self.vecs = embedder.docs(chunks)
            except Exception as e:  # embeddings are a bonus; keyword search still works
                log.warning("embeddings off for this question: %s", e)
                self.embedder = None

    def search(self, query: str, k: int = 8, kinds: set[str] | None = None,
               refs: set[str] | None = None) -> list[Hit]:
        idx = [i for i, c in enumerate(self.chunks)
               if (kinds is None or c.kind in kinds) and (refs is None or c.ref in refs)]
        if not idx:
            return []
        kw_all = self.bm25.scores(tok(query))
        kw = {i: kw_all[i] for i in idx}
        ranked_kw = sorted((i for i in idx if kw[i] > 0), key=lambda i: -kw[i])
        fused: dict[int, float] = {}
        for r, i in enumerate(ranked_kw):
            fused[i] = fused.get(i, 0.0) + 1.0 / (RRF_K + r + 1)
        mean: dict[int, float] = {}
        if self.embedder is not None and self.vecs is not None:
            try:
                qv = self._qvecs.get(query)
                if qv is None:
                    qv = self.embedder.query(query)
                    if len(self._qvecs) > 16:
                        self._qvecs.clear()
                    self._qvecs[query] = qv
                mean = {i: _cos(qv, self.vecs[i]) for i in idx}
                for r, i in enumerate(sorted(idx, key=lambda i: -mean[i])[: max(k * 4, 20)]):
                    fused[i] = fused.get(i, 0.0) + 1.0 / (RRF_K + r + 1)
            except Exception as e:
                log.warning("meaning search skipped: %s", e)
        order = sorted(fused, key=lambda i: -fused[i])[:k]
        return [Hit(self.chunks[i], fused[i], kw[i], mean.get(i)) for i in order]


# ---------- building the index for a database ----------

_CACHE: dict = {}


def board_chunks(conn) -> list[Chunk]:
    from . import db

    out: list[Chunk] = []
    for r in db.active(conn):
        out.extend(chunk_job({"id": r["id"], "title": r["title"], "company": r["company"],
                              "location": r["location"], "remote": bool(r["remote"]),
                              "description": r["description"], "url": r["url"]}))
    return out


def build(conn, resume_text: str, facts: str, embedder: Embedder | None = None) -> Index:
    """The index for this board + resume. Reused until a job, the resume or the model changes."""
    sig_row = conn.execute("SELECT COUNT(*), MAX(last_seen), SUM(LENGTH(description)) FROM jobs WHERE active=1").fetchone()
    # the dashboard opens a new connection for every request, so key on the database file
    try:
        where = conn.execute("PRAGMA database_list").fetchone()[2] or f"memory:{id(conn)}"
    except Exception:
        where = f"conn:{id(conn)}"
    sig = (where, tuple(sig_row), hashlib.sha1((resume_text or "").encode()).hexdigest(),
           hashlib.sha1(facts.encode()).hexdigest(), getattr(embedder, "model", None))
    hit = _CACHE.get("index")
    if hit is not None and hit[0] == sig:
        return hit[1]
    chunks = chunk_resume(resume_text) + app_chunks(facts) + board_chunks(conn)
    index = Index(chunks, embedder)
    _CACHE["index"] = (sig, index)
    return index
