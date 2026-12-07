"""Find where a company's jobs live."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from pagemint.errors import PageMintError
from pagemint.jobs.model import Board, Job

if TYPE_CHECKING:
    from pagemint.client import PageMint

_LANG_RE = re.compile(r"^[a-z]{2}(-[A-Za-z]{2})?$")
_WORKDAY_HOST_RE = re.compile(r"^([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com$")
_RECRUITEE_HOST_RE = re.compile(r"^([a-z0-9-]+)\.recruitee\.com$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _parts(url: str):
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    return p.hostname.lower(), [s for s in p.path.split("/") if s], p.query


def _ref(url: str) -> tuple[Board, str | None] | None:
    parts = _parts(url)
    if parts is None:
        return None
    host, segs, query = parts

    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"):
        if segs[:1] == ["embed"]:
            token = (parse_qs(query).get("for") or [""])[0]
            return (Board("greenhouse", token), None) if token else None
        if not segs or not _SLUG_RE.match(segs[0]):
            return None
        job = segs[2] if len(segs) >= 3 and segs[1] == "jobs" else None
        return Board("greenhouse", segs[0]), job

    if host in ("jobs.lever.co", "jobs.eu.lever.co"):
        if not segs:
            return None
        api = "api.eu.lever.co" if host == "jobs.eu.lever.co" else "api.lever.co"
        return Board("lever", segs[0], host=api), (segs[1] if len(segs) >= 2 else None)

    if host == "jobs.ashbyhq.com":
        if not segs:
            return None
        return Board("ashby", segs[0]), (segs[1] if len(segs) >= 2 else None)

    m = _WORKDAY_HOST_RE.match(host)
    if m:
        rest = segs[1:] if segs and _LANG_RE.match(segs[0]) else segs
        if not rest:
            return None
        site = rest[0]
        job = "/" + "/".join(rest[1:]) if len(rest) >= 3 and rest[1] == "job" else None
        return Board("workday", m.group(1), host=host, site=site), job

    m = _RECRUITEE_HOST_RE.match(host)
    if m:
        job = segs[1] if len(segs) >= 2 and segs[0] == "o" else None
        return Board("recruitee", m.group(1), host=host), job

    if host == "apply.workable.com" and segs and segs[0] not in ("j", "api"):
        return Board("workable", segs[0], careers_url=url), (segs[2] if len(segs) >= 3 and segs[1] == "j" else None)

    if host in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com") and segs:
        return Board("smartrecruiters", segs[0], careers_url=url), (segs[1] if len(segs) >= 2 else None)
    return None


def board_from_url(url: str) -> Board | None:
    """Recognise a hiring-system board from a careers or job URL."""
    ref = _ref(url)
    return ref[0] if ref else None


def job_ref_from_url(url: str) -> tuple[Board, str] | None:
    """(board, job id) for a single-job URL on a known hiring system."""
    ref = _ref(url)
    if not ref or not ref[1]:
        return None
    return ref[0], ref[1]


# ---- detection by name or careers page --------------------------------------

log = logging.getLogger("pagemint.jobs")

_WORDS_RE = re.compile(r"[a-z0-9]+")
LEGAL_WORDS = {"inc", "ltd", "llc", "gmbh", "corp", "corporation", "co", "pvt", "private", "limited", "plc",
               "sa", "ag", "bv", "the"}
DESCRIPTIVE_WORDS = {"technologies", "technology", "tech", "labs", "lab", "software", "systems", "solutions",
                     "group", "holdings", "hq"}
_ATS_IN_HTML_RE = re.compile(
    r"""(?:https?:)?//(?:"""
    r"""(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/[^"'\s<>\\]+"""
    r"""|jobs(?:\.eu)?\.lever\.co/[^"'\s<>\\]+"""
    r"""|jobs\.ashbyhq\.com/[^"'\s<>\\]+"""
    r"""|[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com/[^"'\s<>\\]+"""
    r"""|[a-z0-9-]+\.recruitee\.com[^"'\s<>\\]*"""
    r"""|apply\.workable\.com/[^"'\s<>\\]+"""
    r"""|(?:jobs|careers)\.smartrecruiters\.com/[^"'\s<>\\]+)""",
    re.I,
)
PROBE_SYSTEMS = ("greenhouse", "lever", "lever_eu", "ashby", "workable", "recruitee")
PRETTY = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "workable": "Workable",
          "recruitee": "Recruitee", "workday": "Workday", "smartrecruiters": "SmartRecruiters", "jsonld": "careers page"}
