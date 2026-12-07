"""The PageMint client: one object that owns settings, HTTP, limits and caches."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from pagemint.config import MAX_CRAWL_DEPTH, MAX_CRAWL_PAGES, MAX_MAP_LIMIT, Settings
from pagemint.browser import BrowserRenderer
from pagemint.errors import (
    BrowserUnavailableError,
    FetchTimeoutError,
    HTTPStatusError,
    InvalidArgumentError,
    InvalidURLError,
    PageMintError,
    error_dict,
)
from pagemint.extract import extract_main
from pagemint.fetcher import Fetcher, FetchResult, is_json_type
from pagemint.links import links_from_doc, normalize_url, same_site
from pagemint.markdown import to_markdown
from pagemint.sitemap import parse_sitemap

log = logging.getLogger("pagemint")

FORMATS = ("markdown", "html", "links")
ProgressFn = Callable[[int, int, str], Awaitable[None]]

# Links with these extensions are not pages; crawl does not follow them.
_SKIP_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|ico|bmp|tiff?|pdf|zip|gz|tgz|bz2|xz|7z|rar|tar|exe|dmg|msi|apk|iso|bin|"
    r"mp3|mp4|m4a|wav|ogg|webm|avi|mov|mkv|flv|css|js|mjs|json|xml|rss|atom|woff2?|ttf|otf|eot|"
    r"docx?|xlsx?|pptx?|odt|ods|csv)$",
    re.I,
)
MAX_SITEMAP_FILES = 50
RENDER_GRACE = 5.0  # seconds on top of page_timeout for the whole browser render
MAX_SITEMAP_NESTING = 3
# Two or more unfilled {{ x }} / [[ x ]] placeholders mean the page is a client-side template.
TEMPLATE_MARKERS_NEED_JS = 2
# A page with an empty app container (e.g. <div data-react-class=...>) and little text needs JavaScript.
APP_ROOT_TEXT_CHARS = 1500


def _looks_like_file(url: str) -> bool:
    return bool(_SKIP_EXT_RE.search(urlsplit(url).path))


class PageMint:
    def __init__(self, settings: Settings | None = None, renderer=None):
        self.settings = settings or Settings.from_env()
        self.fetcher = Fetcher(self.settings)
        self.renderer = renderer or BrowserRenderer(self.settings, self.fetcher)
        self.render_gate = None  # hosted mode: limits browser renders (one at a time, daily budget)

    async def __aenter__(self) -> "PageMint":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        try:
            await self.renderer.aclose()
        finally:
            await self.fetcher.aclose()

    # ---- helpers -------------------------------------------------------

    @staticmethod
    def _check_url(url: str) -> str:
        norm = normalize_url(url or "")
        if norm is None:
            raise InvalidURLError(f"Invalid URL '{url}'. Only absolute http:// and https:// URLs are supported.")
        return norm

    @staticmethod
    def _text_content(res: FetchResult, format: str) -> str:
        """Content of a non-HTML page. JSON is pretty-printed (fenced as a code block in markdown)."""
        if format == "links":
            return ""
        text = res.text
        if is_json_type(res.content_type):
            try:
                text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
            except ValueError:
                return text
            if format == "markdown":
                return f"```json\n{text}\n```"
        return text

    def _build_page(self, res: FetchResult, format: str) -> dict:
        warnings: list[str] = list(res.warnings)
        if not 200 <= res.status_code < 300:
            warnings.append(f"The server answered HTTP {res.status_code}; content may be an error page.")
        if not res.is_html:
            return {
                "url": res.url, "status_code": res.status_code, "title": None,
                "content": self._text_content(res, format), "links": [],
                "rendered_js": False, "warnings": warnings, "_text_len": len(res.text.strip()), "_markers": 0,
                "_app_roots": 0,
            }
        ex = extract_main(res.text, res.url)
        links = links_from_doc(ex.doc, res.url) if ex.doc is not None else []
        if format == "markdown":
            content = to_markdown(ex.main_html, res.url)
        elif format == "html":
            content = ex.main_html
        else:
            content = ""
        return {
            "url": res.url, "status_code": res.status_code, "title": ex.title, "content": content,
            "links": links, "rendered_js": False, "warnings": warnings, "_text_len": ex.text_len,
            "_markers": ex.template_markers, "_app_roots": ex.empty_app_roots,
        }

    async def _render(self, url: str) -> FetchResult:
        # The first URL gets the same checks as a plain fetch, with clear errors.
        await self.fetcher.check_host(url)
        await self.fetcher.check_allowed(url)
        limit = self.settings.page_timeout + RENDER_GRACE
        try:
            if self.render_gate is not None:
                async with self.render_gate.slot():
                    return await asyncio.wait_for(self.renderer.render(url), timeout=limit)
            return await asyncio.wait_for(self.renderer.render(url), timeout=limit)
        except asyncio.TimeoutError as e:
            raise FetchTimeoutError(
                f"Timed out rendering {url} in the browser after {limit:g} seconds (the page kept the browser busy)."
            ) from e
        except BrowserUnavailableError as e:
            raise BrowserUnavailableError(f"{BrowserRenderer.install_hint()} ({e.message})" if "playwright install" not in e.message else e.message) from e

    def _drop_script_warning_if_complete(self, page: dict) -> dict:
        """Failed analytics scripts are common; only warn about failed scripts when the page looks incomplete."""
        complete = page["_text_len"] >= APP_ROOT_TEXT_CHARS and page["_markers"] < TEMPLATE_MARKERS_NEED_JS
        if complete:
            page["warnings"] = [w for w in page["warnings"] if "did not load in the browser" not in w]
        return page

    async def _get_page(self, url: str, format: str, render_js: bool) -> dict:
        """Fetch and convert one page. Raises PageMintError on failure.

        With ``render_js`` the page is loaded in the browser. Otherwise a plain
        fetch is tried first and, if it yields almost no text, the browser is
        tried automatically (when installed).
        """
        if render_js:
            res = await self._render(url)
            if res.status_code >= 400:
                raise HTTPStatusError(res.url, res.status_code)
            page = self._build_page(res, format)
            page["rendered_js"] = True
            return self._drop_script_warning_if_complete(page)
        res = await self.fetcher.fetch(url)
        if res.status_code >= 400:
            raise HTTPStatusError(res.url, res.status_code)
        page = self._build_page(res, format)
        thin = page["_text_len"] < self.settings.js_fallback_chars
        templated = page["_markers"] >= TEMPLATE_MARKERS_NEED_JS
        app_shell = page["_app_roots"] > 0 and page["_text_len"] < APP_ROOT_TEXT_CHARS
        if not (res.is_html and 200 <= res.status_code < 300 and (thin or templated or app_shell)):
            return page
        why = ("almost no text" if thin else "unfilled template placeholders (like {{ x }})" if templated
               else "empty JavaScript app containers")
        try:
            rendered_res = await self._render(res.url)
            if rendered_res.status_code >= 400:
                raise HTTPStatusError(rendered_res.url, rendered_res.status_code)
            rendered = self._build_page(rendered_res, format)
        except BrowserUnavailableError:
            page["warnings"].append(f"This page has {why} without JavaScript. " + BrowserRenderer.install_hint())
            return page
        except PageMintError as e:
            page["warnings"].append(f"JavaScript rendering was tried and failed: {e.message}")
            return page
        if rendered["_markers"] < page["_markers"] or rendered["_text_len"] > page["_text_len"]:
            rendered["rendered_js"] = True
            return self._drop_script_warning_if_complete(rendered)
        page["warnings"] += [w for w in rendered["warnings"] if w not in page["warnings"]]
        if templated:
            page["warnings"].append(
                "This page shows unfilled template placeholders (like {{ x }}) even after JavaScript; "
                "its content may not have loaded."
            )
        return page

    # ---- operations ----------------------------------------------------

    async def scrape(self, url: str, format: str = "markdown", render_js: bool = False) -> dict:
        try:
            if format not in FORMATS:
                raise InvalidArgumentError(f"Unknown format '{format}'. Use one of: {', '.join(FORMATS)}.")
            target = self._check_url(url)
            page = await self._get_page(target, format, render_js)
            page.pop("_text_len", None)
            page.pop("_markers", None)
            page.pop("_app_roots", None)
            return page
        except Exception as e:  # never let one page crash the caller
            if not isinstance(e, PageMintError):
                log.exception("scrape failed for %s", url)
            out = {"url": url, **error_dict(e)}
            if isinstance(e, HTTPStatusError):
                out["status_code"] = e.status_code
            return out

    async def crawl(
        self,
        url: str,
        max_pages: int = 20,
        max_depth: int = 2,
        same_domain: bool = True,
        render_js: bool = False,
        on_progress: ProgressFn | None = None,
    ) -> dict:
        try:
            return await self._crawl(url, max_pages, max_depth, same_domain, render_js, on_progress)
        except Exception as e:
            if not isinstance(e, PageMintError):
                log.exception("crawl failed for %s", url)
            return {"start_url": url, **error_dict(e)}

    async def _crawl(self, url, max_pages, max_depth, same_domain, render_js, on_progress) -> dict:
        s = self.settings
        start = self._check_url(url)
        await self.fetcher.check_host(start)
        warnings: list[str] = []
        if max_pages > MAX_CRAWL_PAGES:
            warnings.append(f"max_pages lowered from {max_pages} to the limit of {MAX_CRAWL_PAGES}.")
            max_pages = MAX_CRAWL_PAGES
        if max_depth > MAX_CRAWL_DEPTH:
            warnings.append(f"max_depth lowered from {max_depth} to the limit of {MAX_CRAWL_DEPTH}.")
            max_depth = MAX_CRAWL_DEPTH
        max_pages = max(1, int(max_pages))
        max_depth = max(0, int(max_depth))

        pages: list[dict] = []
        skipped: list[dict] = []
        stopped_early = False
        total_chars = 0
        queue: deque[tuple[str, int]] = deque([(start, 0)])
        seen: set[str] = {start}
        deadline = time.monotonic() + s.crawl_time_budget

        while queue and len(pages) < max_pages:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stopped_early = True
                warnings.append(f"Stopped after the crawl time limit of {s.crawl_time_budget:g} seconds; returning pages so far.")
                break
            current, depth = queue.popleft()
            try:
                page = await asyncio.wait_for(self._get_page(current, "markdown", render_js), timeout=remaining)
            except asyncio.TimeoutError:
                stopped_early = True
                skipped.append({"url": current, "reason": "time limit"})
                warnings.append(f"Stopped after the crawl time limit of {s.crawl_time_budget:g} seconds; returning pages so far.")
                break
            except PageMintError as e:
                skipped.append({"url": current, "reason": e.message})
                continue

            md = page["content"]
            truncated = len(md) > s.page_char_cap
            if truncated:
                md = md[: s.page_char_cap]
            if total_chars + len(md) > s.result_char_cap:
                stopped_early = True
                skipped.append({"url": page["url"], "reason": "output budget"})
                warnings.append(
                    f"Stopped at the output limit of {s.result_char_cap} characters; use the CLI with --out to save everything."
                )
                break
            total_chars += len(md)
            pages.append({
                "url": page["url"], "status_code": page["status_code"], "title": page["title"],
                "markdown": md, "depth": depth, "truncated": truncated, "rendered_js": page["rendered_js"],
            })
            seen.add(page["url"])  # final URL after redirects
            if on_progress is not None:
                try:
                    await on_progress(len(pages), max_pages, page["url"])
                except Exception:  # progress is best-effort
                    log.debug("progress callback failed", exc_info=True)

            if depth >= max_depth:
                continue
            for link in page["links"]:
                if link in seen:
                    continue
                if same_domain and not same_site(link, start):
                    continue
                if _looks_like_file(link):
                    continue
                seen.add(link)
                queue.append((link, depth + 1))

        return {"start_url": start, "pages": pages, "skipped": skipped, "stopped_early": stopped_early, "warnings": warnings}

    async def map_site(self, url: str, limit: int = 500) -> dict:
        try:
            return await self._map(url, limit)
        except Exception as e:
            if not isinstance(e, PageMintError):
                log.exception("map failed for %s", url)
            return {"url": url, **error_dict(e)}

    async def _map(self, url: str, limit: int) -> dict:
        start = self._check_url(url)
        warnings: list[str] = []
        if limit > MAX_MAP_LIMIT:
            warnings.append(f"limit lowered from {limit} to the maximum of {MAX_MAP_LIMIT}.")
            limit = MAX_MAP_LIMIT
        limit = max(1, int(limit))
        found: dict[str, None] = {}
        disallowed: set[str] = set()

        async def add(u: str) -> None:
            n = normalize_url(u)
            if not n or n in found or n in disallowed or not same_site(n, start) or len(found) >= limit:
                return
            if self.settings.respect_robots and not (await self.fetcher.robots.allowed(n))[0]:
                disallowed.add(n)
                return
            found[n] = None

        # 1. Sitemaps: robots.txt "Sitemap:" lines, else /sitemap.xml.
        parts = urlsplit(start)
        # Resolve + SSRF-check the start host before anything else is fetched.
        await self.fetcher.check_host(start)
        robots_maps = await self.fetcher.robots.sitemaps(start) if self.settings.respect_robots else []
        sitemaps = robots_maps or [f"{parts.scheme}://{parts.netloc}/sitemap.xml"]
        todo: deque[tuple[str, int]] = deque((u, 0) for u in sitemaps)
        visited: set[str] = set()
        deadline = time.monotonic() + self.settings.crawl_time_budget
        out_of_time = False
        while todo and len(found) < limit and len(visited) < MAX_SITEMAP_FILES:
            sm, level = todo.popleft()
            sm = normalize_url(sm) or ""
            if not sm or sm in visited:
                continue
            visited.add(sm)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                out_of_time = True
                break
            try:
                # The site's own sitemaps are meant for crawlers; a sitemap on
                # another host is only read if that host's robots.txt allows it.
                res = await asyncio.wait_for(
                    self.fetcher.fetch(sm, page=False, check_robots=not same_site(sm, start)), timeout=remaining
                )
            except asyncio.TimeoutError:
                out_of_time = True
                break
            except PageMintError as e:
                warnings.append(f"Could not read sitemap {sm}: {e.message}")
                continue
            if res.status_code != 200:
                continue
            urls, children = parse_sitemap(res.content)
            for u in urls:
                await add(u)
            if level < MAX_SITEMAP_NESTING:
                todo.extend((c, level + 1) for c in children)
        from_sitemap = len(found)

        if out_of_time:
            warnings.append(
                f"Stopped reading sitemaps after the time limit of {self.settings.crawl_time_budget:g} seconds; "
                "returning the URLs found so far."
            )

        # 2. Links on the start page, if the sitemap did not fill the limit.
        from_links = 0
        if len(found) < limit and not out_of_time:
            try:
                page = await self._get_page(start, "links", False)
                before = len(found)
                await add(page["url"])
                for link in page["links"]:
                    await add(link)
                from_links = len(found) - before
            except PageMintError as e:
                warnings.append(f"Could not read the start page for links: {e.message}")

        if disallowed:
            warnings.append(f"Left out {len(disallowed)} URL(s) that robots.txt disallows.")
        source = "sitemap+links" if from_sitemap and from_links else ("sitemap" if from_sitemap else "links")
        return {"url": start, "urls": list(found), "source": source, "warnings": warnings}
