"""Errors with messages written for the person (or agent) reading them."""

from __future__ import annotations


class PageMintError(Exception):
    type = "error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class InvalidURLError(PageMintError):
    type = "invalid_url"


class InvalidArgumentError(PageMintError):
    type = "invalid_argument"


class BlockedError(PageMintError):
    """The URL points at a private/internal address (SSRF protection)."""

    type = "blocked"


class RobotsError(PageMintError):
    type = "robots"


class FetchError(PageMintError):
    type = "fetch"


class TooLargeError(PageMintError):
    type = "too_large"


class ContentTypeError(PageMintError):
    type = "content_type"


class FetchTimeoutError(PageMintError):
    type = "timeout"


class BrowserUnavailableError(PageMintError):
    type = "browser_unavailable"


class HTTPStatusError(PageMintError):
    """The server answered with an error status (4xx/5xx) instead of the page."""

    type = "http_error"

    def __init__(self, url: str, status_code: int):
        self.status_code = status_code
        super().__init__(http_status_message(url, status_code))


def http_status_message(url: str, code: int) -> str:
    if code in (401, 403):
        return (f"{url} refused access (HTTP {code}). The site blocks automated access or needs a login; "
                "PageMint does not try to get around this. Open it in a browser instead.")
    if code in (404, 410):
        return f"{url} was not found (HTTP {code}). The page may have been removed or moved."
    if code == 429:
        return f"{url} answered HTTP 429 (too many requests). Wait a while and try again."
    if code == 451:
        return f"{url} is not available for legal reasons (HTTP 451)."
    if code >= 500:
        return f"{url} had a server error (HTTP {code}). Try again later."
    return f"{url} answered HTTP {code} instead of the page."


def error_dict(exc: BaseException) -> dict:
    if isinstance(exc, PageMintError):
        err = {"type": exc.type, "message": exc.message}
        if getattr(exc, "status_code", None):
            err["status_code"] = exc.status_code
        return {"error": err}
    return {"error": {"type": "internal", "message": f"Unexpected error: {type(exc).__name__}: {exc}"}}
