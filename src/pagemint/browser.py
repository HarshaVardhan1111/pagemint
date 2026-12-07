"""JavaScript rendering with Playwright and a Chromium-based browser.

Playwright is installed with PageMint. The browser is found in this order: PAGEMINT_BROWSER_EXECUTABLE,
Playwright's own Chromium (``playwright install chromium``), any other Playwright Chromium download,
then an installed Google Chrome, Chromium or Microsoft Edge.

Every request the page makes passes through a route handler that applies the
same SSRF check as plain fetches. Chromium does not route the requests it
makes when following a redirect, so PageMint never lets the browser follow
one: the handler fetches with redirects off and follows them itself, checking
every hop. For the main page a redirect stops the load and PageMint navigates
to the (checked) target, so the page keeps its real URL. Main-frame
navigations also respect robots.txt and the per-host rate limit. Images, media
and fonts are not loaded (they add no text).
"""

from __future__ import annotations

import asyncio
import glob
import logging
import os
import re
import shutil
import sys
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies

from pagemint.errors import BrowserUnavailableError, FetchError, FetchTimeoutError, PageMintError, TooLargeError
from pagemint.fetcher import FetchResult

if TYPE_CHECKING:
    from pagemint.config import Settings
    from pagemint.fetcher import Fetcher

log = logging.getLogger("pagemint.browser")

_SKIP_TYPES = {"image", "media", "font"}
_REDIRECTS = {301, 302, 303, 307, 308}
NETWORK_IDLE_WAIT_MS = 2000
# After the network goes quiet, many apps still render (search results, job lists). Wait until the
# page's visible text stops changing: check every SETTLE_POLL_S, stop once it is unchanged for
# SETTLE_STABLE_POLLS checks (and no longer nearly empty), or after SETTLE_MAX_S.
SETTLE_POLL_S = 0.5
SETTLE_MAX_S = 6.0
SETTLE_STABLE_POLLS = 3
_TEXT_LEN_JS = "() => (document.body ? document.body.innerText.length : 0)"


_PW_CHROME = (
    "chromium-*/chrome-linux*/chrome",
    "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
    "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
    "chromium-*/chrome-win*/chrome.exe",
    "chromium_headless_shell-*/chrome-*/chrome-headless-shell",
    "chromium_headless_shell-*/chrome-*/chrome-headless-shell.exe",
)
_ON_PATH = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome", "msedge",
            "microsoft-edge", "microsoft-edge-stable")


def _pw_dirs() -> list[str]:
    dirs = []
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env and env != "0":
        dirs.append(env)
    home = os.path.expanduser("~")
    dirs += [os.path.join(home, ".cache", "ms-playwright"), os.path.join(home, "Library", "Caches", "ms-playwright"),
             "/opt/pw-browsers", "/ms-playwright"]
    if os.environ.get("LOCALAPPDATA"):
        dirs.append(os.path.join(os.environ["LOCALAPPDATA"], "ms-playwright"))
    return list(dict.fromkeys(dirs))


def _version_key(path: str) -> int:
    m = re.search(r"(?:chromium|headless_shell)-(\d+)", path)
    return int(m.group(1)) if m else 0


