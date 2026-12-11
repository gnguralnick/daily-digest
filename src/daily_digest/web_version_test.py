import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from daily_digest import web_version

# Long enough to clear the "too little text to judge" floor.
_ESSAY = " ".join(
    f"Paragraph {n} of the essay talks about learning ancient Greek on the island of Samos in summer."
    for n in range(12)
)
_EMAIL = f"<html><body><a href='https://x.co/track'>Read on web</a><p>{_ESSAY}</p><p>Unsubscribe</p></body></html>"
_WEB_PAGE = f"<html><head><script>var x = 1;</script></head><body><nav>Home About</nav><article>{_ESSAY}</article></body></html>"
_HOMEPAGE = "<html><body>" + " ".join(f"<h2>Some other post number {n} about a different topic</h2>" for n in range(30)) + "</body></html>"
_TEASER = f"<html><body><p>{_ESSAY[:300]}</p><p>Subscribe to keep reading</p></body></html>"


def _pages(pages: dict[str, str]) -> web_version.FetchFn:
    def fetch(url: str) -> tuple[str, str]:
        if url not in pages:
            raise OSError("unreachable")
        return url, pages[url]
    return fetch


def _never_fetch(url: str) -> tuple[str, str]:
    raise AssertionError(f"fetched {url}")


def test_substack_post_url_drops_tracking() -> None:
    html = '<a href="https://open.substack.com/pub/ashleydzhang/p/the-education-of-a-humanist?utm_source=email&amp;r=2eprws">Read in app</a>'
    assert web_version.substack_post_url(html) == "https://open.substack.com/pub/ashleydzhang/p/the-education-of-a-humanist"


def test_substack_post_url_empty_without_a_post_link() -> None:
    assert web_version.substack_post_url('<a href="https://example.com/view?id=1">View in browser</a>') == ""


def test_strip_tracking_keeps_meaningful_params() -> None:
    url = "https://a.co/p/x?id=7&utm_source=newsletter&triedRedirect=true#top"
    assert web_version.strip_tracking(url) == "https://a.co/p/x?id=7"


def test_strip_tracking_keeps_the_other_params_exactly_as_written() -> None:
    # Order, percent-encoding, and a bare flag survive; only the trackers go.
    url = "https://a.co/s?q=a%2Fb+c&r=2eprws&flag&ref=email&utm%5Fmedium=x&mc_cid=1&mc_eid=2&p=3"
    assert web_version.strip_tracking(url) == "https://a.co/s?q=a%2Fb+c&flag&p=3"


def test_strip_tracking_leaves_a_clean_url_alone() -> None:
    assert web_version.strip_tracking("https://a.co/p/x") == "https://a.co/p/x"
    assert web_version.strip_tracking("https://a.co/p/x?utm_source=e") == "https://a.co/p/x"


def test_coverage_high_for_the_same_essay_low_for_other_pages() -> None:
    assert web_version.text_coverage(_EMAIL, _WEB_PAGE) > 0.9
    assert web_version.text_coverage(_EMAIL, _HOMEPAGE) == 0.0
    assert web_version.text_coverage(_EMAIL, _TEASER) < web_version.MATCH_THRESHOLD


def test_coverage_zero_when_the_email_is_too_short_to_judge() -> None:
    assert web_version.text_coverage("<p>Short note.</p>", "<p>Short note.</p>") == 0.0


def test_find_web_version_returns_the_clean_address_the_fetch_landed_on() -> None:
    def fetch(url: str) -> tuple[str, str]:
        assert url == "https://x.co/track"
        return "https://pub.co/essay?utm_source=email", _WEB_PAGE

    assert web_version.find_web_version(_EMAIL, ["https://x.co/track"], fetch) == "https://pub.co/essay"


def test_find_web_version_skips_a_wrong_page_for_a_later_right_one() -> None:
    fetch = _pages({"https://pub.co/": _HOMEPAGE, "https://pub.co/essay": _WEB_PAGE})
    found = web_version.find_web_version(_EMAIL, ["https://pub.co/", "", "https://pub.co/essay"], fetch)
    assert found == "https://pub.co/essay"


def test_find_web_version_prefers_the_earlier_candidate_when_both_match() -> None:
    fetch = _pages({"https://a.co/essay": _WEB_PAGE, "https://b.co/essay": _WEB_PAGE})
    found = web_version.find_web_version(_EMAIL, ["https://a.co/essay", "https://b.co/essay"], fetch)
    assert found == "https://a.co/essay"


def test_find_web_version_does_not_wait_on_a_later_candidate_once_one_matches() -> None:
    release = threading.Event()

    def fetch(url: str) -> tuple[str, str]:
        if url == "https://slow.co/essay":
            release.wait(5)
        return url, _WEB_PAGE

    started = time.monotonic()
    try:
        found = web_version.find_web_version(_EMAIL, ["https://pub.co/essay", "https://slow.co/essay"], fetch)
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert found == "https://pub.co/essay"
    assert elapsed < 2


