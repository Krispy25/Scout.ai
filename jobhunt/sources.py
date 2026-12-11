"""Fetchers for free, public job-board feeds.

Each fetcher returns a list of Job records. A board that doesn't exist (404)
or times out is skipped with a warning, so one bad company name never stops
the whole run.

Company boards (no key needed), listed by company:
  Greenhouse  https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true
  Lever       https://api.lever.co/v0/postings/{site}?mode=json
  Ashby       https://api.ashbyhq.com/posting-api/job-board/{board}

Job searches (searched with your titles and places from config):
  Adzuna      https://developer.adzuna.com  free key; descriptions are snippets
  USAJobs     https://developer.usajobs.gov free key; US federal jobs
  JobSpy      optional, off by default: scrapes Indeed, LinkedIn, Glassdoor,
              ZipRecruiter and Google Jobs (pip install python-jobspy). Scraping
              is against those sites' terms and can get blocked; their jobs are
              never auto-applied to.

Career pages (careers.py, read with Scrapling): any company's own jobs page.
  Boards it links to are read as boards; built-in job data is read directly;
  other pages need CSS selectors in config. robots.txt and bot checks are respected.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Callable

import httpx

from .models import Job
from .text import html_to_text

log = logging.getLogger(__name__)

USER_AGENT = "jobhunt/0.1 (personal job search tool)"


def _get_json(client: httpx.Client, url: str, params: dict | None = None):
    r = client.get(url, params=params)
    r.raise_for_status()
    return r.json()


def _join_places(first: str, others) -> str:
    """One location string with every place a job is open in, first place first."""
    out: list[str] = []
    for place in [first, *(others or [])]:
        place = (place or "").strip()
        if place and place.lower() not in (x.lower() for x in out):
            out.append(place)
    return "; ".join(out)


# ---------- Greenhouse ----------

def fetch_greenhouse(client: httpx.Client, board: str) -> list[Job]:
    data = _get_json(
        client,
        f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
        {"content": "true"},
    )
    jobs = []
    for j in data.get("jobs", []):
        location = (j.get("location") or {}).get("name") or ""
        url = j.get("absolute_url") or ""
        jobs.append(
            Job(
                source="greenhouse",
                company=board,
                source_id=str(j.get("id")),
                title=(j.get("title") or "").strip(),
                location=location,
                url=url,
                apply_url=url,
                description=html_to_text(j.get("content")),
                posted_at=j.get("first_published") or j.get("updated_at") or "",
                remote="remote" in location.lower(),
            )
        )
    return jobs


# ---------- Lever ----------

def _lever_description(p: dict) -> str:
    parts = [p.get("descriptionPlain") or html_to_text(p.get("description"))]
    for lst in p.get("lists") or []:
        parts.append(f"{lst.get('text', '')}\n{html_to_text(lst.get('content'))}")
    parts.append(p.get("additionalPlain") or html_to_text(p.get("additional")))
    return "\n\n".join(x.strip() for x in parts if x and x.strip())


def fetch_lever(client: httpx.Client, site: str) -> list[Job]:
    data = _get_json(client, f"https://api.lever.co/v0/postings/{site}", {"mode": "json"})
    jobs = []
    for p in data:
        cats = p.get("categories") or {}
        location = _join_places(cats.get("location") or "", cats.get("allLocations"))
        created = p.get("createdAt")
        posted = (
            datetime.fromtimestamp(created / 1000, tz=timezone.utc).isoformat()
            if isinstance(created, (int, float))
            else ""
        )
        jobs.append(
            Job(
                source="lever",
                company=site,
                source_id=str(p.get("id")),
                title=(p.get("text") or "").strip(),
                location=location,
                url=p.get("hostedUrl") or "",
                apply_url=p.get("applyUrl") or p.get("hostedUrl") or "",
                description=_lever_description(p),
                posted_at=posted,
                remote=p.get("workplaceType") == "remote" or "remote" in location.lower(),
                extra={"commitment": cats.get("commitment"), "team": cats.get("team")},
            )
        )
    return jobs


# ---------- Ashby ----------

def fetch_ashby(client: httpx.Client, board: str) -> list[Job]:
    data = _get_json(client, f"https://api.ashbyhq.com/posting-api/job-board/{board}")
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        url = j.get("jobUrl") or ""
        job_id = j.get("id") or url.rstrip("/").rsplit("/", 1)[-1]
        location = _join_places(
            j.get("location") or "",
            [x.get("location") for x in j.get("secondaryLocations") or [] if isinstance(x, dict)],
        )
        # Ashby sets isRemote on hybrid jobs too, so trust workplaceType when it's there
        kind = (j.get("workplaceType") or "").lower()
        remote = kind == "remote" if kind else bool(j.get("isRemote"))
        jobs.append(
            Job(
                source="ashby",
                company=board,
                source_id=str(job_id),
                title=(j.get("title") or "").strip(),
                location=location,
                url=url,
                apply_url=j.get("applyUrl") or url,
                description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
                posted_at=j.get("publishedAt") or "",
                remote=remote or "remote" in location.lower(),
                extra={"employment_type": j.get("employmentType"), "workplace": j.get("workplaceType")},
            )
        )
    return jobs


FETCHERS: dict[str, Callable[[httpx.Client, str], list[Job]]] = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
}


# ---------- Adzuna ----------

def fetch_adzuna(client: httpx.Client, opts: dict, profile: dict) -> list[Job]:
    app_id = opts.get("app_id") or os.environ.get("ADZUNA_APP_ID")
    app_key = opts.get("app_key") or os.environ.get("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        raise ValueError("needs app_id and app_key (free at developer.adzuna.com)")
    country = opts.get("country", "us")
    jobs: dict[str, Job] = {}
    for what, where in _searches(profile, opts):
        params = {"app_id": app_id, "app_key": app_key, "what_phrase": what,
                  "results_per_page": int(opts.get("results_per_page", 50)),
                  "max_days_old": int(opts.get("max_days_old", 7)), "sort_by": "date",
                  "content-type": "application/json"}
        if where:
            params["where"] = where
        data = _get_json(client, f"https://api.adzuna.com/v1/api/jobs/{country}/search/1", params)
        for r in data.get("results", []):
            company = ((r.get("company") or {}).get("display_name") or "unknown").strip()
            location = ((r.get("location") or {}).get("display_name") or "").strip()
            desc = html_to_text(r.get("description"))
            title = html_to_text(r.get("title"))
            jid = str(r.get("id"))
            jobs[jid] = Job(
                source="adzuna", company=company, source_id=jid, title=title, location=location,
                url=r.get("redirect_url") or "", apply_url=r.get("redirect_url") or "",
                description=desc, posted_at=r.get("created") or "",
                remote="remote" in f"{title} {location} {desc[:300]}".lower(),
                extra={"snippet": True, "salary_min": r.get("salary_min"), "salary_max": r.get("salary_max")},
            )
    return list(jobs.values())


# ---------- USAJobs ----------

def _money(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v or "").strip()
    return f"${f:,.0f}" if f >= 1000 else f"${f:,.2f}"


def _usajobs_facts(d: dict) -> str:
    """Pay and closing date as plain lines, so Ask Scout can quote them from the posting."""
    lines = []
    for p in (d.get("PositionRemuneration") or [])[:1]:
        lo, hi = p.get("MinimumRange"), p.get("MaximumRange")
        per = (p.get("Description") or p.get("RateIntervalCode") or "").strip()
        if lo or hi:
            pay = _money(lo) + (f" - {_money(hi)}" if hi and hi != lo else "")
            lines.append(f"Pay: {pay}" + (f" {per}" if per else ""))
    close = (d.get("ApplicationCloseDate") or "")[:10]
    if close:
        lines.append(f"Closes: {close}")
    return "\n".join(lines)


def fetch_usajobs(client: httpx.Client, opts: dict, profile: dict) -> list[Job]:
    key = opts.get("api_key") or os.environ.get("USAJOBS_API_KEY")
    email = opts.get("email") or os.environ.get("USAJOBS_EMAIL")
    if not (key and email):
        raise ValueError("needs api_key and email (free at developer.usajobs.gov)")
    headers = {"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": key}
    jobs: dict[str, Job] = {}
    for what, where in _searches(profile, opts):
        params = {"Keyword": what, "ResultsPerPage": int(opts.get("results_per_page", 100)),
                  "DatePosted": int(opts.get("days", 14))}
        if where:
            params["LocationName"] = where
        r = client.get("https://data.usajobs.gov/api/search", params=params, headers=headers)
        r.raise_for_status()
        items = ((r.json().get("SearchResult") or {}).get("SearchResultItems")) or []
        for it in items:
            d = it.get("MatchedObjectDescriptor") or {}
            details = (d.get("UserArea") or {}).get("Details") or {}
            duties = details.get("MajorDuties") or []
            if isinstance(duties, str):
                duties = [duties]
            desc = "\n\n".join(x for x in [
                _usajobs_facts(d),
                details.get("JobSummary") or "",
                ("Duties:\n" + "\n".join(f"- {html_to_text(x)}" for x in duties)) if duties else "",
                ("Qualifications:\n" + html_to_text(d.get("QualificationSummary"))) if d.get("QualificationSummary") else "",
            ] if x)
            location = d.get("PositionLocationDisplay") or ""
            apply = d.get("ApplyURI") or []
            jid = str(it.get("MatchedObjectId") or d.get("PositionID"))
            remote_flag = details.get("RemoteIndicator")
            jobs[jid] = Job(
                source="usajobs", company=d.get("OrganizationName") or "US Government", source_id=jid,
                title=(d.get("PositionTitle") or "").strip(), location=location,
                url=d.get("PositionURI") or "", apply_url=(apply[0] if apply else d.get("PositionURI") or ""),
                description=desc, posted_at=d.get("PublicationStartDate") or "",
                remote=bool(remote_flag) if remote_flag is not None else "remote" in location.lower(),
                extra={"department": d.get("DepartmentName")},
            )
    return list(jobs.values())


# ---------- JobSpy (opt-in) ----------

def fetch_jobspy(client, opts: dict, profile: dict) -> list[Job]:
    try:
        from jobspy import scrape_jobs  # optional: pip install python-jobspy
    except ImportError as e:
        raise ValueError("JobSpy is on but not installed. Run: pip install python-jobspy") from e
    sites = opts.get("sites") or ["indeed", "linkedin", "glassdoor", "zip_recruiter", "google"]
    jobs: dict[str, Job] = {}
    for what, where in _searches(profile, opts):
        df = scrape_jobs(
            site_name=sites, search_term=what, google_search_term=f"{what} jobs near {where or 'remote'}",
            location=where or None, results_wanted=int(opts.get("results_wanted", 30)),
            hours_old=int(opts.get("hours_old", 72)), country_indeed=opts.get("country", "USA"),
            linkedin_fetch_description=bool(opts.get("linkedin_descriptions", False)),
        )
        for row in df.to_dict("records") if df is not None else []:
            def val(k):
                v = row.get(k)
                return "" if v is None or (isinstance(v, float) and v != v) else v  # NaN -> ""
            jid = str(val("id") or val("job_url"))
            site = str(val("site") or "jobspy")
            jobs[jid] = Job(
                source="jobspy", company=str(val("company") or "unknown"), source_id=jid,
                title=str(val("title")), location=str(val("location")),
                url=str(val("job_url")), apply_url=str(val("job_url_direct") or val("job_url")),
                description=str(val("description")), posted_at=str(val("date_posted")),
                remote=bool(val("is_remote")) or "remote" in str(val("location")).lower(),
                extra={"site": site, "manual_apply": True},  # never auto-apply on scraped sites
            )
    return list(jobs.values())


# ---------- free job sites that need no key (on by default) ----------
# Each asks for credit and a link back: jobs keep the site's own page as their
# link, extra.site names the source, and they're never auto-applied to.

_LAST_RUN: dict[str, float] = {}


def _not_too_often(name: str, minutes: float) -> bool:
    """Some free APIs ask for at most one sync an hour; skip quietly if called sooner."""
    import time
    now = time.time()
    if now - _LAST_RUN.get(name, 0) < minutes * 60:
        return False
    _LAST_RUN[name] = now
    return True


def _iso_from_unix(v) -> str:
    try:
        return datetime.fromtimestamp(float(v), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return ""


def fetch_himalayas(client: httpx.Client, opts: dict, profile: dict) -> list[Job]:
    """Himalayas remote jobs (himalayas.app/jobs/api): no key, shared rate limit."""
    jobs: dict[str, Job] = {}
    titles = {w for w, _ in _searches(profile, opts)}
    for what in sorted(titles):
        for page in range(1, int(opts.get("pages", 2)) + 1):
            params = {"q": what, "page": page}
            if opts.get("country"):
                params["country"] = opts["country"]
            data = _get_json(client, "https://himalayas.app/jobs/api/search", params)
            rows = data.get("jobs") or data.get("data") or [] if isinstance(data, dict) else []
            for r in rows:
                jid = str(r.get("guid") or r.get("applicationLink") or "")
                if not jid or not r.get("title"):
                    continue
                where = ", ".join(r.get("locationRestrictions") or []) or "Worldwide"
                link = r.get("applicationLink") or ""
                jobs[jid] = Job(
                    source="himalayas", company=str(r.get("companyName") or "unknown"), source_id=jid,
                    title=str(r["title"]), location=f"Remote ({where})", url=link, apply_url=link,
                    description=html_to_text(r.get("description") or r.get("excerpt")),
                    posted_at=_iso_from_unix(r.get("pubDate")), remote=True,
                    extra={"site": "Himalayas", "manual_apply": True},
                )
            if len(rows) < 20:
                break
    return list(jobs.values())


def fetch_themuse(client: httpx.Client, opts: dict, profile: dict) -> list[Job]:
    """The Muse (themuse.com/developers/api/v2): no key needed, 500 requests an hour.
    It has no keyword search, so Scout reads the newest pages for your places and
    keeps the titles you want (the filters do that after fetching)."""
    jobs: dict[str, Job] = {}
    places = [w for _, w in _searches(profile, opts) if w] or [""]
    places = list(dict.fromkeys(places))
    if (profile or {}).get("remote_ok", True):
        places.append("Flexible / Remote")
    for where in places:
        for page in range(int(opts.get("pages", 10))):
            params: dict = {"page": page, "descending": "true"}
            if where:
                params["location"] = where
            if opts.get("api_key"):
                params["api_key"] = opts["api_key"]
            data = _get_json(client, "https://www.themuse.com/api/public/jobs", params)
            rows = data.get("results") or []
            for r in rows:
                jid = str(r.get("id") or "")
                if not jid:
                    continue
                locs = ", ".join(x.get("name", "") for x in (r.get("locations") or []) if x.get("name"))
                link = (r.get("refs") or {}).get("landing_page") or ""
                jobs[jid] = Job(
                    source="themuse", company=str((r.get("company") or {}).get("name") or "unknown"),
                    source_id=jid, title=str(r.get("name") or ""), location=locs, url=link, apply_url=link,
                    description=html_to_text(r.get("contents")), posted_at=str(r.get("publication_date") or ""),
                    remote="remote" in locs.lower() or "flexible" in locs.lower(),
                    extra={"site": "The Muse", "manual_apply": True,
                           "level": ", ".join(x.get("name", "") for x in (r.get("levels") or []))},
                )
            if page + 1 >= int(data.get("page_count") or 0) or not rows:
                break
    return list(jobs.values())


def fetch_jobicy(client: httpx.Client, opts: dict, profile: dict) -> list[Job]:
    """Jobicy remote jobs (jobicy.com/api/jobs): no key; at most one sync an hour."""
    if not _not_too_often("jobicy", 60):
        return []
    jobs: dict[str, Job] = {}
    for what in sorted({w for w, _ in _searches(profile, opts)}):
        tag = what[:50]
        if len(tag) < 3:
            continue
        params = {"count": int(opts.get("count", 50)), "tag": tag}
        if opts.get("geo"):
            params["geo"] = opts["geo"]
        data = _get_json(client, "https://jobicy.com/api/jobs", params)
        for r in data.get("jobs") or []:
            jid = str(r.get("id") or r.get("url") or "")
            if not jid or not r.get("jobTitle"):
                continue
            geo = str(r.get("jobGeo") or "Anywhere")
            jobs[jid] = Job(
                source="jobicy", company=str(r.get("companyName") or "unknown"), source_id=jid,
                title=html_to_text(r["jobTitle"]), location=f"Remote ({geo})", url=r.get("url") or "",
                apply_url=r.get("url") or "", description=html_to_text(r.get("jobDescription")),
                posted_at=str(r.get("pubDate") or ""), remote=True,
                extra={"site": "Jobicy", "manual_apply": True},
            )
    return list(jobs.values())


def _searches(profile: dict, opts: dict) -> list[tuple[str, str]]:
    """One search per title per place (and once for remote). Kept small on purpose."""
    titles = opts.get("titles") or (profile or {}).get("target_titles") or []
    places = [p for p in (opts.get("locations") or (profile or {}).get("locations") or []) if p.lower() != "remote"]
    # "Denver", "Colorado", "CO" mean one area: search the first one only
    where = places[:1] or [""]
    if (profile or {}).get("remote_ok", True) and places:
        where.append("")  # nationwide; remote jobs get kept by the filters
    return [(t, w) for t in titles[: int(opts.get("max_titles", 10))] for w in where]


BOARD_SOURCES = set(FETCHERS)
# sources whose page lists every open job, so a job missing from it has closed
LISTING_SOURCES = BOARD_SOURCES | {"careers"}
SEARCHERS = {"adzuna": fetch_adzuna, "usajobs": fetch_usajobs, "jobspy": fetch_jobspy,
             "himalayas": fetch_himalayas, "themuse": fetch_themuse, "jobicy": fetch_jobicy}
# free, no key, on unless config turns them off
KEYLESS = ("himalayas", "themuse", "jobicy")
KEYLESS_ON_BY_DEFAULT = True   # tests turn this off so they only hit what they list


def fetch_all(sources: dict, client: httpx.Client | None = None,
              profile: dict | None = None, data_dir=None,
              checked: set[tuple[str, str]] | None = None) -> tuple[list[Job], list[str]]:
    """Fetch every board, search and career page in config.
    Returns (jobs, list of skipped boards/searches/pages).

    A board that answers but has no open jobs is listed too, as "lever/acme
    (no open jobs)": usually the company moved to another job board.
    If `checked` is given, every (source, board) that answered, even with no
    jobs, is added to it, so the caller can close jobs that left that board."""
    own = client is None
    client = client or httpx.Client(
        timeout=20, headers={"User-Agent": USER_AGENT}, follow_redirects=True
    )
    jobs: list[Job] = []
    skipped: list[str] = []
    sources = dict(sources or {})
    for name in KEYLESS if KEYLESS_ON_BY_DEFAULT else ():  # on even when config doesn't list them
        if sources.get(name) is None:
            sources[name] = {}
    try:
        done_boards = set()
        for source, boards in sources.items():
            if source == "careers":
                continue  # after the boards, so boards they link to aren't read twice
            if source in SEARCHERS:
                opts = boards if isinstance(boards, dict) else {}
                if not opts.get("enabled", source != "jobspy") or (source != "jobspy" and not _has_keys(source, opts)):
                    continue  # not set up: skip quietly
                try:
                    found = SEARCHERS[source](client, opts, profile or {})
                    log.info("%s: %d jobs", source, len(found))
                    jobs.extend(found)
                except Exception as e:  # a search source failing never stops the run
                    log.warning("%s skipped: %s", source, e)
                    skipped.append(source)
                continue
            fetch = FETCHERS.get(source)
            if fetch is None:
                log.warning("Unknown source %r, skipping", source)
                continue
            for board in boards or []:
                done_boards.add((source, str(board).lower()))
                try:
                    found = fetch(client, board)
                    log.info("%s/%s: %d jobs", source, board, len(found))
                    jobs.extend(found)
                    if checked is not None:
                        checked.add((source, board))
                    if not found:
                        log.warning("%s/%s has no open jobs: check the board name", source, board)
                        skipped.append(f"{source}/{board} (no open jobs)")
                except (httpx.HTTPError, ValueError) as e:
                    log.warning("%s/%s skipped: %s", source, board, e)
                    skipped.append(f"{source}/{board}")
        pages = sources.get("careers") or []
        if pages:
            jobs.extend(_fetch_career_pages(client, pages, done_boards, skipped, data_dir))
    finally:
        if own:
            client.close()
    return jobs, skipped


def _fetch_career_pages(client, pages, done_boards: set, skipped: list, data_dir) -> list[Job]:
    from . import careers

    reader = careers.Reader(client, USER_AGENT)
    db_path = careers.adaptive_db_path(data_dir)
    out: list[Job] = []
    for raw in pages:
        label = raw if isinstance(raw, str) else (raw or {}).get("url", "?")
        host = re.sub(r"^www\.", "", httpx.URL(str(label)).host or str(label)) if label != "?" else "?"
        try:
            found, boards = careers.fetch_career_page(reader, raw, db_path)
        except ImportError:
            log.warning("career pages need Scrapling: pip install scrapling")
            skipped.append("careers (Scrapling not installed)")
            return out
        except (httpx.HTTPError, ValueError) as e:
            log.warning("career page %s skipped: %s", label, e)
            skipped.append(f"careers/{host}")
            continue
        log.info("career page %s: %d jobs, boards %s", label, len(found), boards)
        out.extend(found)
        for source, board in boards:  # the company's real board: read it like any other
            if (source, board.lower()) in done_boards:
                continue
            done_boards.add((source, board.lower()))
            try:
                got = FETCHERS[source](client, board)
                for j in got:
                    j.extra.setdefault("found_via", str(label))
                out.extend(got)
            except (httpx.HTTPError, ValueError) as e:
                log.warning("%s/%s (linked from %s) skipped: %s", source, board, label, e)
                skipped.append(f"{source}/{board}")
    return out


def _has_keys(source: str, opts: dict) -> bool:
    if source == "adzuna":
        return bool((opts.get("app_id") or os.environ.get("ADZUNA_APP_ID"))
                    and (opts.get("app_key") or os.environ.get("ADZUNA_APP_KEY")))
    if source == "usajobs":
        return bool((opts.get("api_key") or os.environ.get("USAJOBS_API_KEY"))
                    and (opts.get("email") or os.environ.get("USAJOBS_EMAIL")))
    return True


# ---------- the same job on several sites ----------

_PRIORITY = {"greenhouse": 0, "lever": 0, "ashby": 0, "careers": 1, "usajobs": 1, "themuse": 2,
             "himalayas": 2, "jobicy": 2, "adzuna": 2, "jobspy": 3}
_CO_SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|labs|hq)\b\.?")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def dedupe_key(job: Job) -> tuple[str, str, str]:
    company = re.sub(r"\s+", "", _CO_SUFFIX.sub(" ", _norm(job.company)))
    title = _norm(re.sub(r"\(.*?\)", " ", job.title))
    loc = "remote" if job.remote and not job.location.strip(" ,-").lower().replace("remote", "").strip() \
        else _norm(job.location.split(",")[0])
    return company, title, loc


def dedupe(jobs: list[Job]) -> list[Job]:
    """Keep one copy of a job posted on several sites: the company's own board
    first (full text and a real application form), then USAJobs, Adzuna, JobSpy.
    The others' links are kept in extra['also_on']."""
    best: dict[tuple, Job] = {}
    for j in jobs:
        k = dedupe_key(j)
        cur = best.get(k)
        if cur is None:
            best[k] = j
            continue
        keep, drop = (j, cur) if _PRIORITY.get(j.source, 9) < _PRIORITY.get(cur.source, 9) else (cur, j)
        if keep.id != drop.id:
            also = keep.extra.setdefault("also_on", [])
            also.append({"source": drop.source, "url": drop.url})
            also.extend(drop.extra.pop("also_on", []))
        best[k] = keep
    return list(best.values())