def find_browsers() -> list[str]:
    """Chromium-based browsers on this machine, best first (Playwright downloads, newest first)."""
    found: list[str] = []
    for d in _pw_dirs():
        hits = [h for pat in _PW_CHROME for h in glob.glob(os.path.join(d, pat))]
        found += sorted(hits, key=lambda h: ("headless_shell" in h, -_version_key(h)))
    found += [p for p in (shutil.which(n) for n in _ON_PATH) if p]
    if sys.platform == "darwin":
        found += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    if sys.platform == "win32":
        for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            root = os.environ.get(env)
            if root:
                found += [os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"),
                          os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe")]
    return [p for p in dict.fromkeys(found) if os.path.isfile(p) and os.access(p, os.X_OK)]


class BrowserRenderer:
    def __init__(self, settings: "Settings", fetcher: "Fetcher"):
        self.settings = settings
        self.fetcher = fetcher
        self._pw = None
        self._browser = None
        self._lock = asyncio.Lock()

    @staticmethod
    def install_hint() -> str:
        return (
            "JavaScript rendering needs a Chromium-based browser. Run playwright install chromium once, or install "
            "Google Chrome or Microsoft Edge (PageMint finds them), or set PAGEMINT_BROWSER_EXECUTABLE to a "
            'browser path. With an older PageMint, first run pip install "pagemint[js]".'
        )

    def _proxy(self) -> dict | None:
        proxies = {k.lower(): v for k, v in getproxies().items()}
        server = proxies.get("https") or proxies.get("http") or proxies.get("all")
        if not server:
            return None
        proxy = {"server": server}
        bypass = proxies.get("no") or os.environ.get("NO_PROXY") or os.environ.get("no_proxy")
        if bypass:
            proxy["bypass"] = bypass
        return proxy

    async def start(self) -> None:
        """Launch Chromium (once). Raises BrowserUnavailableError if it cannot."""
        async with self._lock:
            if self._browser is not None:
                return
            try:
                from playwright.async_api import async_playwright
            except ImportError as e:
                raise BrowserUnavailableError(self.install_hint()) from e
            try:
                self._pw = await async_playwright().start()
            except Exception as e:
                await self._stop_pw()
                raise BrowserUnavailableError(f"{self.install_hint()} (Playwright could not start: {_first_line(e)})") from e
            # No WebRTC traffic outside the proxy (it could reach local addresses).
            kwargs: dict = {"headless": True, "args": ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]}
            proxy = self._proxy()
            if proxy:
                kwargs["proxy"] = proxy
            # A set path is the only one tried; otherwise Playwright's own Chromium, then others found.
            if self.settings.browser_executable:
                options = [self.settings.browser_executable]
            else:
                options = [None, *find_browsers()]
            first_error: Exception | None = None
            for exe in options:
                try:
                    launch = dict(kwargs, executable_path=exe) if exe else kwargs
                    self._browser = await self._pw.chromium.launch(**launch)
                    if exe:
                        log.info("using browser %s", exe)
                    return
                except Exception as e:
                    first_error = first_error or e
                    log.debug("browser %s did not start: %s", exe or "(Playwright default)", _first_line(e))
            await self._stop_pw()
            raise BrowserUnavailableError(
                f"{self.install_hint()} (Chromium could not start: {_first_line(first_error)})"
            ) from first_error

    async def _stop_pw(self) -> None:
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None

    async def aclose(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        await self._stop_pw()

    async def render(self, url: str) -> FetchResult:
        """Load ``url`` in Chromium and return the rendered HTML."""
        await self.start()
        s = self.settings
        context = await self._browser.new_context(
            user_agent=s.user_agent, accept_downloads=False, service_workers="block", java_script_enabled=True
        )
        blocked: list[str] = []
        failed: list[str] = []  # scripts and data requests that did not load (network errors)
        state: dict = {"redirect": None}
        page = await context.new_page()
        timeout_ms = s.read_timeout * 1000

        async def check(req_url: str, navigation: bool) -> None:
            await self.fetcher.check_host(req_url)
            if navigation:
                await self.fetcher.check_allowed(req_url)
                await self.fetcher.rate.wait(urlsplit(req_url).hostname or "")

        async def handle(route, request):
            req_url = request.url
            try:
                if urlsplit(req_url).scheme not in ("http", "https"):
                    await route.continue_()
                    return
                if request.resource_type in _SKIP_TYPES:
                    await route.abort("blockedbyclient")
                    return
                main_nav = request.is_navigation_request() and request.frame == page.main_frame
                await check(req_url, main_nav)
                current = req_url
                for _ in range(s.max_redirects + 1):
                    resp = await route.fetch(url=current, max_redirects=0, timeout=timeout_ms)
                    location = resp.headers.get("location")
                    if resp.status not in _REDIRECTS or not location:
                        break
                    nxt = urljoin(current, location)
                    if main_nav:
                        # Navigate to the target ourselves so the page URL is right.
                        state["redirect"] = nxt
                        await route.fulfill(status=200, content_type="text/html", body="")
                        return
                    if urlsplit(nxt).scheme not in ("http", "https"):
                        raise FetchError(f"redirect to unsupported URL {nxt}")
                    await check(nxt, False)
                    current = nxt
                else:
                    raise FetchError(f"too many redirects from {req_url}")
                if resp.status >= 400 and request.resource_type in ("script", "xhr", "fetch"):
                    failed.append(req_url)
                body = await resp.body()
                if len(body) > s.max_bytes:
                    raise TooLargeError(f"{req_url} is larger than the {s.max_bytes} byte limit.")
                await route.fulfill(response=resp, body=body)
            except PageMintError as e:
                blocked.append(f"{req_url}: {e.message}")
                if request.resource_type in ("script", "xhr", "fetch"):
                    failed.append(req_url)
                await _safe_abort(route)
            except Exception as e:  # network errors etc.
                log.debug("browser request failed %s: %s", req_url, e)
                if request.resource_type in ("script", "xhr", "fetch"):
                    failed.append(req_url)
                await _safe_abort(route)

        async def handle_ws(ws_route):
            # page.route does not see WebSockets; check them here.
            try:
                await self.fetcher.check_host(ws_route.url.replace("ws://", "http://", 1).replace("wss://", "https://", 1))
            except Exception as e:
                blocked.append(f"{ws_route.url}: {getattr(e, 'message', e)}")
                try:
                    await ws_route.close()
                except Exception:
                    pass
                return
            ws_route.connect_to_server()

        await context.route_web_socket("**/*", handle_ws)
        await page.route("**/*", handle)
        try:
            target = url
            for hop in range(s.max_redirects + 1):
                state["redirect"] = None
                blocked.clear()
                try:
                    response = await page.goto(target, wait_until="load", timeout=s.page_timeout * 1000)
                except Exception as e:
                    if blocked:
                        raise FetchError(f"The browser could not load {target}: {blocked[0]}") from e
                    if "Timeout" in type(e).__name__:
                        raise FetchTimeoutError(f"Timed out rendering {target} in the browser.") from e
                    raise FetchError(f"The browser could not load {target}: {str(e).splitlines()[0]}") from e
                if state["redirect"]:
                    target = state["redirect"]
                    continue
                break
            else:
                raise FetchError(f"Too many redirects (more than {s.max_redirects}) starting at {url}.")
            try:
                await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_WAIT_MS)
            except Exception:
                pass  # pages that keep polling never go idle; use what has rendered
            await _settle(page, min(SETTLE_MAX_S, max(0.0, s.page_timeout / 2)), s.js_fallback_chars)
            html = await page.content()
            status = response.status if response is not None else 200
            final_url = page.url
        finally:
            await context.close()
        if blocked:
            log.info("browser blocked %d request(s) for %s", len(blocked), url)
        warnings = []
        if failed:
            hosts = sorted({urlsplit(u).hostname or u for u in failed})
            warnings.append(
                f"{len(failed)} script or data request(s) did not load in the browser (from {', '.join(hosts[:3])}); "
                "the page may be incomplete."
            )
        return FetchResult(
            url=final_url, status_code=status, headers={}, content=html.encode("utf-8"),
            content_type="text/html", text=html, warnings=warnings,
        )


def _first_line(e: BaseException | None) -> str:
    text = str(e or "").strip()
    return text.splitlines()[0] if text else type(e).__name__


async def _settle(page, max_s: float, min_chars: int) -> None:
    """Wait until the visible text stops changing (at most ``max_s`` seconds). A page that is still
    nearly empty (under ``min_chars``) is waited for until the end, as its content may come late."""
    loop = asyncio.get_running_loop()
    end = loop.time() + max_s
    last, stable = -1, 0
    while loop.time() < end:
        try:
            n = await page.evaluate(_TEXT_LEN_JS)
        except Exception:
            return  # page navigated or closed; use what is there
        stable = stable + 1 if n == last else 0
        if stable >= SETTLE_STABLE_POLLS - 1 and n >= min_chars:
            return
        last = n
        await asyncio.sleep(SETTLE_POLL_S)


async def _safe_abort(route) -> None:
    try:
        await route.abort("blockedbyclient")
    except Exception:
        pass
