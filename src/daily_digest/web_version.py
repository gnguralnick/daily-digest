"""Find the web page an emailed essay is also published at, and confirm it.

Many newsletters print their essay in full in the email and also publish it on
the web. When the reader saves such an email for later, the web page is the
better thing to keep: a real address to share and reopen, and a page a reader
app can capture with its images and layout, which an email's markup does not
survive.

The candidates are the email's main link as the model read it ("Read on web"),
plus a Substack post link when the email names one outright. A candidate is only
used once its page is fetched and shown to carry the email's own text: a
homepage, a different article, a teaser, or a signed-out paywall stub all fail
that check, and the caller keeps the email itself instead.
"""

import concurrent.futures
import http.client
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable

import html2text
from loguru import logger

# A Substack post's own web address, as its emails link it ("Read in app",
# "Restack", the title): open.substack.com/pub/<publication>/p/<slug>, plus
# per-recipient tracking params that are dropped.
_SUBSTACK_POST_RE = re.compile(r"https://open\.substack\.com/pub/([\w-]+)/p/([\w-]+)")

# The share of the email's word runs that must appear on the page. Measured on
# real newsletters: the true web version scored 0.81-0.99, the publication's
# homepage and its other articles 0.00-0.05.
MATCH_THRESHOLD = 0.6

# Word runs this long are distinctive enough that a shared one means shared text.
_SHINGLE_WORDS = 6

# Too little text to tell the essay from the boilerplate around it: don't guess.
_MIN_SHINGLES = 50

# The whole fetch of one page, redirects and body included. The socket timeout
# alone bounds each read, not the total, so a server that trickles its page out
# could otherwise hold the save open indefinitely.
_FETCH_TIMEOUT_SECONDS = 10.0
_MAX_PAGE_BYTES = 4_000_000
_READ_CHUNK_BYTES = 64 * 1024

# Some sites refuse anything that doesn't look like a browser.
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

# Tracking parameters dropped from the saved address (the page is the same without them).
_TRACKING_PARAMS = {"triedRedirect", "mc_cid", "mc_eid", "ref", "r"}


class NotAWebPageError(Exception):
    """A candidate link led to something other than an HTML page (a PDF, an image)."""


class PageTooSlowError(Exception):
    """A candidate page did not finish arriving within the fetch time limit."""


# LookupError: a page declaring a charset Python does not know.
_FETCH_ERRORS = (
    NotAWebPageError,
    PageTooSlowError,
    urllib.error.URLError,
    http.client.HTTPException,
    OSError,
    ValueError,
    LookupError,
)

# (url) -> (final url after redirects, page html). Raises on failure.
FetchFn = Callable[[str], tuple[str, str]]


def substack_post_url(body_html: str) -> str:
    """The Substack post an email names, without tracking params, or "" if none."""
    match = _SUBSTACK_POST_RE.search(body_html)
    if match is None:
        return ""
    return f"https://open.substack.com/pub/{match.group(1)}/p/{match.group(2)}"


def strip_tracking(url: str) -> str:
    """``url`` without its fragment and its tracking query params (``utm_*`` and the like).

    The params that stay are kept exactly as written (order, encoding, a bare
    ``?flag``), so the address still names the page that was fetched.
    """
    parts = urllib.parse.urlsplit(url)
    kept = [
        param
        for param in parts.query.split("&")
        if param and not _is_tracking_param(urllib.parse.unquote_plus(param.split("=", 1)[0]))
    ]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "&".join(kept), ""))


def _is_tracking_param(key: str) -> bool:
    return key.startswith("utm_") or key in _TRACKING_PARAMS


def _visible_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", html)
    converter = html2text.HTML2Text()
    converter.body_width = 0
    converter.ignore_links = True
    converter.ignore_images = True
    converter.ignore_emphasis = True
    return converter.handle(html)


def _shingles(text: str) -> set[tuple[str, ...]]:
    words = re.findall(r"\w+", text.lower())
    return {
        tuple(words[i : i + _SHINGLE_WORDS])
        for i in range(len(words) - _SHINGLE_WORDS + 1)
    }