# Pages tried when no hiring-system board matches the name. {slug} is the company name without spaces.
GUESS_URLS = (
    "https://careers.{slug}.com/",
    "https://www.{slug}.com/careers",
    "https://jobs.{slug}.com/",
    "https://{slug}.com/careers",
)
DISCOVERY_TIMEOUT_S = 20.0
_CAREER_PATH_RE = re.compile(r"career|jobs|join|hiring|work-with-us|vacanc|openings", re.I)


def smartrecruiters_message(company: str, url: str | None = None) -> str:
    where = f" ({url})" if url else ""
    return (
        f"{company} lists its jobs on SmartRecruiters{where}. SmartRecruiters' robots.txt does not allow automated "
        "access, so PageMint does not read it. Open the page in a browser to see the jobs."
    )


@dataclass
class Detection:
    board: Board | None
    company_name: str
    confidence: str | None  # confirmed | guessed | None
    warnings: list[str] = field(default_factory=list)
    jobs: list[Job] | None = None  # jobs fetched while detecting (reused by the caller)
    # More boards of the same company (e.g. one per region). Each is (board, jobs or None).
    extra: list[tuple[Board, list[Job] | None]] = field(default_factory=list)


def _words(name: str) -> list[str]:
    return [w for w in _WORDS_RE.findall(name.lower()) if w not in LEGAL_WORDS]


def slug_candidates(name: str) -> list[str]:
    core = _words(name)
    base = [w for w in core if w not in DESCRIPTIVE_WORDS] or core
    out: list[str] = []
    for cand in ("".join(base), "".join(core), "-".join(core), "-".join(base)):
        if cand and cand not in out:
            out.append(cand)
    return out[:3]


def names_match(given: str, found: str) -> bool:
    a = [w for w in _words(given) if w not in DESCRIPTIVE_WORDS] or _words(given)
    b = [w for w in _words(found) if w not in DESCRIPTIVE_WORDS] or _words(found)
    if not a or not b:
        return False
    if "".join(a) == "".join(b):
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return long_[: len(short)] == short


def _probe_board(system: str, slug: str) -> Board:
    if system == "lever":
        return Board("lever", slug, host="api.lever.co")
    if system == "lever_eu":
        return Board("lever", slug, host="api.eu.lever.co")
    if system == "recruitee":
        return Board("recruitee", slug, host=f"{slug}.recruitee.com")
    return Board(system, slug)


async def _list(client: "PageMint", board: Board) -> tuple[list[Job], str | None] | None:
    from pagemint.jobs.readers import READERS

    try:
        jobs, name = await READERS[board.system].list_jobs(client, board)
    except PageMintError as e:
        log.debug("probe %s/%s failed: %s", board.system, board.board, e.message)
        return None
    return jobs, name


def _label(board: Board, n: int) -> str:
    return f"{PRETTY.get(board.system, board.system)} '{board.board}' ({n} jobs)"


