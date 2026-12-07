import json

import pytest

from conftest import Response, make_settings
from fixtures import GREENHOUSE, GREENHOUSE_JOB, LEVER, WORKABLE, js
from pagemint.client import PageMint
from pagemint.jobs import service as service_mod
from pagemint.jobs.readers import ashby, greenhouse, lever, workable
from pagemint.jobs.service import JobService
from pagemint.jobs.sources import arbeitnow, himalayas, hn
from pagemint.jobs.store import JobStore

JSON = {"Content-Type": "application/json"}
ARBEITNOW = {"data": [{"slug": "py", "company_name": "Euro GmbH", "title": "Python Entwickler", "description": "Python",
                       "remote": True, "url": "https://www.arbeitnow.com/jobs/py", "job_types": [], "location": "Berlin",
                       "created_at": 1795039233}], "links": {"next": None}}


@pytest.fixture
def base(server, monkeypatch):
    root = server.url("").rstrip("/")
    for mod in (greenhouse, ashby, workable, hn, arbeitnow, himalayas):
        monkeypatch.setattr(mod, "BASE", root)
    monkeypatch.setattr(lever, "HOST_OVERRIDE", root)
    server.route("/api/v1/search_by_date", Response(js({"hits": []}), headers=JSON))
    server.route("/api/job-board-api", Response(js(ARBEITNOW), headers=JSON))
    server.route("/jobs/api/search", Response(js({"jobs": []}), headers=JSON))
    return server


@pytest.fixture
async def svc(tmp_path):
    client = PageMint(make_settings(jobs_search_budget=5))
    s = JobService(client, JobStore(str(tmp_path / "jobs.sqlite3")))
    yield s
    await client.aclose()


async def test_company_jobs_saves_and_ranks(base, svc):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    r = await svc.company_jobs("Acme", query="python")
    assert r["company"]["system"] == "greenhouse" and r["company"]["name"] == "Acme Corp"
    assert r["total_open"] == 2 and [j["title"] for j in r["jobs"]] == ["Senior Python Engineer"]
    assert [c["name"] for c in (await svc.saved_companies())["companies"]] == ["Acme Corp"]
    # second call uses the saved board and the cache: no new request
    hits = base.hits("/v1/boards/acme/jobs?content=true")
    await svc.company_jobs("Acme Corp")
    assert base.hits("/v1/boards/acme/jobs?content=true") == hits


async def test_company_jobs_not_found(base, svc):
    r = await svc.company_jobs("Nobody Here")
    assert r["error"]["type"] == "not_found" and "careers-page URL" in r["error"]["message"]


async def test_search_across_saved_companies_and_sources(base, svc):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    base.route("/v0/postings/beta", Response(js(LEVER), headers=JSON))
    await svc.saved_companies("add", "Acme")
    await svc.saved_companies("add", "https://jobs.lever.co/beta")
    r = await svc.search_jobs("python")
    titles = [j["title"] for j in r["jobs"]]
    assert set(titles[:2]) == {"Senior Python Engineer", "Python Entwickler"}  # both title matches lead
    assert "Account Executive" not in titles
    assert r["searched"]["companies"] == 2 and set(r["searched"]["sources"]) == {"hn", "arbeitnow", "himalayas"}
    src = {j["title"]: j["status"] for j in r["jobs"]}
    assert src["Senior Python Engineer"] == "open" and src["Python Entwickler"] == "unverified"
    assert any("Arbeitnow" in c for c in r["credits"])
    only = await svc.search_jobs("python", sources="companies")
    assert [j["title"] for j in only["jobs"]] == ["Senior Python Engineer"]


async def test_search_limit_and_bad_args(base, svc):
    assert (await svc.search_jobs("x", sources="everything"))["error"]["type"] == "invalid_argument"
    r = await svc.search_jobs("python", limit=1000)
    assert len(r["jobs"]) <= 100


async def test_search_budget_gives_partial_results(base, tmp_path):
    base.route("/v1/boards/slow/jobs", Response(js(GREENHOUSE), headers=JSON, delay=3))
    client = PageMint(make_settings(jobs_search_budget=1))
    s = JobService(client, JobStore(str(tmp_path / "j.db")))
    from pagemint.jobs.model import Board

    s.store.save_company("Slow", Board("greenhouse", "slow"), "confirmed")
    r = await s.search_jobs("python")
    await client.aclose()
    assert any(x.get("company") == "Slow" and "time" in x["reason"] for x in r["skipped"])
    assert [j["title"] for j in r["jobs"]] == ["Python Entwickler"]