def text_coverage(email_html: str, page_html: str) -> float:
    """The share of the email's text (as six-word runs) that also appears on the page.

    Returns 0.0 when the email has too little text to judge.
    """
    return _coverage(_shingles(_visible_text(email_html)), page_html)


def _coverage(email: set[tuple[str, ...]], page_html: str) -> float:
    if len(email) < _MIN_SHINGLES:
        return 0.0
    page = _shingles(_visible_text(page_html))
    return len(email & page) / len(email)


def fetch_page(url: str) -> tuple[str, str]:
    """GET a web page as a browser would, following redirects: (final url, html).

    Gives up with ``PageTooSlowError`` once the page has taken longer than
    ``_FETCH_TIMEOUT_SECONDS`` to arrive (overshooting by at most one read's
    socket timeout), and keeps at most ``_MAX_PAGE_BYTES`` of it.
    """
    deadline = time.monotonic() + _FETCH_TIMEOUT_SECONDS
    request = urllib.request.Request(url, headers={"User-Agent": _BROWSER_UA})
    with urllib.request.urlopen(request, timeout=_FETCH_TIMEOUT_SECONDS) as response:
        content_type = response.headers.get("Content-Type", "")
        if "html" not in content_type:
            raise NotAWebPageError(
                f"not an HTML page ({content_type or 'no content type'})"
            )
        charset = response.headers.get_content_charset() or "utf-8"
        body = bytearray()
        while len(body) < _MAX_PAGE_BYTES:
            if time.monotonic() > deadline:
                raise PageTooSlowError(
                    f"page still arriving after {_FETCH_TIMEOUT_SECONDS:.0f}s"
                )
            # read1, not read: read(n) blocks until all n bytes are in, so a
            # trickling page would never reach the deadline check.
            chunk = response.read1(min(_READ_CHUNK_BYTES, _MAX_PAGE_BYTES - len(body)))
            if not chunk:
                break
            body += chunk
        return response.geturl(), bytes(body).decode(charset, "replace")


def find_web_version(
    email_html: str,
    candidates: Iterable[str],
    fetch: FetchFn = fetch_page,
) -> str:
    """The first candidate whose page carries the email's text, cleaned; "" if none does.

    Each candidate is fetched, following redirects past click-tracking wrappers
    to the page itself; a fetch failure or a page that falls short of
    ``MATCH_THRESHOLD`` moves on to the next. The candidates are fetched at once,
    so the wait is one page's, not their sum, while the earlier candidate still
    wins when both match. Never raises: any failure means "no web version".
    """
    urls = [
        url
        for url in dict.fromkeys(c.strip() for c in candidates)
        if url.startswith(("http://", "https://"))
    ]
    if not urls:
        return ""
    email = _shingles(_visible_text(email_html))
    if len(email) < _MIN_SHINGLES:
        logger.info("Emailed essay is too short to confirm a web version against")
        return ""
    # Not a ``with`` block: that would wait for every fetch even once an earlier
    # candidate has matched. A fetch still running at return finishes on its own
    # thread (bounded by its time limit) and is discarded.
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(urls))
    try:
        fetches = [(url, pool.submit(fetch, url)) for url in urls]
        for candidate, fetched in fetches:
            found = _confirmed_url(candidate, fetched, email)
            if found:
                return found
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return ""


def _confirmed_url(
    candidate: str,
    fetched: concurrent.futures.Future[tuple[str, str]],
    email: set[tuple[str, ...]],
) -> str:
    """The cleaned page address if the fetched page carries the email's text, else ""."""
    try:
        final_url, page_html = fetched.result()
    except _FETCH_ERRORS as e:
        logger.info("Web version candidate {} could not be fetched: {}", candidate, e)
        return ""
    coverage = _coverage(email, page_html)
    if coverage < MATCH_THRESHOLD:
        logger.info(
            "Web version candidate {} is not the essay ({:.0%} of its text)",
            final_url,
            coverage,
        )
        return ""
    logger.info(
        "Web version of emailed essay: {} ({:.0%} of its text)", final_url, coverage
    )
    return strip_tracking(final_url)