async def _detect_by_name(client: "PageMint", name: str) -> Detection:
    """Probe every hiring system with every slug at once, then keep all boards that belong to the company."""
    core = _words(name)
    full_slugs = {"".join(core), "-".join(core)}
    boards = [_probe_board(s, slug) for slug in slug_candidates(name) for s in PROBE_SYSTEMS]
    results = await asyncio.gather(*(_list(client, b) for b in boards))
    found = []
    for board, res in zip(boards, results):
        if not res or not res[0]:
            continue
        jobs, company = res
        confirmed = bool(company and names_match(name, company))
        exact = board.board.lower() in full_slugs
        found.append({"confirmed": confirmed, "exact": exact, "board": board, "jobs": jobs, "company": company})
    if not found:
        return await _discover(client, name)
    # Confirmed by the board's own company name first, then the full-name slug, then the biggest board.
    found.sort(key=lambda f: (f["confirmed"], f["exact"], len(f["jobs"])), reverse=True)
    # Keep every confirmed board, and unconfirmed boards whose slug is the whole multi-word name
    # ("Verve Group" -> "vervegroup"): companies often use one board per region or brand.
    chosen = [f for f in found if f["confirmed"] or (f["exact"] and len(core) >= 2)] or found[:1]
    others = [f for f in found if f not in chosen]
    top = chosen[0]
    warnings = []
    if not top["confirmed"]:
        warnings.append(
            f"Found a {PRETTY[top['board'].system]} board '{top['board'].board}'. If this is not the company you "
            "meant, pass its careers-page URL."
        )
    if len(chosen) > 1:
        warnings.append(
            f"Found {len(chosen)} job boards for {top['company'] or name}: "
            + ", ".join(_label(f["board"], len(f["jobs"])) for f in chosen)
            + ". Showing jobs from all of them."
        )
    for f in others:
        warnings.append(
            f"Also found a {f['board'].system} board '{f['board'].board}' with {len(f['jobs'])} jobs that may be a "
            "different company; not used. Pass its URL to add it."
        )
    return Detection(
        top["board"], top["company"] or name, "confirmed" if top["confirmed"] else "guessed", warnings, top["jobs"],
        extra=[(f["board"], f["jobs"]) for f in chosen[1:]],
    )


# Pages that list all jobs (the path ends with one of these words), not single job pages.
_LISTING_RE = re.compile(
    r"/(?![a-z-]*saved)(?:[a-z-]*jobs|[a-z-]*openings|[a-z-]*positions|vacancies|job-search|search-jobs)/?$", re.I)
MAX_LISTING_PAGES = 2
MAX_JOB_PAGE_CHECKS = 3


class _Page:
    """A careers page that loaded but showed no hiring system or job data (kept for the browser step)."""

    def __init__(self, url: str, listing: str | None):
        self.url, self.listing = url, listing


class _Refused:
    """A careers address that robots.txt or the server refused (reported, never worked around)."""

    def __init__(self, url: str, reason: str):
        self.url, self.reason = url, reason


async def _fetch_page(client: "PageMint", url: str):
    """Fetch, but stop at a redirect to a hiring system (e.g. careers.x.com -> SmartRecruiters)."""
    return await client.fetcher.fetch(url, stop_redirect_at=lambda target: board_from_url(target) is not None)


