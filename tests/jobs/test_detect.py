import pytest

from conftest import Response
from fixtures import ASHBY, GREENHOUSE, LEVER, WORKABLE, js
from pagemint.jobs import detect
from pagemint.jobs.readers import ashby, greenhouse, lever, workable

JSON = {"Content-Type": "application/json"}


@pytest.fixture
def base(server, monkeypatch):
    root = server.url("").rstrip("/")
    monkeypatch.setattr(greenhouse, "BASE", root)
    monkeypatch.setattr(ashby, "BASE", root)
    monkeypatch.setattr(workable, "BASE", root)
    monkeypatch.setattr(lever, "HOST_OVERRIDE", root)
    return server


def test_slug_candidates():
    assert detect.slug_candidates("Acme Technologies Inc.") == ["acme", "acmetechnologies", "acme-technologies"]
    assert detect.slug_candidates("Open AI") == ["openai", "open-ai"]
    assert detect.slug_candidates("Stripe") == ["stripe"]
    assert len(detect.slug_candidates("Big Data Analytics Labs Pvt Ltd")) <= 3


def test_names_match():
    assert detect.names_match("Acme", "Acme Corp")
    assert detect.names_match("open ai", "OpenAI")
    assert not detect.names_match("Notion", "Notional Finance Partners")


async def test_greenhouse_name_match_is_confirmed(base, client):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    d = await detect.detect_company(client, "Acme")
    assert (d.board.system, d.board.board, d.confidence, d.company_name) == ("greenhouse", "acme", "confirmed", "Acme Corp")
    assert len(d.jobs) == 2


async def test_lever_match_is_guessed_with_warning(base, client):
    base.route("/v0/postings/acme", Response(js(LEVER), headers=JSON))
    d = await detect.detect_company(client, "Acme")
    assert (d.board.system, d.confidence) == ("lever", "guessed")
    assert any("If this is not the company you meant" in w for w in d.warnings)


async def test_confirmed_beats_bigger_guess(base, client):
    small_gh = dict(GREENHOUSE, jobs=GREENHOUSE["jobs"][:1])
    base.route("/v1/boards/acme/jobs", Response(js(small_gh), headers=JSON))
    base.route("/posting-api/job-board/acme", Response(js(ASHBY), headers=JSON))
    base.route("/v0/postings/acme", Response(js(LEVER), headers=JSON))
    d = await detect.detect_company(client, "Acme")
    assert d.board.system == "greenhouse" and d.confidence == "confirmed"
    assert any("lever" in w.lower() for w in d.warnings)


async def test_greenhouse_other_company_name_is_only_guessed(base, client):
    other = {"jobs": [dict(GREENHOUSE["jobs"][0], company_name="Totally Different Co")], "meta": {"total": 1}}
    base.route("/v1/boards/acme/jobs", Response(js(other), headers=JSON))
    d = await detect.detect_company(client, "Acme")
    assert d.confidence == "guessed"


async def test_nothing_found(base, client):
    d = await detect.detect_company(client, "Nobody Here")
    assert d.board is None
    assert any("careers-page URL" in w and "Workday" in w for w in d.warnings)


async def test_url_of_known_system(base, client):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    d = await detect.detect_company(client, "https://boards.greenhouse.io/acme")
    assert (d.board.system, d.confidence, d.company_name) == ("greenhouse", "confirmed", "Acme Corp")


async def test_careers_page_embedding_greenhouse(base, client):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    base.route("/careers", '<html><body><div id="grnhse_app"></div><script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script></body></html>')
    d = await detect.detect_company(client, base.url("/careers"))
    assert (d.board.system, d.board.board, d.board.careers_url) == ("greenhouse", "acme", base.url("/careers"))


async def test_careers_page_without_known_system_uses_general_reader(base, client):
    base.route("/careers", "<html><body><a href='/careers/dev'>Dev</a></body></html>")
    d = await detect.detect_company(client, base.url("/careers"))
    assert (d.board.system, d.board.board, d.confidence) == ("jsonld", base.url("/careers"), "confirmed")


async def test_workable_found_by_name(base, client):
    base.route("/api/v1/widget/accounts/acme", Response(js(WORKABLE), headers=JSON))
    d = await detect.detect_company(client, "Acme")
    assert (d.board.system, d.board.board, d.confidence, d.company_name) == ("workable", "acme", "confirmed", "Acme Corp")


async def test_all_boards_of_the_company_are_kept(base, client):
    # Same company on Greenhouse (one region) and Workable (another): both confirmed, both used.
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    base.route("/api/v1/widget/accounts/acme", Response(js(WORKABLE), headers=JSON))
    d = await detect.detect_company(client, "Acme")
    systems = {d.board.system} | {b.system for b, _ in d.extra}
    assert systems == {"greenhouse", "workable"} and d.confidence == "confirmed"
    assert any("Showing jobs from all of them" in w for w in d.warnings)


