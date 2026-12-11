"""Skill vocabulary and extraction.

Finds which known skills a job asks for, and whether each one sits in a
"requirements" part of the posting or a "nice to have" part. Add your own
skills to EXTRA_SKILLS in config (see config.example.yaml).
"""

from __future__ import annotations

import re

# canonical name -> regex alternatives (matched case-insensitively, on word edges)
SKILLS: dict[str, list[str]] = {
    # languages
    "python": ["python"],
    "java": ["java(?!script)"],
    "javascript": ["javascript", "js(?![a-z])", "ecmascript"],
    "typescript": ["typescript"],
    "c++": [r"c\+\+", "cpp"],
    "c#": ["c#", r"\.net", "dotnet"],
    "go": ["golang", "go(?= ?(?:lang|programming|,|/|\\)| and | or ))"],
    "rust": ["rust(?! belt)"],
    "ruby": ["ruby", "rails"],
    "php": ["php"],
    "kotlin": ["kotlin"],
    "swift": ["swift(?!ly)"],
    "scala": ["scala"],
    "sql": ["sql", "t-sql", "pl/sql"],
    "bash": ["bash", "shell scripting"],
    "matlab": ["matlab"],
    # R: a single letter, so only when it reads as a language
    "r": [r"r(?=\s*(?:,|/|\(|;)|\s+(?:programming|language|studio|shiny))", "rstudio", "tidyverse", "ggplot2?",
          r"(?<=python or )r", r"(?<=python and )r", r"(?<=python, )r", r"(?<=python/)r"],
    "c": [r"(?<![a-z+#/])c(?=\s*(?:/c\+\+|,\s*c\+\+))", r"c programming"],
    # data and ML
    "pandas": ["pandas"],
    "numpy": ["numpy"],
    "scikit-learn": ["scikit-learn", "sklearn", "scikit learn"],
    "pytorch": ["pytorch", "torch"],
    "tensorflow": ["tensorflow", "keras"],
    "machine learning": ["machine learning", "ml(?= |/|,|\\))"],
    "deep learning": ["deep learning", "neural networks?"],
    "nlp": ["nlp", "natural language processing"],
    "llms": ["llms?", "large language models?", "generative ai", "genai"],
    "statistics": ["statistics", "statistical", "a/b testing", "hypothesis testing"],
    "data analysis": ["data analysis", "data analytics", "exploratory data analysis"],
    "data visualization": ["data visualization", "dashboards?", "matplotlib", "seaborn", "plotly", "ggplot2?"],
    "matplotlib": ["matplotlib"],
    "seaborn": ["seaborn"],
    "regression": ["regression", "regression models?"],
    "random forest": ["random forests?"],
    "data modeling": ["data modell?ing"],
    "tableau": ["tableau"],
    "power bi": ["power ?bi"],
    "excel": ["excel", "spreadsheets?"],
    "spark": ["spark", "pyspark"],
    "hadoop": ["hadoop"],
    "airflow": ["airflow"],
    "dbt": ["dbt"],
    "etl": ["etl", "elt", "data pipelines?"],
    "snowflake": ["snowflake"],
    "bigquery": ["bigquery"],
    "redshift": ["redshift"],
    "databricks": ["databricks"],
    "kafka": ["kafka"],
    # web and backend
    "react": ["react(?:\\.js|js)?"],
    "angular": ["angular"],
    "vue": ["vue(?:\\.js)?"],
    "node.js": ["node(?:\\.js|js)?"],
    "django": ["django"],
    "flask": ["flask"],
    "fastapi": ["fastapi"],
    "spring": ["spring boot", "spring"],
    "html/css": ["html", "css"],
    "rest apis": ["rest(?:ful)? apis?", "rest(?:ful)? services", "apis?"],
    "graphql": ["graphql"],
    "microservices": ["microservices?"],
    # databases
    "postgresql": ["postgres(?:ql)?"],
    "mysql": ["mysql"],
    "mongodb": ["mongo(?:db)?"],
    "redis": ["redis"],
    "nosql": ["nosql", "dynamodb", "cassandra"],
    # cloud and devops
    "aws": ["aws", "amazon web services", "ec2", "s3", "lambda"],
    "azure": ["azure"],
    "gcp": ["gcp", "google cloud"],
    "docker": ["docker", "containers?"],
    "kubernetes": ["kubernetes", "k8s"],
    "terraform": ["terraform", "infrastructure as code"],
    "ci/cd": ["ci/cd", "continuous integration", "github actions", "jenkins"],
    "linux": ["linux", "unix"],
    "git": ["git(?!hub)", "version control"],
    # practices
    "distributed systems": ["distributed systems"],
    "system design": ["system design", "systems design"],
    "data structures": ["data structures", "algorithms"],
    "testing": ["unit test(?:s|ing)?", "test automation", "pytest", "jest"],
    "agile": ["agile", "scrum"],
    # not plain "security": postings mention "our security team" or
    # "privacy and security" far more often than they ask for the skill
    "security": ["cybersecurity", "cyber security", "information security", "infosec",
                 "application security", "appsec", "network security", "security engineering",
                 "security operations", "threat model(?:ing|ling)?", "penetration testing"],
    # finance and domain
    "financial modeling": ["financial model(?:ing|ling|s)?"],
    "quantitative analysis": ["quantitative analysis", "quantitative research", "quant"],
    "portfolio optimization": ["portfolio optimization", "portfolio construction"],
    "time series": ["time[- ]series", "forecasting"],
}

