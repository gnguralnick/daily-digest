import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from daily_digest import links


def test_resolve_leaves_non_http_urls_untouched() -> None:
    # Nothing to follow -- and no network call is made for these.
    assert links.resolve_final_url("") == ""
    assert links.resolve_final_url("mailto:a@b.co") == "mailto:a@b.co"
    assert links.resolve_final_url("ftp://x.co/f") == "ftp://x.co/f"


def test_resolve_returns_original_when_unreachable() -> None:
    # An unroutable host resolves to nothing; we fall back to the input URL so a
    # save never fails on a bad link. (No real network dependency: the connect
    # fails fast locally.)
    url = "http://127.0.0.1:9/never-listening"
    assert links.resolve_final_url(url, timeout=0.2) == url


class _Redirector(BaseHTTPRequestHandler):
    """/wrap -> /hop -> /article, where /article refuses non-browsers (403), like a news site."""

    def _answer(self) -> None:
        if self.path == "/wrap":
            self.send_response(302)
            self.send_header("Location", "/hop")
        elif self.path == "/hop":
            address = self.server.server_address
            assert isinstance(address, tuple)  # an AF_INET server's address is (host, port)
            self.send_response(301)
            self.send_header("Location", f"http://127.0.0.1:{address[1]}/article?gift=1")
        elif self.path == "/head-refused" and self.command == "HEAD":
            self.send_response(405)
        elif self.path == "/head-refused":
            self.send_response(302)
            self.send_header("Location", "/article?via=get")
        elif self.path == "/tracker-wrap":
            self.send_response(302)
            self.send_header("Location", "/tracker")
        elif self.path == "/tracker" and self.command == "HEAD":
            # A click tracker in the middle of the chain that refuses HEAD.
            self.send_response(405)
        elif self.path == "/tracker":
            self.send_response(302)
            self.send_header("Location", "/article?via=tracker")
        elif self.path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
        elif self.path == "/to-dead-host":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/gone")
        elif self.path.startswith("/article"):
            self.send_response(403)
        else:
            self.send_response(200)
        self.end_headers()

    do_HEAD = _answer
    do_GET = _answer

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def redirector() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Redirector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


def test_resolve_keeps_the_destination_even_when_it_refuses_bots(redirector: str) -> None:
    # The wrapper's whole chain is followed; the destination's 403 doesn't lose it.
    assert links.resolve_final_url(f"{redirector}/wrap", timeout=2) == f"{redirector}/article?gift=1"


def test_resolve_falls_back_to_get_when_head_goes_nowhere(redirector: str) -> None:
    assert links.resolve_final_url(f"{redirector}/head-refused", timeout=2) == f"{redirector}/article?via=get"


def test_resolve_leaves_a_direct_link_alone(redirector: str) -> None:
    assert links.resolve_final_url(f"{redirector}/plain", timeout=2) == f"{redirector}/plain"


def test_resolve_retries_a_mid_chain_hop_that_refuses_head(redirector: str) -> None:
    # The tracker answers HEAD with 405 but GET with the redirect: stopping at the
    # tracker would save the very wrapper link this exists to remove.
    assert links.resolve_final_url(f"{redirector}/tracker-wrap", timeout=2) == f"{redirector}/article?via=tracker"


def test_resolve_gives_up_on_a_redirect_loop(redirector: str) -> None:
    # A self-redirect never lands; the walk is capped instead of hanging, and the
    # input (it is its own last hop) comes back.
    assert links.resolve_final_url(f"{redirector}/loop", timeout=2) == f"{redirector}/loop"


def test_resolve_keeps_the_original_when_a_later_hop_is_unreachable(redirector: str) -> None:
    url = f"{redirector}/to-dead-host"
    assert links.resolve_final_url(url, timeout=0.5) == url