async def test_stale_cache_used_when_refresh_fails(base, svc, monkeypatch):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    await svc.company_jobs("Acme")
    base.route("/v1/boards/acme/jobs", Response("oops", status=500, headers={"Content-Type": "text/plain"}))
    monkeypatch.setattr(service_mod, "cache_seconds", lambda settings: 0)
    r = await svc.search_jobs("python", sources="companies")
    assert [j["title"] for j in r["jobs"]] == ["Senior Python Engineer"]
    assert any("cached" in w for w in r["warnings"])


async def test_check_job_ats_open_and_closed(base, svc):
    base.route("/v1/boards/acme/jobs/101", Response(js(GREENHOUSE_JOB), headers=JSON))
    r = await svc.check_job("https://boards.greenhouse.io/acme/jobs/101")
    assert r["status"] == "open" and r["job"]["title"] == "Senior Python Engineer"
    assert "Build" in r["job"]["description"]
    r2 = await svc.check_job("https://boards.greenhouse.io/acme/jobs/999")
    assert r2["status"] == "closed" and r2["job"] is None


async def test_check_job_pages(base, svc):
    posting = {"@context": "https://schema.org", "@type": "JobPosting", "title": "Analyst", "validThrough": "2099-01-01"}
    expired = dict(posting, validThrough="2020-01-01")
    ld = lambda p: f'<html><head><script type="application/ld+json">{json.dumps(p)}</script></head><body>x</body></html>'  # noqa: E731
    base.route("/open", ld(posting))
    base.route("/expired", ld(expired))
    base.route("/plain", "<html><body>A job, maybe</body></html>")
    base.route("/moved", Response(b"", status=302, headers={"Location": "/listing"}))
    base.route("/listing", "<html><body>All jobs</body></html>")
    assert (await svc.check_job(base.url("/open")))["status"] == "open"
    e = await svc.check_job(base.url("/expired"))
    assert e["status"] == "closed" and "2020-01-01" in e["reason"]
    assert (await svc.check_job(base.url("/gone")))["status"] == "closed"
    assert (await svc.check_job(base.url("/plain")))["status"] == "unknown"
    m = await svc.check_job(base.url("/moved"))
    assert m["status"] == "unknown" and "redirect" in m["reason"]
    assert (await svc.check_job("ftp://x"))["error"]["type"] == "invalid_url"


async def test_saved_companies_actions(base, svc):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    added = await svc.saved_companies("add", "Acme")
    assert added["added"]["name"] == "Acme Corp" and "jobs" not in added
    assert (await svc.saved_companies("list"))["count"] == 1
    assert (await svc.saved_companies("remove", "Acme Corp"))["removed"] is True
    assert (await svc.saved_companies("list"))["count"] == 0
    assert (await svc.saved_companies("rename", "x"))["error"]["type"] == "invalid_argument"
    assert (await svc.saved_companies("add"))["error"]["type"] == "invalid_argument"


def _age_cache(store, hours):
    import time as _time

    store._exec("UPDATE job_cache SET fetched_at = ?", (_time.time() - hours * 3600,))


async def test_board_gone_drops_cache(base, svc, monkeypatch):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    await svc.company_jobs("Acme")
    del base.routes["/v1/boards/acme/jobs"]  # board now answers 404
    monkeypatch.setattr(service_mod, "cache_seconds", lambda settings: 0)
    r = await svc.search_jobs("python", sources="companies")
    assert r["jobs"] == []
    assert any("not found" in s["reason"] for s in r["skipped"])


async def test_stale_cache_is_unverified_and_limited(base, svc, monkeypatch):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    await svc.company_jobs("Acme")
    base.route("/v1/boards/acme/jobs", Response("oops", status=500, headers={"Content-Type": "text/plain"}))
    monkeypatch.setattr(service_mod, "cache_seconds", lambda settings: 0)
    r = await svc.search_jobs("python", sources="companies")
    assert [j["status"] for j in r["jobs"]] == ["unverified"]
    _age_cache(svc.store, 72)
    r2 = await svc.search_jobs("python", sources="companies")
    assert r2["jobs"] == [] and r2["skipped"]


async def test_failed_listing_during_detection_is_not_cached_empty(base, svc):
    base.route("/v0/postings/beta", Response("busy", status=503, headers={"Content-Type": "text/plain"}))
    first = await svc.company_jobs("https://jobs.lever.co/beta")
    assert "error" in first or first.get("total_open") != 0 or first.get("warnings")
    base.route("/v0/postings/beta", Response(js(LEVER), headers=JSON))
    r = await svc.search_jobs("go", sources="companies")
    assert [j["title"] for j in r["jobs"]] == ["Backend Engineer (Go)"]