async def test_every_slug_is_probed_and_full_name_slug_is_kept(base, client):
    # "Verve Group": Greenhouse 'verve' says "Verve" (confirmed); Workable 'vervegroup' gives another
    # name but its slug is the whole name, so it is kept too (the bug: only 'verve' was used).
    gh = {"jobs": [dict(GREENHOUSE["jobs"][0], company_name="Verve")], "meta": {"total": 1}}
    base.route("/v1/boards/verve/jobs", Response(js(gh), headers=JSON))
    base.route("/api/v1/widget/accounts/vervegroup", Response(js(dict(WORKABLE, name="VG")), headers=JSON))
    d = await detect.detect_company(client, "Verve Group")
    boards = [(d.board.system, d.board.board)] + [(b.system, b.board) for b, _ in d.extra]
    assert boards == [("greenhouse", "verve"), ("workable", "vervegroup")]


async def test_unrelated_guess_is_not_merged(base, client):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    base.route("/v0/postings/acme", Response(js(LEVER), headers=JSON))  # Lever gives no company name
    d = await detect.detect_company(client, "Acme")
    assert d.extra == [] and any("may be a different company" in w for w in d.warnings)


async def test_careers_address_guess_finds_the_board(base, client, monkeypatch):
    monkeypatch.setattr(detect, "GUESS_URLS", (base.url("/nope/{slug}"), base.url("/site/{slug}/careers")))
    base.route("/site/zeta/careers", '<html><a href="https://boards.greenhouse.io/zetajobs">Jobs</a></html>')
    base.route("/v1/boards/zetajobs/jobs", Response(js(GREENHOUSE), headers=JSON))
    d = await detect.detect_company(client, "Zeta")
    assert (d.board.system, d.board.board, d.board.careers_url) == ("greenhouse", "zetajobs", base.url("/site/zeta/careers"))
    assert "found it through" in d.warnings[0]


async def test_careers_page_on_smartrecruiters_says_why(base, client, monkeypatch):
    monkeypatch.setattr(detect, "GUESS_URLS", (base.url("/site/{slug}/careers"),))
    base.route("/site/zeta/careers", '<a href="https://jobs.smartrecruiters.com/Zeta1/123-analyst">Job</a>')
    d = await detect.detect_company(client, "Zeta")
    assert d.board is None and "robots.txt" in d.warnings[0] and "SmartRecruiters" in d.warnings[0]
    d2 = await detect.detect_company(client, "https://jobs.smartrecruiters.com/Zeta1")
    assert d2.board is None and "robots.txt" in d2.warnings[0]


async def test_not_found_lists_what_was_tried(base, client, monkeypatch):
    monkeypatch.setattr(detect, "GUESS_URLS", (base.url("/site/{slug}/careers"),))
    base.route("/site/zeta/careers", "<html><body>About us</body></html>")
    d = await detect.detect_company(client, "Zeta")
    assert d.board is None and "Workable" in d.warnings[0] and "/site/zeta/careers" in d.warnings[0]


def test_workable_short_job_links_are_not_accounts():
    assert detect.board_from_url("https://apply.workable.com/j/AB12CD34EF") is None
    assert detect.job_ref_from_url("https://apply.workable.com/acme/j/AB12CD34EF/")[1] == "AB12CD34EF"


async def test_careers_redirect_to_hiring_system_is_followed_without_fetching_it(base, client, monkeypatch):
    # careers.x.com -> jobs.smartrecruiters.com/X: recognised from the redirect alone.
    monkeypatch.setattr(detect, "GUESS_URLS", (base.url("/site/{slug}/careers"),))
    base.route("/site/zeta/careers", Response("", status=302,
                                               headers={"Location": "https://careers.smartrecruiters.com/Zeta"}))
    d = await detect.detect_company(client, "Zeta")
    assert d.board is None and "SmartRecruiters" in d.warnings[0]


async def test_careers_jobs_found_on_linked_job_pages(base, client, monkeypatch):
    from fixtures import js as _js  # noqa: F401
    monkeypatch.setattr(detect, "GUESS_URLS", (base.url("/site/{slug}/careers"),))
    base.route("/site/zeta/careers", '<html><a href="/site/zeta/careers/jobs/r1/analyst">Analyst</a></html>')
    posting = ('<html><script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting",'
               '"title":"Analyst","datePosted":"2026-11-20","hiringOrganization":{"name":"Zeta"},'
               '"jobLocation":{"address":{"addressLocality":"Chennai","addressCountry":"IN"}}}</script></html>')
    base.route("/site/zeta/careers/jobs/r1/analyst", posting)
    d = await detect.detect_company(client, "Zeta")
    assert d.board.system == "jsonld" and d.board.careers_url == base.url("/site/zeta/careers")


async def test_robots_blocked_careers_page_is_reported(base, client, monkeypatch):
    monkeypatch.setattr(detect, "GUESS_URLS", (base.url("/private/{slug}/careers"),))
    base.route("/robots.txt", "User-agent: *\nDisallow: /private/\n")
    d = await detect.detect_company(client, "Zeta")
    assert d.board is None and "blocked by robots.txt" in d.warnings[0] and "does not get around" in d.warnings[0]
