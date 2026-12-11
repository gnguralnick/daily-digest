"""Browser tests for the digest page's client-side triage flow.

The per-email triage (pick a destination, dismiss, the card falls away and the
"to go" count ticks down), "view original", and the reading-list modal are pure
client-side JavaScript with no server counterpart, so they are exercised the only
way that is faithful: load the real page in a real browser against a throwaway
in-process server whose Gmail transport is a fake, then drive and assert on the
rendered UI. No Gmail network is touched -- the dismiss POST lands on the fake.

An integration test (browser-driven) on Fortress, the workspace's browser; a
browser that cannot launch fails the run rather than skipping it.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from daily_digest import hidden_senders, reading_list
from daily_digest.models import ArticleItem, Category, EventItem
from daily_digest.runner import DATA_DIR, app, state
from daily_digest.testing import (
    FakeCurl,
    body_content,
    build_digest,
    build_digest_email,
    build_pr_card,
    build_pr_update,
    sent_messages,
)
from playwright.sync_api import Browser, Page, Route, sync_playwright
from werkzeug.serving import make_server

pytestmark = [
    pytest.mark.browser,
    # Real Chromium cannot start on the GitHub Actions runner; skip there. The
    # tests still run locally / on offload (mirrors pr_review + libs/browser).
    pytest.mark.skipif(
        os.environ.get("GITHUB_ACTIONS") == "true",
        reason="real Chromium can't start under the GitHub Actions runner; runs locally / on offload",
    ),
    # Chromium cold-start lives in module fixtures (excluded by timeout_func_only);
    # the bodies only do fast page actions. Set a generous explicit ceiling anyway.
    pytest.mark.timeout(120, func_only=False),
]

_PORT = 18894


@pytest.fixture(scope="module")
def served_url() -> Iterator[str]:
    """A throwaway in-process daily-digest server on an alternate port."""
    server = make_server("127.0.0.1", _PORT, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{_PORT}/"
    finally:
        server.shutdown()
        thread.join(timeout=5.0)


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        instance = pw.chromium.launch(executable_path="/opt/fortress/tilion-fortress/tilion", args=["--no-sandbox"])
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def digest_page(
    served_url: str, browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Page, FakeCurl]]:
    """A loaded digest page backed by a two-card digest and a fake Gmail transport.

    ``state.digest`` and the injected fake are set here (after the autouse reset in
    conftest), so the module-scoped server renders them on the next request.
    """
    # The page's first reading-list fetch must see test data, not the user's list.
    monkeypatch.chdir(tmp_path)
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    state.digest = build_digest(
        [
            build_digest_email(
                message_id="m-need",
                subject="Please sign the lease",
                category=Category.NEEDS_YOU,
                body_html="<h1>Sign here</h1>",
            ),
            build_digest_email(
                message_id="m-read",
                subject="The Weekly Roundup",
                category=Category.READING,
                articles=[ArticleItem(title="A great essay", url="https://x.co/essay")],
                events=[EventItem(name="Launch party", url="https://x.co/event", when="Jul 22", location="SF")],
            ),
        ]
    )
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    page.goto(served_url)
    page.wait_for_selector(".card")
    try:
        yield page, curl
    finally:
        page.close()


def _reveal(page: Page, selector: str) -> None:
    """Open every folded part of a card (a line's detail, an issue's "More")."""
    page.locator(selector).evaluate("c => c.querySelectorAll('details').forEach(d => { d.open = true; })")


def test_two_cards_render_with_to_go_count(digest_page: tuple[Page, FakeCurl]) -> None:
    page, _curl = digest_page
    assert page.locator(".card").count() == 2
    assert page.locator("#progress-line").inner_text().strip() == "2 to go"


def test_triage_selection_toggles_pressed_state(digest_page: tuple[Page, FakeCurl]) -> None:
    page, _curl = digest_page
    card = page.locator('.card[data-id="m-need"]')
    card.locator('.triage button[data-decision="archive"]').click()
    assert card.locator('.triage button[data-decision="archive"]').get_attribute("aria-pressed") == "true"
    assert card.locator('.triage button[data-decision="keep"]').get_attribute("aria-pressed") == "false"


def test_dismiss_applies_decision_to_gmail_and_removes_card(digest_page: tuple[Page, FakeCurl]) -> None:
    page, curl = digest_page
    card = page.locator('.card[data-id="m-need"]')
    card.locator('.triage button[data-decision="archive"]').click()
    card.locator("button.dismiss").click()

    # The card falls away and the "to go" count ticks down.
    page.wait_for_selector('.card[data-id="m-need"]', state="detached")
    assert page.locator(".card").count() == 1
    assert page.locator("#progress-line").inner_text().strip() == "1 to go"

    # The archive decision was applied to Gmail immediately (per-email dismiss).
    assert curl.posts_to("/messages/m-need/modify") == [{"removeLabelIds": ["INBOX", "UNREAD"]}]


def test_dismissing_all_cards_shows_caught_up(digest_page: tuple[Page, FakeCurl]) -> None:
    page, _curl = digest_page
    for message_id in ("m-need", "m-read"):
        page.locator(f'.card[data-id="{message_id}"] button.dismiss').click()
        page.wait_for_selector(f'.card[data-id="{message_id}"]', state="detached")
    caught_up = page.locator("#caught-up")
    caught_up.wait_for(state="visible")
    assert "all caught up" in caught_up.inner_text().lower()


def test_dismiss_defaults_to_archive_but_needs_you_to_keep(digest_page: tuple[Page, FakeCurl]) -> None:
    # With no destination picked, ordinary mail archives; a Needs-you card stays
    # in the inbox (marked read), so an action item never leaves it by default.
    page, curl = digest_page
    page.locator('.card[data-id="m-read"] button.dismiss').click()
    page.wait_for_selector('.card[data-id="m-read"]', state="detached")
    assert curl.posts_to("/messages/m-read/modify") == [{"removeLabelIds": ["INBOX", "UNREAD"]}]
    page.locator('.card[data-id="m-need"] button.dismiss').click()
    page.wait_for_selector('.card[data-id="m-need"]', state="detached")
    assert curl.posts_to("/messages/m-need/modify") == [{"removeLabelIds": ["UNREAD"]}]


def test_undo_restores_dismissed_card_and_reverses_gmail(digest_page: tuple[Page, FakeCurl]) -> None:
    page, curl = digest_page
    page.locator('.card[data-id="m-need"] button.dismiss').click()
    page.wait_for_selector('.card[data-id="m-need"]', state="detached")

    # An undo toast appears; clicking it slides the card back and reverses Gmail.
    page.locator(".undo-toast .undo-btn").first.click()
    page.wait_for_selector('.card[data-id="m-need"]')
    assert page.locator(".card").count() == 2
    assert page.locator("#progress-line").inner_text().strip() == "2 to go"
    # Kept (the Needs-you default), then undone: read, then unread again.
    posts = curl.posts_to("/messages/m-need/modify")
    assert posts[0] == {"removeLabelIds": ["UNREAD"]} and len(posts) == 2


def test_finalize_all_processes_every_remaining_card(digest_page: tuple[Page, FakeCurl]) -> None:
    page, curl = digest_page
    page.locator("#finalize-all").click()
    page.locator("#caught-up").wait_for(state="visible")
    assert page.locator(".card").count() == 0
    # Each remaining email went to its chosen destination: the Needs-you card
    # stays in the inbox (Keep), the newsletter is archived.
    assert curl.posts_to("/messages/m-need/modify") == [{"removeLabelIds": ["UNREAD"]}]
    assert curl.posts_to("/messages/m-read/modify") == [{"removeLabelIds": ["INBOX", "UNREAD"]}]


def test_finalize_recovers_when_post_response_is_lost(digest_page: tuple[Page, FakeCurl]) -> None:
    # The start request's response is dropped in transit, but the run is actually
    # in flight server-side. The client must attach to it via the status poll and
    # clear the cards as they land -- never falsely claim nothing happened.
    page, _curl = digest_page
    page.route("**/api/act-all", lambda route: route.abort())  # start response lost
    calls = {"n": 0}

    def handle_status(route: Route) -> None:
        calls["n"] += 1
        # First hit (the client's "is a run actually going?" check) reports running;
        # the next poll reports the finished run with both items applied.
        run_state = "running" if calls["n"] < 2 else "done"
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "state": run_state, "total": 2, "done": 2, "ok": True,
                "results": [{"message_id": "m-need", "ok": True}, {"message_id": "m-read", "ok": True}],
            }),
        )

    page.route("**/api/act-all/status", handle_status)
    page.locator("#finalize-all").click()
    page.locator("#caught-up").wait_for(state="visible")
    assert page.locator(".card").count() == 0
    assert page.locator("#finalize-error").is_hidden()


def test_finalize_recovers_when_run_already_completed(digest_page: tuple[Page, FakeCurl]) -> None:
    # The start response is lost AND the (small) run already finished before the
    # client checks -- status reports "done", not "running". The client must still
    # reconcile from the results rather than falsely reporting failure.
    page, _curl = digest_page
    page.route("**/api/act-all", lambda route: route.abort())  # start response lost
    page.route(
        "**/api/act-all/status",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "state": "done", "total": 2, "done": 2, "ok": True,
                "results": [{"message_id": "m-need", "ok": True}, {"message_id": "m-read", "ok": True}],
            }),
        ),
    )
    page.locator("#finalize-all").click()
    page.locator("#caught-up").wait_for(state="visible")
    assert page.locator(".card").count() == 0
    assert page.locator("#finalize-error").is_hidden()


def test_finalize_reports_failure_when_no_run_started(digest_page: tuple[Page, FakeCurl]) -> None:
    # Start request failed AND no run is in flight (status stays idle): the cards
    # remain and the user is told to try again, not that it silently worked.
    page, _curl = digest_page
    page.route("**/api/act-all", lambda route: route.abort())
    page.route(
        "**/api/act-all/status",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"state": "idle", "total": 0, "done": 0, "ok": true, "results": []}',
        ),
    )
    page.locator("#finalize-all").click()
    error = page.locator("#finalize-error")
    error.wait_for(state="visible")
    assert "try again" in error.inner_text().lower()
    assert page.locator(".card").count() == 2


def test_reading_list_open_all_launches_saved_articles(
    digest_page: tuple[Page, FakeCurl], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    page, _curl = digest_page
    # Save one article so the reading list is non-empty.
    page.locator('.card[data-id="m-read"] button.readlater').first.click()
    page.wait_for_function(
        "() => document.getElementById('rl-count').textContent === '1'"
    )
    # Stub window.open so we can observe which URLs "Open all" launches. The
    # arrow-function wrapper makes the evaluate return undefined -- returning the
    # stub function itself makes Playwright's serializer invoke it (a spurious
    # window.open call), so keep the assignment inside the body.
    page.evaluate("() => { window.__opened = []; window.open = (u) => { window.__opened.push(u); return null; }; }")
    page.locator("#open-readinglist").click()
    page.wait_for_selector("#rl-openall:not([hidden])")
    page.locator("#rl-openall").click()
    assert page.evaluate("() => window.__opened") == ["https://x.co/essay"]


def test_reading_list_remove_all_clears_the_list(
    digest_page: tuple[Page, FakeCurl], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    page, _curl = digest_page
    # Save two articles so "Remove all" has something to clear.
    page.locator('.card[data-id="m-read"] button.readlater').first.click()
    page.wait_for_function("() => document.getElementById('rl-count').textContent === '1'")
    page.locator("#open-readinglist").click()
    page.wait_for_selector("#rl-clearall:not([hidden])")
    # Confirm the destructive prompt, then the list empties.
    page.on("dialog", lambda dialog: dialog.accept())
    page.locator("#rl-clearall").click()
    page.wait_for_function("() => document.getElementById('rl-count').textContent === '0'")
    assert page.locator("#rl-body .rl-item").count() == 0
    assert page.locator("#rl-clearall").is_hidden()


def test_save_event_adds_to_events_widget_and_open_all_launches_it(
    digest_page: tuple[Page, FakeCurl], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    page, _curl = digest_page
    # Events from every email are listed together; saving one bumps the Events
    # widget count -- not the reading-list one.
    _reveal(page, "#sec-events")
    page.locator('#sec-events button.save-event').first.click()
    page.wait_for_function("() => document.getElementById('ev-count').textContent === '1'")
    assert page.locator("#rl-count").inner_text() == "0"

    # Open all launches the saved event's URL in a new tab.
    page.evaluate("() => { window.__opened = []; window.open = (u) => { window.__opened.push(u); return null; }; }")
    page.locator("#open-eventlist").click()
    page.wait_for_selector("#ev-openall:not([hidden])")
    page.locator("#ev-openall").click()
    assert page.evaluate("() => window.__opened") == ["https://x.co/event"]


def test_a_section_and_its_bar_entry_hide_once_emptied(served_url: str, browser: Browser) -> None:
    """Clearing a section's last line hides the section and its section-bar entry.

    A pull request and an ordinary email fill two sections. Dismissing the pull
    request empties Work, so neither its heading nor its bar link may hang over
    nothing; Reading is untouched.
    """
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    state.digest = build_digest(
        [build_digest_email(message_id="e1", subject="An ordinary email", category=Category.READING)],
        pull_requests=[build_pr_card(key="o/r#1", owner="o", repo="r", number=1, title="A real change",
                                     updates=[build_pr_update(message_id="g1", actor="Reviewer", reason="reviewed")])],
    )
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    try:
        page.goto(served_url)
        work = page.locator("#sec-work")
        assert work.is_visible() and "r #1" in work.inner_text()
        assert page.locator('[data-count-for="work"]').inner_text() == "1"
        work.locator("button.dismiss").click()
        page.wait_for_selector("#sec-work", state="hidden")
        assert page.locator('[data-nav="work"]').is_hidden()
        assert page.locator("#sec-reading").is_visible()
    finally:
        page.close()


def test_view_original_opens_sandboxed_modal(digest_page: tuple[Page, FakeCurl]) -> None:
    page, _curl = digest_page
    page.locator('.card[data-id="m-need"] button.view-original').click()
    page.wait_for_selector("#modal.show")
    src = page.locator("#modal-frame").get_attribute("src")
    assert src is not None and src.endswith("api/original/m-need")


def test_read_later_saves_to_reading_list(digest_page: tuple[Page, FakeCurl], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    page, _curl = digest_page
    read_later = page.locator('.card[data-id="m-read"] button.readlater').first
    read_later.click()
    # The button flips to pressed, and the header count badge reflects the save.
    page.wait_for_function(
        "() => document.getElementById('rl-count').textContent === '1'"
    )
    assert read_later.get_attribute("aria-pressed") == "true"
    # The save names the email it came from, so the reader can see who shared it.
    (saved,) = reading_list.load(DATA_DIR)
    assert saved.url == "https://x.co/essay"
    assert saved.sender is not None
    assert (saved.sender.message_id, saved.sender.email) == ("m-read", "sender@example.com")
    assert saved.sender.gmail_url.endswith("#all/m-read")
    assert saved.content_html == ""  # a linked article, not the email itself


def test_read_later_on_an_email_that_is_the_article_saves_its_body(
    served_url: str, browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The email body is the article (a letter, a Substack post): the save carries
    # the email's own HTML and its sender, and keeps the Gmail link as given.
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    email = build_digest_email(
        message_id="m-letter", subject="Thoughts on the garden", sender_name="Grandpa Joe",
        sender_email="joe@family.org", body_html="<p>The tomatoes came in early.</p>",
    )
    email.processed.article_in_body = True
    state.digest = build_digest([email])
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    try:
        page.goto(served_url)
        page.locator('.card[data-id="m-letter"] button.readlater').click()
        page.wait_for_function("() => document.getElementById('rl-count').textContent === '1'")
    finally:
        page.close()
    (saved,) = reading_list.load(DATA_DIR)
    assert saved.url == "https://mail.google.com/mail/u/0/#all/m-letter"
    assert saved.content_html == "<p>The tomatoes came in early.</p>"
    assert saved.sender is not None
    assert (saved.sender.name, saved.sender.is_newsletter) == ("Grandpa Joe", False)


_ESSAY = " ".join(f"Paragraph {n} of the essay is about learning Greek on Samos one summer." for n in range(12))


def test_read_later_on_an_emailed_essay_saves_its_web_page_and_unsaves_it(
    served_url: str, browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The essay is also on the web: the save stores that page's address, the
    # button stays disabled while the page is checked, and a second click
    # removes the item by the address that was stored, not the button's Gmail link.
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    fetch_started = threading.Event()
    release_fetch = threading.Event()

    def fetch(url: str) -> tuple[str, str]:
        fetch_started.set()
        release_fetch.wait(10)
        return "https://pub.co/essay?utm_source=email", f"<article>{_ESSAY}</article>"

    app.config["DAILY_DIGEST_FETCH_PAGE"] = fetch
    email = build_digest_email(
        message_id="m-essay", subject="On learning Greek", body_html=f"<p>{_ESSAY}</p>",
        primary_url="https://news.cmail19.com/t/abc",
    )
    email.processed.article_in_body = True
    state.digest = build_digest([email])
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    try:
        page.goto(served_url)
        button = page.locator('.card[data-id="m-essay"] button.readlater')
        button.click()
        assert fetch_started.wait(10)
        assert button.get_attribute("aria-pressed") == "true"
        assert button.is_disabled()
        release_fetch.set()
        page.wait_for_function("() => document.getElementById('rl-count').textContent === '1'")
        page.wait_for_function("() => !document.querySelector('.card[data-id=\"m-essay\"] button.readlater').disabled")
        assert button.get_attribute("data-url") == "https://pub.co/essay"
        (saved,) = reading_list.load(DATA_DIR)
        assert (saved.url, saved.content_html) == ("https://pub.co/essay", "")
        button.click()
        page.wait_for_function("() => document.getElementById('rl-count').textContent === '0'")
        assert button.get_attribute("aria-pressed") == "false"
        assert reading_list.load(DATA_DIR) == []
    finally:
        release_fetch.set()
        page.close()


def test_reply_opens_prefilled_compose_and_sends(digest_page: tuple[Page, FakeCurl]) -> None:
    page, curl = digest_page
    page.locator('.card[data-id="m-need"] .compose-btn[data-mode="reply"]').click()
    page.locator("#compose-modal.show").wait_for()
    assert page.locator("#compose-to").input_value() == "sender@example.com"
    assert page.locator("#compose-subject").input_value() == "Re: Please sign the lease"
    page.locator("#compose-body").fill("Signed, thanks")
    page.locator("#compose-send").click()
    page.locator("#compose-modal.show").wait_for(state="detached")
    page.locator(".undo-toast", has_text="Reply sent.").wait_for()
    [(body, sent)] = sent_messages(curl)
    assert body["threadId"] == "t1"
    assert "Signed, thanks" in body_content(sent, "plain")
    # The card stays; replying doesn't triage it.
    assert page.locator('.card[data-id="m-need"]').count() == 1


def test_forward_requires_a_recipient(digest_page: tuple[Page, FakeCurl]) -> None:
    page, curl = digest_page
    _reveal(page, '.card[data-id="m-read"]')
    page.locator('.card[data-id="m-read"] .compose-btn[data-mode="forward"]').click()
    assert page.locator("#compose-subject").input_value() == "Fwd: The Weekly Roundup"
    page.locator("#compose-send").click()
    assert page.locator("#compose-error").inner_text() == "Add at least one recipient."
    assert sent_messages(curl) == []
    page.locator("#compose-to").fill("bob@example.com")
    page.locator("#compose-send").click()
    page.locator(".undo-toast", has_text="Forwarded.").wait_for()
    [(_body, sent)] = sent_messages(curl)
    assert sent["To"] == "bob@example.com"


def test_hide_sender_moves_their_cards_into_hidden_group(
    served_url: str, browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    state.digest = build_digest([
        build_digest_email(message_id="n1", subject="Deal one", sender_name="Shop", sender_email="shop@example.com"),
        build_digest_email(message_id="f1", subject="Hi", sender_email="friend@example.com"),
        build_digest_email(message_id="n2", subject="Deal two", sender_name="Shop", sender_email="shop@example.com"),
    ])
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    try:
        page.goto(served_url)
        group = page.locator("#hidden-group")
        assert group.is_hidden()
        _reveal(page, '.card[data-id="n1"]')
        page.locator('.card[data-id="n1"] .sender-toggle').click()
        group.wait_for(state="visible")
        assert page.locator("#hidden-count").inner_text() == "2"
        assert page.locator('#hidden-stack .card[data-id="n1"]').count() == 1
        assert page.locator('#hidden-stack .card[data-id="n2"]').count() == 1
        assert page.locator('#hidden-stack .card[data-id="f1"]').count() == 0
        # Collapsed by default; the summary opens it.
        assert not page.locator('.card[data-id="n1"]').is_visible()
        page.locator("#hidden-group > summary").click()
        assert page.locator('.card[data-id="n1"]').is_visible()
        # Remembered for later digests.
        page.reload()
        assert page.locator('#hidden-stack .card[data-id="n2"]').count() == 1
        # Unhide puts them back in the main list.
        page.locator("#hidden-group > summary").click()
        _reveal(page, '.card[data-id="n2"]')
        page.locator('.card[data-id="n2"] .sender-toggle').click()
        page.wait_for_selector('#hidden-group', state="hidden")
        assert page.locator('#hidden-stack .card').count() == 0
        assert page.locator(".card").count() == 3
    finally:
        page.close()


def test_failed_unhide_says_so_and_leaves_the_card_hidden(
    served_url: str, browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    hidden_senders.hide(DATA_DIR, "shop@example.com")
    state.digest = build_digest([
        build_digest_email(message_id="n1", subject="Deal", sender_email="shop@example.com"),
        build_digest_email(message_id="f1", subject="Hi", sender_email="friend@example.com"),
    ])
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    try:
        page.goto(served_url)
        # Hidden mail sits in the collapsed group at the bottom, out of the sections.
        assert page.locator('#hidden-stack .card[data-id="n1"]').count() == 1
        assert page.locator('#hidden-stack .card[data-id="f1"]').count() == 0
        page.locator("#hidden-group > summary").click()
        _reveal(page, '.card[data-id="n1"]')
        page.route("**/api/senders/unhide", lambda route: route.fulfill(status=500, body="{}"))
        toggle = page.locator('.card[data-id="n1"] .sender-toggle')
        toggle.click()
        page.locator(".undo-toast", has_text="Couldn't unhide that sender.").wait_for()
        assert toggle.is_enabled()
        assert page.locator('#hidden-stack .card[data-id="n1"]').count() == 1
        assert hidden_senders.addresses(DATA_DIR) == {"shop@example.com"}
    finally:
        page.close()


def _fold_digest() -> None:
    """Two ride receipts that fold into one line, plus one ordinary email."""
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    state.digest = build_digest([
        build_digest_email(message_id="u1", subject="Your ride", category=Category.RECEIPT,
                           sender_email="uber@uber.com", sender_name="Uber", merge_key="trip", date_sort=2.0),
        build_digest_email(message_id="u2", subject="Your ride", category=Category.RECEIPT,
                           sender_email="uber@uber.com", sender_name="Uber", merge_key="trip", date_sort=1.0),
        build_digest_email(message_id="x", subject="Hello", category=Category.OTHER),
    ])


def test_triage_inside_a_folded_line_neither_toggles_it_and_files_every_email(served_url: str, browser: Browser) -> None:
    _fold_digest()
    curl = app.config["DAILY_DIGEST_CURL"]
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    try:
        page.goto(served_url)
        fold = page.locator('.card.fold[data-ids="u1,u2"]')
        assert page.locator("#progress-line").inner_text().strip() == "3 to go"
        # Receipts default to Receipts; pick Archive instead.
        fold.locator('.triage button[data-decision="archive"]').click()
        assert fold.locator("details").evaluate("d => d.open") is False
        assert fold.locator('.triage button[data-decision="archive"]').get_attribute("aria-pressed") == "true"
        fold.locator("button.dismiss").click()
        page.wait_for_selector('.card.fold[data-ids="u1,u2"]', state="detached")
        assert page.locator("#progress-line").inner_text().strip() == "1 to go"
        for message_id in ("u1", "u2"):
            assert curl.posts_to(f"/messages/{message_id}/modify") == [{"removeLabelIds": ["INBOX", "UNREAD"]}]
    finally:
        page.close()


def test_finalize_keeps_a_folded_line_whose_email_failed(served_url: str, browser: Browser) -> None:
    """A fold whose second email fails to file stays, holding only that email."""
    _fold_digest()
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    page.route("**/api/act-all", lambda route: route.fulfill(status=200, content_type="application/json", body="{}"))
    page.route(
        "**/api/act-all/status",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "state": "done", "total": 3, "done": 3, "ok": False,
                "results": [
                    {"message_id": "u1", "ok": True},
                    {"message_id": "u2", "ok": False, "error": "quota"},
                    {"message_id": "x", "ok": True},
                ],
            }),
        ),
    )
    try:
        page.goto(served_url)
        page.locator("#finalize-all").click()
        page.locator("#finalize-error").wait_for(state="visible")
        assert page.locator(".card").count() == 1
        assert page.locator(".card.fold").get_attribute("data-ids") == "u2"
        assert page.locator("#progress-line").inner_text().strip() == "1 to go"
        assert page.locator("#finalize-error").inner_text() == "Filed 2, but 1 couldn't be sent (quota). They're still here — try again."
    finally:
        page.close()


def test_on_a_phone_nothing_scrolls_sideways_and_a_line_files_by_tapping(served_url: str, browser: Browser) -> None:
    _fold_digest()
    curl = app.config["DAILY_DIGEST_CURL"]
    context = browser.new_context(viewport={"width": 393, "height": 852}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        page.goto(served_url)
        page.wait_for_selector(".card")
        assert page.evaluate("document.documentElement.scrollWidth") <= 393
        card = page.locator('.card[data-id="x"]')
        card.locator('.triage button[data-decision="keep"]').tap()
        card.locator("button.dismiss").tap()
        page.wait_for_selector('.card[data-id="x"]', state="detached")
        assert curl.posts_to("/messages/x/modify") == [{"removeLabelIds": ["UNREAD"]}]
        assert page.evaluate("document.documentElement.scrollWidth") <= 393
    finally:
        context.close()


def _heading_count(page: Page, group: str) -> str:
    return page.locator(".grp .gh", has_text=group).locator("[data-group-count]").inner_text()


def test_group_and_newsletter_counts_follow_dismiss_undo_hide_and_finalize(
    served_url: str, browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The small counts in group headings and a newsletter's "N issues" track the lines left."""
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    state.digest = build_digest([
        build_digest_email(message_id="t1", sender_email="air@x.com", category=Category.OTHER, group="Travel & bookings"),
        build_digest_email(message_id="t2", sender_email="hotel@x.com", category=Category.OTHER, group="Travel & bookings"),
        build_digest_email(message_id="t3", sender_email="hotel@x.com", category=Category.OTHER, group="Travel & bookings"),
        *[build_digest_email(message_id=f"n{i}", subject=f"TLDR {i}", category=Category.READING,
                             sender_name="TLDR", sender_email="tldr@x.com", date_sort=float(i)) for i in range(3)],
    ])
    page = browser.new_page(viewport={"width": 1100, "height": 900})
    issues = page.locator(".nl", has_text="TLDR").locator("[data-issue-count]")
    try:
        page.goto(served_url)
        assert _heading_count(page, "Travel & bookings") == "3"
        assert issues.inner_text() == "3 issues"

        # Dismiss takes a line off the count; undo puts it back.
        page.locator('.card[data-id="t1"] button.dismiss').click()
        page.wait_for_selector('.card[data-id="t1"]', state="detached")
        assert _heading_count(page, "Travel & bookings") == "2"
        page.locator(".undo-toast .undo-btn").first.click()
        page.wait_for_selector('.card[data-id="t1"]')
        assert _heading_count(page, "Travel & bookings") == "3"

        # Hiding a sender moves both of their emails out of the group.
        _reveal(page, '.card[data-id="t2"]')
        page.locator('.card[data-id="t2"] .sender-toggle').click()
        page.wait_for_selector('#hidden-stack .card[data-id="t3"]', state="attached")
        assert _heading_count(page, "Travel & bookings") == "1"

        # A newsletter's issue count drops as issues go, and hides below two.
        page.locator('.card[data-id="n2"] button.dismiss').click()
        page.wait_for_selector('.card[data-id="n2"]', state="detached")
        assert issues.inner_text() == "2 issues" and issues.is_visible()

        # Finalize all that files one more issue (the other fails) leaves one.
        page.route("**/api/act-all", lambda route: route.fulfill(status=200, content_type="application/json", body="{}"))
        page.route("**/api/act-all/status", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"state": "done", "total": 3, "done": 3, "ok": False, "results": [
                {"message_id": "n1", "ok": True},
                {"message_id": "n0", "ok": False, "error": "quota"},
                {"message_id": "t1", "ok": False, "error": "quota"},
            ]}),
        ))
        page.locator("#finalize-all").click()
        page.locator("#finalize-error").wait_for(state="visible")
        assert issues.inner_text() == "1 issues" and issues.is_hidden()
        assert _heading_count(page, "Travel & bookings") == "1"
    finally:
        page.close()
