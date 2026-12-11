"""Resolve newsletter click-tracking links to their real destination.

Newsletters wrap every article link in a click-tracking redirector (Campaign
Monitor ``cmailNN.com``, Mailchimp ``list-manage.com/track/click``, and the
like). Those wrappers work from the email but are fragile in a browser -- they
expire with the campaign and are widely blocked by privacy/tracking blockers --
so a saved wrapper link often fails to open. When the reader saves something for
later, we follow the redirect once and store the final article URL instead, so
the saved link is clean, stable, and blocker-proof.

Resolution is best-effort: any failure (timeout, network error, a wrapper that
doesn't redirect) falls back to the original URL, so saving never breaks.
"""

import http.client
import urllib.error
import urllib.parse
import urllib.request

from loguru import logger

# A browser-ish UA: some redirectors refuse the default urllib agent.
_UA = "Mozilla/5.0 (compatible; daily-digest link resolver)"

# Failures we treat as "couldn't resolve -- keep the original URL".
_RESOLVE_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError, ValueError)

_REDIRECT_CODES = (301, 302, 303, 307, 308)
_MAX_HOPS = 10


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Report a redirect instead of following it, so each hop is seen."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _ask(url: str, method: str, timeout: float) -> tuple[int, str | None]:
    """One request, not followed: the status code and where it redirects (or None).

    Raises only for a failure before any answer (network error, timeout).
    """
    request = urllib.request.Request(url, method=method, headers={"User-Agent": _UA})
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, None
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location") if e.code in _REDIRECT_CODES else None
        return e.code, urllib.parse.urljoin(url, location) if location else None


def _next_hop(url: str, method: str, timeout: float) -> str | None:
    """Where ``url`` redirects to, or None if it doesn't (it is the destination).

    A destination that refuses the request (a 403 from a site that blocks
    automated visitors) still counts as arrived: its address is what we wanted.
    But a HEAD that is refused (or dropped) may only mean the server rejects HEAD
    -- a tracker in the middle of the chain often does -- so that hop is asked
    again with a GET before it is taken as the destination.
    """
    if method == "HEAD":
        try:
            status, location = _ask(url, "HEAD", timeout)
            if location is not None or status < 400:
                return location
        except _RESOLVE_ERRORS as e:
            logger.debug("HEAD {} failed, retrying the hop with GET: {}", url, e)
    return _ask(url, "GET", timeout)[1]


def _final_url(url: str, method: str, timeout: float) -> str:
    """Follow redirects one hop at a time and return the landing URL."""
    current = url
    for _ in range(_MAX_HOPS):
        following = _next_hop(current, method, timeout)
        if following is None:
            return current
        current = following
    return current


def resolve_final_url(url: str, timeout: float = 8.0) -> str:
    """Follow redirects and return the final URL, or the original if unresolved.

    Walks the redirect chain hop by hop rather than letting the HTTP client
    follow it: the client treats an error at the *destination* (many news sites
    answer 403 to anything that isn't a browser) as a failure of the whole
    request and loses the address it reached. Each hop tries a HEAD first (cheap
    -- no body) and falls back to GET when the HEAD is refused; a chain that went
    nowhere by HEAD is walked once more by GET, for servers that answer HEAD
    without the redirect. Non-HTTP(S) URLs and any failure return the input
    unchanged.
    """
    if not url.startswith(("http://", "https://")):
        return url
    for method in ("HEAD", "GET"):
        try:
            resolved = _final_url(url, method, timeout)
            if resolved != url:
                return resolved
        except _RESOLVE_ERRORS as e:
            logger.debug("Could not resolve {} via {}: {}", url, method, e)
    return url

