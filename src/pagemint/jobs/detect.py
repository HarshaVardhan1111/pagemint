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


async def _page_to_detection(client: "PageMint", url: str, company: str) -> Detection | None:
    """A careers page that links to a hiring system or carries job data; None if it has neither."""
    from pagemint.jobs.jsonld import parse_jobpostings

    try:
        res = await client.fetcher.fetch(url)
    except PageMintError as e:
        log.debug("careers guess %s failed: %s", url, e.message)
        return None
    if not (200 <= res.status_code < 300):
        return None
    board = _board_in_html(res.text)
    if board is not None:
        board.careers_url = res.url
        return await _detection_for_board(client, board, company)
    if parse_jobpostings(res.text, res.url):
        return Detection(Board("jsonld", res.url, careers_url=res.url), company, "guessed",
                         [f"Found job data on {res.url}. If this is not the company you meant, pass its careers-page URL."])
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
    for url, t in zip(candidates, tasks):  # in priority order
        if t.done() and not t.cancelled() and t.exception() is None and t.result() is not None:
            det = t.result()
            if det.board is not None and det.board.system not in ("smartrecruiters",):
                det.warnings.insert(0, f"'{name}' is not on a hiring system by that name; found it through {url}.")
            return det
    return Detection(None, name, None, [
        f"Could not find '{name}'. Tried " + "; ".join(tried) + ". Pass its careers-page URL instead "
        "(Workday and other hiring systems need the URL)."
    ])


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
                         [smartrecruiters_message(company or board.board, board.careers_url)])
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
