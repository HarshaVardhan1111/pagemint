"""Workable public job widget (apply.workable.com). Its robots.txt allows automated access."""

from __future__ import annotations

from urllib.parse import quote

from pagemint.jobs.model import Board, Job, parse_date
from pagemint.jobs.readers._common import get_json

BASE = "https://apply.workable.com"  # tests point this at a local server
SOURCE = "workable"


def _place(*parts) -> str:
    return ", ".join(p for p in parts if p)


def to_job(raw: dict, board: Board, company: str | None) -> Job:
    locs = []
    for loc in raw.get("locations") or []:
        if isinstance(loc, dict) and not loc.get("hidden"):
            text = _place(loc.get("city"), loc.get("region"), loc.get("country"))
            if text and text not in locs:
                locs.append(text)
    main = _place(raw.get("city"), raw.get("state"), raw.get("country"))
    if main and main not in locs:
        locs.insert(0, main)
    code = raw.get("shortcode")
    url = raw.get("url") or (f"{BASE}/{board.board}/j/{code}" if code else "")
    return Job(
        title=(raw.get("title") or "").strip(), company=company or board.board, url=url, source=SOURCE,
        location=locs[0] if locs else "", locations=locs,
        remote=True if raw.get("telecommuting") is True else None,
        employment_type=raw.get("employment_type") or None, department=raw.get("department") or None,
        posted_at=parse_date(raw.get("published_on") or raw.get("created_at")),
        apply_url=raw.get("application_url"), description=raw.get("description") or "", job_id=code,
    )


async def list_jobs(client, board: Board) -> tuple[list[Job], str | None]:
    url = f"{BASE}/api/v1/widget/accounts/{quote(board.board, safe='')}?details=true"
    data = await get_json(client, url, f"Workable account '{board.board}'")
    if not isinstance(data, dict):
        return [], None
    company = data.get("name") if isinstance(data.get("name"), str) else None
    jobs = [to_job(r, board, company) for r in data.get("jobs") or [] if isinstance(r, dict) and r.get("title")]
    return jobs, company


async def get_job(client, board: Board, shortcode: str) -> Job | None:
    """Workable's widget has no per-job feed, so look the job up in the account's list."""
    jobs, _ = await list_jobs(client, board)
    for job in jobs:
        if (job.job_id or "").upper() == shortcode.upper():
            return job
    return None
