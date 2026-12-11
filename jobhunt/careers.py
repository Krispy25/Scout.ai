"""Company career pages that aren't on Greenhouse, Lever or Ashby.

Pages are read with Scrapling's parser (https://github.com/D4Vinci/Scrapling),
in three ways, best first:

1. The page links to a Greenhouse, Lever or Ashby board -> Scout reads that
   board instead (full descriptions, and forms Scout can fill).
2. The page has job data built in (schema.org JobPosting, which Google asks
   career sites to add) -> read it directly; no setup needed.
3. Otherwise you give CSS selectors for the job list in config. Scrapling's
   adaptive mode remembers those elements, so when the site is redesigned and
   the selectors stop matching, it finds the jobs again by their likeness.

Fetching is plain and honest on purpose: Scout's own name as the browser, it
follows robots.txt, and a page that blocks bots or shows a CAPTCHA is skipped,
never worked around (Scrapling's stealth and anti-bot fetchers are not used).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from .models import Job
from .text import html_to_text

log = logging.getLogger(__name__)

SOURCE = "careers"
MAX_DETAIL_PAGES = 20
MAX_DESCRIPTION = 20000

# links to company boards Scout already reads properly
BOARD_LINKS = [
    (re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([A-Za-z0-9_-]+)"), "greenhouse"),
    (re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)"), "greenhouse"),
    (re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?for=([A-Za-z0-9_-]+)"), "greenhouse"),
    (re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_.-]+)"), "lever"),
    (re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)"), "ashby"),
]
_NOT_BOARDS = {"embed", "api", "v1", "jobs", "job", "apply", "static", "assets"}

# signs that a page is a bot check rather than the real page
_CHALLENGE = re.compile(
    r"cf-chl-|challenge-platform|just a moment\.\.\.|attention required! \| cloudflare|"
    r"g-recaptcha|h-captcha|hcaptcha\.com|captcha-delivery\.com|px-captcha|"
    r"are you a robot|verify you are human|access denied",
    re.I,
)


class Blocked(ValueError):
    """The site asked Scout not to read the page, or put up a bot check."""


def _entry(raw) -> dict:
    if isinstance(raw, str):
        return {"url": raw}
    if isinstance(raw, dict) and raw.get("url"):
        return dict(raw)
    raise ValueError(f"career page entry needs a url: {raw!r}")


# ---------- polite fetching ----------

class Reader:
    """Fetches pages for one run: robots.txt per site, plain requests."""

    def __init__(self, client: httpx.Client, user_agent: str):
        self.client = client
        self.agent = user_agent
        self._robots: dict[str, RobotFileParser | None] = {}

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        root = f"{p.scheme}://{p.netloc}"
        if root not in self._robots:
            rp = None
            try:
                r = self.client.get(root + "/robots.txt", timeout=10)
                if r.status_code == 200:
                    rp = RobotFileParser()
                    rp.parse(r.text.splitlines())
                elif r.status_code in (401, 403):
                    rp = RobotFileParser()
                    rp.parse(["User-agent: *", "Disallow: /"])
            except httpx.HTTPError:
                rp = None  # no robots.txt reachable: allowed
            self._robots[root] = rp
        rp = self._robots[root]
        return rp is None or rp.can_fetch(self.agent, url) or rp.can_fetch("jobhunt", url)

    def get(self, url: str) -> str:
        if not self.allowed(url):
            raise Blocked(f"{urlparse(url).netloc} asks bots not to read this page (robots.txt)")
        r = self.client.get(url)
        if r.status_code in (401, 403, 429, 503):
            raise Blocked(f"{urlparse(url).netloc} refused the request (HTTP {r.status_code})")
        r.raise_for_status()
        text = r.text
        if _CHALLENGE.search(text[:20000]) and "JobPosting" not in text:
            raise Blocked(f"{urlparse(url).netloc} shows a bot check; Scout doesn't get around those")
        return text


# ---------- reading pages ----------

def _page(html: str, url: str, adaptive_db: str | None = None):
    from scrapling.parser import Selector  # pip install scrapling

    if adaptive_db:
        return Selector(html, url=url, adaptive=True,
                        storage_args={"storage_file": adaptive_db, "url": url})
    return Selector(html, url=url)


def find_boards(page, html: str) -> list[tuple[str, str]]:
    """Greenhouse/Lever/Ashby boards a career page links to or embeds."""
    hay = " ".join([html] + [str(a.attrib.get("href", "")) for a in page.css("a[href]")]
                   + [str(s.attrib.get("src", "")) for s in page.css("script[src], iframe[src]")])
    found: list[tuple[str, str]] = []
    for rx, source in BOARD_LINKS:
        for m in rx.finditer(hay):
            board = m.group(1).strip(".")
            if board.lower() not in _NOT_BOARDS and (source, board) not in found:
                found.append((source, board))
    return found


def _walk(node):
    if isinstance(node, list):
        for x in node:
            yield from _walk(x)
    elif isinstance(node, dict):
        yield node
        for key in ("@graph", "itemListElement", "item", "mainEntity"):
            if key in node:
                yield from _walk(node[key])


def _is_posting(d: dict) -> bool:
    t = d.get("@type")
    return t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t)


def json_ld_postings(page) -> list[dict]:
    out = []
    for s in page.css('script[type="application/ld+json"]'):
        raw = str(s.text or "") or str(s.get_all_text() or "")
        try:
            data = json.loads(raw.strip().rstrip(";"))
        except (ValueError, TypeError):
            continue
        out.extend(d for d in _walk(data) if _is_posting(d))
    return out


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, dict):
        return str(v.get("name") or v.get("value") or "")
    return str(v)


def _location(p: dict) -> tuple[str, bool]:
    remote = "TELECOMMUTE" in json.dumps(p.get("jobLocationType", "")).upper()
    places = []
    locs = p.get("jobLocation") or []
    for loc in locs if isinstance(locs, list) else [locs]:
        addr = (loc or {}).get("address") if isinstance(loc, dict) else None
        if isinstance(addr, dict):
            bits = [addr.get("addressLocality"), addr.get("addressRegion")]
            place = ", ".join(_text(b) for b in bits if b) or _text(addr.get("addressCountry"))
        else:
            place = _text(addr or (loc.get("name") if isinstance(loc, dict) else loc))
        if place and place not in places:
            places.append(place)
    where = "; ".join(places)
    if remote and "remote" not in where.lower():
        where = f"Remote{' (' + where + ')' if where else ''}"
    return where, remote or "remote" in where.lower()


def _job_id(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def posting_to_job(p: dict, page_url: str, company: str) -> Job | None:
    title = _text(p.get("title")).strip()
    if not title:
        return None
    url = urljoin(page_url, _text(p.get("url")) or page_url)
    ident = p.get("identifier")
    sid = _text(ident) if ident else _job_id(url, title)
    where, remote = _location(p)
    org = _text(p.get("hiringOrganization")).strip()
    return Job(
        source=SOURCE, company=company or org or urlparse(page_url).netloc,
        source_id=sid, title=title, location=where, url=url,
        apply_url=url,
        description=html_to_text(_text(p.get("description")))[:MAX_DESCRIPTION],
        posted_at=_text(p.get("datePosted")), remote=remote,
        extra={"site": urlparse(page_url).netloc, "manual_apply": True, "employer": org or None},
    )


def _first(el, selector: str):
    found = el.css(selector) if selector else []
    return found[0] if found else None


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def selector_jobs(page, entry: dict, company: str) -> list[dict]:
    """Jobs from a listing page using your selectors. Scrapling's adaptive mode saves
    what the elements look like, and finds them again if the site changes its markup."""
    items = page.css(entry["item"], adaptive=True, auto_save=True)
    rows = []
    for it in items:
        title_el = _first(it, entry.get("title", "")) or it
        link_el = _first(it, entry.get("link", "a")) or (it if it.tag == "a" else None)
        title = _clean(title_el.get_all_text() if hasattr(title_el, "get_all_text") else title_el.text)
        href = link_el.attrib.get("href") if link_el is not None else None
        if not title or not href:
            continue
        loc_el = _first(it, entry.get("location", ""))
        rows.append({
            "title": title[:200], "url": urljoin(page.url or entry["url"], str(href)),
            "location": _clean(loc_el.get_all_text()) if loc_el is not None else "",
        })
    return rows


def _detail_description(reader: Reader, url: str) -> tuple[str, dict | None]:
    """The job's own page: its JobPosting data if it has some, else the main text."""
    html = reader.get(url)
    page = _page(html, url)
    posts = json_ld_postings(page)
    if posts:
        return html_to_text(_text(posts[0].get("description")))[:MAX_DESCRIPTION], posts[0]
    main = _first(page, "main") or _first(page, "article") or _first(page, "body") or page
    return _clean(main.get_all_text(separator="\n"))[:MAX_DESCRIPTION], None