def test_find_web_version_fetches_the_candidates_at_once() -> None:
    # Each fetch takes 1s and the right page is the second: one after the other is 2s.
    def fetch(url: str) -> tuple[str, str]:
        threading.Event().wait(1)
        return url, _WEB_PAGE if url.endswith("essay") else _HOMEPAGE

    started = time.monotonic()
    found = web_version.find_web_version(_EMAIL, ["https://pub.co/", "https://pub.co/essay"], fetch)
    assert found == "https://pub.co/essay"
    assert time.monotonic() - started < 1.8


def test_find_web_version_does_not_fetch_for_an_email_too_short_to_judge() -> None:
    assert web_version.find_web_version("<p>Short note.</p>", ["https://pub.co/essay"], _never_fetch) == ""


def test_find_web_version_ignores_non_web_candidates() -> None:
    assert web_version.find_web_version(_EMAIL, ["", "  ", "mailto:a@b.co", "/relative"], _never_fetch) == ""


@pytest.mark.parametrize("pages", [{}, {"https://pub.co/essay": _TEASER}, {"https://pub.co/essay": _HOMEPAGE}])
def test_find_web_version_empty_when_nothing_confirms(pages: dict[str, str]) -> None:
    assert web_version.find_web_version(_EMAIL, ["https://pub.co/essay"], _pages(pages)) == ""


# -- the real fetcher, against a local server --


class _Site(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def _page(self, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _status(self, code: int, location: str = "") -> None:
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/track":
            self._status(302, "/essay?utm_source=email&id=7")
        elif self.path.startswith("/essay"):
            # Like many publications: no page for anything that isn't a browser.
            if "Mozilla" not in self.headers.get("User-Agent", ""):
                self._status(403)
            else:
                self._page(_WEB_PAGE.encode())
        elif self.path == "/latin1":
            self._page("<p>café</p>".encode("latin-1"), "text/html; charset=iso-8859-1")
        elif self.path == "/big":
            self._page(b"<p>" + b"x" * 5000 + b"</p>")
        elif self.path == "/pdf":
            self._page(b"%PDF-1.4", "application/pdf")
        elif self.path == "/bad-charset":
            self._page(b"<p>hi</p>", "text/html; charset=klingon")
        elif self.path == "/forbidden":
            self._status(403)
        elif self.path == "/loop":
            self._status(302, "/loop")
        elif self.path == "/garbage":
            self.wfile.write(b"not http at all\r\n\r\n")
        elif self.path == "/trickle":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            for _ in range(40):
                self.wfile.write(b"<p>more</p>")
                self.wfile.flush()
                threading.Event().wait(0.1)


@pytest.fixture
def site() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_fetch_page_follows_redirects_as_a_browser(site: str) -> None:
    final_url, html = web_version.fetch_page(f"{site}/track")
    assert final_url == f"{site}/essay?utm_source=email&id=7"
    assert "learning ancient Greek" in html


def test_fetch_page_decodes_the_declared_charset(site: str) -> None:
    assert "café" in web_version.fetch_page(f"{site}/latin1")[1]


def test_fetch_page_keeps_at_most_the_size_cap(site: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_version, "_MAX_PAGE_BYTES", 1000)
    monkeypatch.setattr(web_version, "_READ_CHUNK_BYTES", 300)
    assert len(web_version.fetch_page(f"{site}/big")[1]) == 1000


def test_fetch_page_gives_up_on_a_page_that_trickles_in(site: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Every read arrives well inside the socket timeout; only the total limit stops it.
    monkeypatch.setattr(web_version, "_FETCH_TIMEOUT_SECONDS", 1.0)
    started = time.monotonic()
    with pytest.raises(web_version.PageTooSlowError):
        web_version.fetch_page(f"{site}/trickle")
    assert time.monotonic() - started < 2.5


def test_find_web_version_with_the_real_fetcher_saves_the_clean_page(site: str) -> None:
    assert web_version.find_web_version(_EMAIL, [f"{site}/track"]) == f"{site}/essay?id=7"


@pytest.mark.parametrize("path", ["/pdf", "/bad-charset", "/forbidden", "/loop", "/garbage", "/trickle", "/latin1"])
def test_find_web_version_with_the_real_fetcher_never_raises(
    site: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_version, "_FETCH_TIMEOUT_SECONDS", 1.0)
    assert web_version.find_web_version(_EMAIL, [f"{site}{path}"]) == ""


@pytest.mark.parametrize("url", ["http://127.0.0.1:9/closed", "http://exa mple.com/", "http://[bad/", "https://"])
def test_find_web_version_with_the_real_fetcher_survives_bad_addresses(url: str) -> None:
    assert web_version.find_web_version(_EMAIL, [url]) == ""