async def test_companies_argument_resolved_concurrently_within_budget(base, tmp_path):
    import time as _time

    for name in ("alpha", "bravo", "charlie"):
        base.route(f"/v1/boards/{name}/jobs", Response(js(GREENHOUSE), headers=JSON, delay=0.8))
    client = PageMint(make_settings(jobs_search_budget=3))
    s = JobService(client, JobStore(str(tmp_path / "j.db")))
    t0 = _time.monotonic()
    r = await s.search_jobs("python", companies=["Alpha", "Bravo", "Charlie"], sources="companies")
    elapsed = _time.monotonic() - t0
    await client.aclose()
    assert elapsed < 2.5, elapsed
    assert r["searched"]["companies"] == 3


async def test_check_job_company_hosted_greenhouse_url(base, svc):
    hosted = {"jobs": [dict(GREENHOUSE["jobs"][0], absolute_url="https://acme.example/careers?gh_jid=101")], "meta": {"total": 1}}
    base.route("/v1/boards/acme/jobs", Response(js(hosted), headers=JSON))
    await svc.company_jobs("Acme")
    r = await svc.check_job("https://acme.example/careers?gh_jid=101")
    assert r["status"] == "closed" and "greenhouse" in r["reason"]  # /jobs/101 not routed → 404 → closed
    base.route("/v1/boards/acme/jobs/101", Response(js(GREENHOUSE_JOB), headers=JSON))
    assert (await svc.check_job("https://acme.example/careers?gh_jid=101"))["status"] == "open"


def _many(n):
    jobs = [dict(GREENHOUSE["jobs"][0], id=1000 + i, title=f"Python Engineer {i}",
                 absolute_url=f"https://boards.greenhouse.io/acme/jobs/{1000 + i}") for i in range(n)]
    return {"jobs": jobs, "meta": {"total": n}}


async def test_company_jobs_pages_past_the_limit(base, svc):
    base.route("/v1/boards/acme/jobs", Response(js(_many(130)), headers=JSON))
    r = await svc.company_jobs("Acme", limit=500)
    assert len(r["jobs"]) == 100 and r["total_matches"] == 130
    assert (r["offset"], r["next_offset"]) == (0, 100)
    assert any("offset=100" in w for w in r["warnings"])
    r2 = await svc.company_jobs("Acme", limit=100, offset=100)
    assert len(r2["jobs"]) == 30 and r2["next_offset"] is None
    assert not {j["url"] for j in r["jobs"]} & {j["url"] for j in r2["jobs"]}


async def test_search_jobs_offset(base, svc):
    base.route("/v1/boards/acme/jobs", Response(js(_many(30)), headers=JSON))
    r = await svc.search_jobs("python", companies=["Acme"], sources="companies", limit=20, offset=20)
    assert len(r["jobs"]) == 10 and r["offset"] == 20 and r["next_offset"] is None


async def test_company_with_two_boards_merges_jobs(base, svc):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    base.route("/api/v1/widget/accounts/acme", Response(js(WORKABLE), headers=JSON))
    r = await svc.company_jobs("Acme", location="India")
    assert {b["system"] for b in r["company"]["boards"]} == {"greenhouse", "workable"}
    assert r["total_open"] == 4
    # "Data Engineer" is remote with no place named, so it matches any location.
    assert {j["title"] for j in r["jobs"]} == {"Senior Python Engineer", "Ad Operations Analyst", "Data Engineer"}
    # saved once per board, found again by name with both boards, removed together
    again = await svc.company_jobs("Acme Corp")
    assert again["total_open"] == 4 and len(again["company"]["boards"]) == 2
    out = await svc.saved_companies("remove", "Acme Corp")
    assert out["removed"] is True and out["count"] == 0


async def test_one_board_failing_is_a_warning(base, svc, monkeypatch):
    base.route("/v1/boards/acme/jobs", Response(js(GREENHOUSE), headers=JSON))
    base.route("/api/v1/widget/accounts/acme", Response(js(WORKABLE), headers=JSON))
    await svc.company_jobs("Acme")
    monkeypatch.setattr(service_mod, "cache_seconds", lambda s: 0)  # force a refresh
    base.route("/api/v1/widget/accounts/acme", Response("boom", status=500))
    monkeypatch.setattr(service_mod, "STALE_MAX_S", 0)
    r = await svc.company_jobs("Acme")
    assert r["total_open"] == 2 and any("workable board 'acme' could not be read" in w for w in r["warnings"])