async def _page_to_detection(client: "PageMint", url: str, company: str) -> "Detection | _Page | None":
    """A careers page that links or redirects to a hiring system, or carries job data (itself or on the job
    pages it links to). A page that loads without any of that comes back as _Page; failures as None."""
    from pagemint.jobs.jsonld import _job_links, parse_jobpostings

    from pagemint.errors import RobotsError

    try:
        res = await _fetch_page(client, url)
    except RobotsError:
        return _Refused(url, "blocked by robots.txt")
    except PageMintError as e:
        log.debug("careers guess %s failed: %s", url, e.message)
        return None
    if res.status_code in (401, 403, 429):
        return _Refused(url, f"refused access (HTTP {res.status_code})")
    if res.status_code in (301, 302, 303, 307, 308) and res.headers.get("location"):
        board = board_from_url(res.headers["location"])
        board.careers_url = board.careers_url or res.headers["location"]
        return await _detection_for_board(client, board, company)
    if not (200 <= res.status_code < 300):
        return None
    board = _board_in_html(res.text)
    if board is not None:
        board.careers_url = board.careers_url if board.system == "smartrecruiters" else res.url
        return await _detection_for_board(client, board, company)
    if parse_jobpostings(res.text, res.url):
        return _jsonld_detection(res.url, company, res.url)

    # A "job openings" page linked from here may list the jobs or the hiring-system links.
    from pagemint.links import links_from_doc, same_site
    from pagemint.extract import parse_html

    doc = parse_html(res.text)
    links = [l for l in (links_from_doc(doc, res.url) if doc is not None else []) if same_site(l, res.url)]
    from urllib.parse import urljoin

    base = res.url if res.url.endswith("/") else res.url + "/"
    listings = [l for l in dict.fromkeys(links) if _LISTING_RE.search(urlsplit(l).path) and l != res.url]
    listings += [u for u in (urljoin(base, "jobs/"),) if u not in listings and u != res.url]
    listing = None
    for lurl in listings[:MAX_LISTING_PAGES]:
        try:
            lres = await _fetch_page(client, lurl)
        except PageMintError:
            continue
        if lres.status_code in (301, 302, 303, 307, 308) and lres.headers.get("location"):
            return await _detection_for_board(client, board_from_url(lres.headers["location"]), company)
        if not 200 <= lres.status_code < 300:
            continue
        listing = listing or lres.url
        board = _board_in_html(lres.text)
        if board is not None:
            return await _detection_for_board(client, board, company)
        if parse_jobpostings(lres.text, lres.url):
            return _jsonld_detection(lres.url, company, url)
    # Job pages linked from the careers page that carry job data: read them with the general reader.
    job_links = _job_links(res.text, res.url)
    for jurl in [j for j in job_links if j not in listings][:MAX_JOB_PAGE_CHECKS]:
        try:
            jres = await client.fetcher.fetch(jurl)
        except PageMintError:
            continue
        if parse_jobpostings(jres.text, jres.url):
            return _jsonld_detection(listing or res.url, company, url)
    return _Page(res.url, listing)


def _jsonld_detection(careers_url: str, company: str, found_at: str) -> Detection:
    return Detection(Board("jsonld", careers_url, careers_url=careers_url), company, "guessed",
                     [f"Found job data on {careers_url}. If this is not the company you meant, pass its careers-page URL.",
                      "This careers site has no hiring-system feed, so PageMint reads the job pages linked from it "
                      "(up to 30). The company may have more jobs than shown."])


async def _render_for_board(client: "PageMint", page: _Page, company: str) -> Detection | None:
    """Last step: load the careers page in the browser (job lists are often built by JavaScript)."""
    from pagemint.errors import BrowserUnavailableError

    for url in [u for u in (page.listing, page.url) if u]:
        try:
            res = await client._render(url)
        except BrowserUnavailableError:
            return None
        except PageMintError as e:
            log.debug("render of %s failed: %s", url, e.message)
            continue
        board = _board_in_html(res.text)
        if board is not None:
            if board.system != "smartrecruiters":
                board.careers_url = res.url
            return await _detection_for_board(client, board, company)
        from pagemint.jobs.jsonld import _job_links, parse_jobpostings

        for jurl in _job_links(res.text, res.url)[:MAX_JOB_PAGE_CHECKS]:
            try:
                jres = await client.fetcher.fetch(jurl)
            except PageMintError:
                continue
            if parse_jobpostings(jres.text, jres.url):
                return _jsonld_detection(url, company, url)
    return None


async def _search_candidates(client: "PageMint", name: str) -> tuple[list[str], str | None]:
    """Careers-page URLs from web search, when the user set up a search provider. ATS links first."""
    from pagemint.search.service import configured, run_search

    if not configured(client.settings):
        return [], None
    result = await run_search(client, f"{name} careers jobs", limit=10)
    if "error" in result:
        return [], None
    urls = [r.get("url") for r in result.get("results", []) if r.get("url")]
    slugs = [s.replace("-", "") for s in slug_candidates(name)]
    ats = [u for u in urls if board_from_url(u) is not None]
    pages = [
        u for u in urls if u not in ats and _CAREER_PATH_RE.search(u)
        and any(s in (urlsplit(u).hostname or "").replace("-", "") for s in slugs)
    ]
    return ats + pages[:3], result.get("provider")