_PREFERRED_HINT = re.compile(
    r"(?i)nice[- ]to[- ]have|preferred|bonus|a plus|is a plus|are a plus|pluses|desired|"
    r"good to have|ideally|not required|extra credit"
)
_REQUIRED_HINT = re.compile(
    r"(?i)requirement|qualification|what you('|’)?ll need|what you bring|must[- ]have|"
    r"you have|about you|minimum|who you are|you should have|we('|’)?re looking for|skills"
)


def _compile(extra: dict[str, list[str]] | None = None) -> dict[str, re.Pattern]:
    vocab = dict(SKILLS)
    for name, pats in (extra or {}).items():
        vocab[name.lower()] = list(pats) if pats else [re.escape(name.lower())]
    return {
        name: re.compile(r"(?<![a-z0-9])(?:" + "|".join(pats) + r")(?![a-z0-9+#])", re.I)
        for name, pats in vocab.items()
    }


_DEFAULT = _compile()


def patterns(extra: dict | None = None) -> dict[str, re.Pattern]:
    return _compile(extra) if extra else _DEFAULT


def find_skills(text: str, extra: dict | None = None) -> set[str]:
    return {name for name, rx in patterns(extra).items() if rx.search(text)}


def _is_heading(line: str) -> bool:
    raw = line.strip()
    s = raw.rstrip(":").strip()
    if not s or len(s) > 70 or s.startswith("- ") or raw.endswith((".", "!", "?")):
        return False
    return raw.endswith(":") or len(s.split()) <= 6


_OR = re.compile(r"(?i)\bor\b|\beither\b|/")


def requirement_units(description: str, extra: dict | None = None) -> list[tuple[frozenset[str], str]]:
    """What the posting asks for, as units that can each be met or missed.

    Skills on one line joined by "or" ("Tableau or Power BI") form one unit
    that any of them satisfies. Every other skill is its own unit.
    Each unit carries 'required', 'preferred' or 'mentioned'.
    """
    pats = patterns(extra)
    rank = {"mentioned": 0, "preferred": 1, "required": 2}
    units: dict[frozenset[str], str] = {}
    section = "mentioned"
    for line in description.splitlines():
        if _is_heading(line):
            if _PREFERRED_HINT.search(line):
                section = "preferred"
            elif _REQUIRED_HINT.search(line):
                section = "required"
        kind = "preferred" if _PREFERRED_HINT.search(line) else section
        hits = {name for name, rx in pats.items() if rx.search(line)}
        if not hits:
            continue
        line_no_skills = line
        for name in hits:
            line_no_skills = pats[name].sub(" ", line_no_skills)
        groups = [frozenset(hits)] if len(hits) > 1 and _OR.search(line_no_skills) else [frozenset({h}) for h in hits]
        for g in groups:
            prev = units.get(g)
            if prev is None or rank[kind] > rank[prev]:
                units[g] = kind
    # a skill that is its own unit somewhere doesn't also need an "or" group
    singles = {next(iter(g)) for g in units if len(g) == 1}
    return [(g, k) for g, k in units.items() if len(g) == 1 or not g <= singles]


def job_skills(description: str, extra: dict | None = None) -> dict[str, str]:
    """Map each skill a posting mentions to 'required' or 'preferred' (or 'mentioned').

    Sections are found by headings like "Requirements" or "Nice to have";
    a single line saying "...is a plus" marks its own skills as preferred.
    """
    pats = patterns(extra)
    found: dict[str, str] = {}
    rank = {"mentioned": 0, "preferred": 1, "required": 2}
    section = "mentioned"
    for line in description.splitlines():
        if _is_heading(line):
            if _PREFERRED_HINT.search(line):
                section = "preferred"
            elif _REQUIRED_HINT.search(line):
                section = "required"
        kind = "preferred" if _PREFERRED_HINT.search(line) else section
        for name, rx in pats.items():
            if rx.search(line):
                prev = found.get(name)
                if prev is None or rank[kind] > rank[prev]:
                    found[name] = kind
    return found