def fetch_career_page(reader: Reader, raw, adaptive_db: str | None = None) -> tuple[list[Job], list[tuple[str, str]]]:
    """Read one career page. Returns (jobs found on it, boards it links to)."""
    entry = _entry(raw)
    url = entry["url"]
    company = entry.get("company") or ""
    html = reader.get(url)
    use_selectors = bool(entry.get("item"))
    page = _page(html, url, adaptive_db if use_selectors else None)

    boards = find_boards(page, html)
    jobs: list[Job] = []
    for p in json_ld_postings(page):
        j = posting_to_job(p, url, company)
        if j:
            jobs.append(j)

    if use_selectors:
        company = company or urlparse(url).netloc
        for n, row in enumerate(selector_jobs(page, entry, company)):
            desc, post = "", None
            if n < int(entry.get("max_details", MAX_DETAIL_PAGES)):
                try:
                    desc, post = _detail_description(reader, row["url"])
                except (httpx.HTTPError, ValueError) as e:
                    log.info("career page detail skipped (%s): %s", row["url"], e)
            if post:
                j = posting_to_job(post, row["url"], company)
                if j:
                    j.url = j.apply_url = row["url"]
                    jobs.append(j)
                    continue
            jobs.append(Job(
                source=SOURCE, company=company, source_id=_job_id(row["url"], row["title"]),
                title=row["title"], location=row["location"], url=row["url"], apply_url=row["url"],
                description=desc or row["title"], remote="remote" in row["location"].lower(),
                extra={"site": urlparse(url).netloc, "manual_apply": True},
            ))

    if not jobs and not boards:
        raise ValueError("found no jobs: this page has no built-in job data or board links; "
                         "add item/title/link selectors for it in config")
    # one copy per job (pages often repeat their data)
    seen, unique = set(), []
    for j in jobs:
        if j.id not in seen:
            seen.add(j.id)
            unique.append(j)
    return unique, boards


def adaptive_db_path(data_dir: str | Path | None) -> str | None:
    return str(Path(data_dir) / "career_pages.db") if data_dir else None