async def _discover(client: "PageMint", name: str) -> Detection:
    """No board matched the name: look for the company's careers page (web search, then common addresses)."""
    tried = ["Greenhouse, Lever, Ashby, Workable and Recruitee by name"]
    searched, provider = await _search_candidates(client, name)
    if provider:
        tried.append(f"a web search ({provider})")
    slug = next((s for s in slug_candidates(name) if "-" not in s), None)
    guesses = [g.format(slug=slug) for g in GUESS_URLS] if slug else []
    if guesses:
        tried.append("the usual careers addresses (" + ", ".join(guesses) + ")")
    candidates = list(dict.fromkeys(searched + guesses))

    async def one(url: str) -> Detection | None:
        ats = board_from_url(url)
        if ats is not None:
            return await _detection_for_board(client, ats, name)
        return await _page_to_detection(client, url, name)

    tasks = [asyncio.ensure_future(one(u)) for u in candidates]
    try:
        if tasks:
            await asyncio.wait(tasks, timeout=DISCOVERY_TIMEOUT_S)
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
    results = [(u, t.result()) for u, t in zip(candidates, tasks)
               if t.done() and not t.cancelled() and t.exception() is None and t.result() is not None]
    for url, det in results:  # in priority order
        if isinstance(det, Detection):
            return _found_through(det, name, url)
    refused = list(dict.fromkeys(f"{r.url} ({r.reason})" for _, r in results if isinstance(r, _Refused)))
    if refused:
        tried.append("pages that refused automated access: " + ", ".join(refused))
    pages = [p for _, p in results if isinstance(p, _Page)]
    seen: set[str] = set()
    for page in pages:
        if page.url in seen:
            continue
        seen.add(page.url)
        det = await _render_for_board(client, page, name)
        if det is not None:
            return _found_through(det, name, page.listing or page.url)
        tried.append(f"the careers page {page.url} in the browser")
        break  # one browser render is enough; the guesses usually land on the same page
    return Detection(None, name, None, [
        f"Could not find '{name}'. Tried " + "; ".join(tried) + ". Pass its careers-page URL instead "
        "(Workday and other hiring systems need the URL)."
        + (" PageMint does not get around robots.txt or access blocks." if refused else "")
    ])


def _found_through(det: Detection, name: str, url: str) -> Detection:
    if det.board is not None:
        det.warnings.insert(0, f"'{name}' is not on a hiring system by that name; found it through {url}.")
    return det


def _board_in_html(text: str) -> Board | None:
    for m in _ATS_IN_HTML_RE.finditer(text):
        link = m.group(0)
        link = ("https:" + link) if link.startswith("//") else link
        board = board_from_url(link.replace("&amp;", "&"))
        if board is not None:
            return board
    return None


async def _detection_for_board(client: "PageMint", board: Board, company: str | None = None) -> Detection:
    if board.system == "smartrecruiters":
        return Detection(None, company or board.board, None,
                         [smartrecruiters_message(company or board.board, f"https://jobs.smartrecruiters.com/{board.board}")])
    listed = await _list(client, board)
    if listed is None:
        return Detection(board, company or board.board, "confirmed",
                         [f"Could not read the {board.system} board '{board.board}' right now."], None)
    jobs, name = listed
    return Detection(board, name or company or board.board, "confirmed", [], jobs)


async def _detect_by_url(client: "PageMint", url: str) -> Detection:
    board = board_from_url(url)
    if board is None:
        res = await client.fetcher.fetch(url)
        board = _board_in_html(res.text)
        if board is None:
            return Detection(Board("jsonld", res.url, careers_url=res.url), urlsplit(res.url).hostname or url, "confirmed")
        board.careers_url = res.url
    return await _detection_for_board(client, board)


async def detect_company(client: "PageMint", company: str) -> Detection:
    """Find a company's hiring system from its name or a careers/job-board URL."""
    company = (company or "").strip()
    if company.lower().startswith(("http://", "https://")):
        return await _detect_by_url(client, company)
    return await _detect_by_name(client, company)
