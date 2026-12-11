from pathlib import Path

import pytest

from daily_digest import gmail, runner
from daily_digest.models import Digest, DigestEmail, ProcessedEmail, RawEmail
from daily_digest.runner import _email_body_html, _email_sender, app, state
from daily_digest.testing import build_message


def _digest_with(message_id: str, body_html: str, list_id: str = "") -> Digest:
    email = DigestEmail(
        raw=RawEmail(
            message_id=message_id, thread_id="t", subject="s", sender_name="S",
            sender_email="s@x.co", date_display="9:00 AM", date_sort=1.0, snippet="",
            body_text="", body_html=body_html, account="me@x.co",
            gmail_url=f"https://mail.google.com/#{message_id}", list_id=list_id,
        ),
        processed=ProcessedEmail(category="reading", summary="x"),
    )
    return Digest(
        generated_at="now", total_unread=1, processed_count=1,
        model="m", cost_usd=0.0, emails=[email],
    )


def test_email_body_html_returns_stored_html() -> None:
    state.digest = _digest_with("m1", "<p>the essay</p>")
    assert _email_body_html("m1") == "<p>the essay</p>"


def test_email_body_html_empty_when_message_absent() -> None:
    state.digest = _digest_with("m1", "<p>x</p>")
    assert _email_body_html("nope") == ""


def test_email_body_html_empty_when_no_digest() -> None:
    state.digest = None
    assert _email_body_html("m1") == ""


def test_original_opens_every_link_in_a_new_tab_and_still_blocks_scripts() -> None:
    state.digest = _digest_with("m1", '<p><a href="https://example.com/post">read</a></p>')
    response = app.test_client().get("/api/original/m1")
    body = response.get_data(as_text=True)
    assert body.startswith('<base target="_blank">')
    assert '<a href="https://example.com/post">read</a>' in body
    assert "default-src 'none'" in response.headers["Content-Security-Policy"]


def test_email_sender_describes_a_person() -> None:
    state.digest = _digest_with("m1", "<p>x</p>")
    sender = _email_sender("m1")
    assert sender is not None
    assert (sender["name"], sender["email"], sender["subject"]) == ("S", "s@x.co", "s")
    assert sender["gmail_url"] == "https://mail.google.com/#m1"
    assert sender["account"] == "me@x.co"
    assert sender["is_newsletter"] is False


def test_email_sender_flags_mailing_list_mail() -> None:
    state.digest = _digest_with("m1", "<p>x</p>", list_id="news.example.com")
    sender = _email_sender("m1")
    assert sender is not None and sender["is_newsletter"] is True


def test_email_sender_none_when_message_absent() -> None:
    state.digest = _digest_with("m1", "<p>x</p>")
    assert _email_sender("nope") is None


def test_reading_list_add_records_sender_and_only_self_articles_get_html(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    monkeypatch.setattr(runner, "_resolve", lambda: (lambda u: u))
    state.digest = _digest_with("m1", "<p>the essay</p>")
    client = app.test_client()
    response = client.post("/api/reading-list/add", json={"items": [
        {"url": "https://a.co/post", "title": "Linked", "message_id": "m1"},
        {"url": "https://mail.google.com/#m1", "title": "Inline", "message_id": "m1", "self_article": True},
    ]})
    assert response.status_code == 200
    by_url = {i.url: i for i in runner.reading_list.load(tmp_path)}
    linked, inline = by_url["https://a.co/post"], by_url["https://mail.google.com/#m1"]
    assert linked.sender is not None and linked.sender.email == "s@x.co"
    assert linked.content_html == ""
    assert inline.sender is not None and inline.sender.name == "S"
    assert inline.content_html == "<p>the essay</p>"


def _digest_of_parsed(message: dict) -> Digest:
    """A digest holding one email exactly as ``gmail.parse_message`` reads it."""
    email = DigestEmail(
        raw=gmail.parse_message(message, account="me@x.co"),
        processed=ProcessedEmail(category="reading", summary="x"),
    )
    return Digest(
        generated_at="now", total_unread=1, processed_count=1,
        model="m", cost_usd=0.0, emails=[email],
    )


@pytest.mark.parametrize(
    ("headers", "is_newsletter"),
    [
        ({}, False),  # a person writing directly
        ({"list_id": "<weekly.dispatch.co>"}, True),
        ({"unsubscribe": "<https://x.co/unsub>"}, True),
        ({"unsubscribe": "<mailto:leave@list.co>"}, True),  # mailto-only list mail
    ],
)
def test_email_sender_classifies_parsed_mail(headers: dict, is_newsletter: bool) -> None:
    state.digest = _digest_of_parsed(build_message(message_id="p1", sender="Grandpa Joe <joe@family.org>", **headers))
    sender = _email_sender("p1")
    assert sender is not None
    assert (sender["name"], sender["email"]) == ("Grandpa Joe", "joe@family.org")
    assert sender["gmail_url"].endswith("#all/p1")
    assert sender["is_newsletter"] is is_newsletter


def test_reading_list_add_resolves_links_but_not_self_articles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    app.config["DAILY_DIGEST_RESOLVE"] = lambda u: u + "#resolved"
    state.digest = _digest_with("m1", "<p>the essay</p>")
    app.test_client().post("/api/reading-list/add", json={"items": [
        {"url": "https://a.co/post", "title": "Linked", "message_id": "m1"},
        {"url": "https://mail.google.com/#m1", "title": "Inline", "message_id": "m1", "self_article": True},
    ]})
    urls = {i.url for i in runner.reading_list.load(tmp_path)}
    # The Gmail back-reference must stay as given: resolving it would land on a login page.
    assert urls == {"https://a.co/post#resolved", "https://mail.google.com/#m1"}


def test_reading_list_add_without_a_known_email_saves_with_no_sender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A message gone from the digest (it refreshed), or no message id at all:
    # the save still lands, just without a sender.
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    state.digest = _digest_with("m1", "<p>x</p>")
    response = app.test_client().post("/api/reading-list/add", json={"items": [
        {"url": "https://a.co/gone", "title": "Gone", "message_id": "not-in-digest"},
        {"url": "https://a.co/bare", "title": "Bare"},
    ]})
    assert response.status_code == 200
    saved = runner.reading_list.load(tmp_path)
    assert {i.url for i in saved} == {"https://a.co/gone", "https://a.co/bare"}
    assert all(i.sender is None for i in saved)


_ESSAY = " ".join(f"Paragraph {n} of the essay is about learning Greek on Samos one summer." for n in range(12))


def test_reading_list_add_saves_an_emailed_essay_as_its_confirmed_web_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    tracking = "https://news.cmail19.com/t/abc"
    web = "https://softpower.press/p/the-education-of-a-humanist"
    # The fetch follows the tracking wrapper's redirects to the page itself.
    landed = {tracking: web + "?triedRedirect=true&utm_source=email"}
    app.config["DAILY_DIGEST_FETCH_PAGE"] = lambda u: (landed.get(u, u), f"<article>{_ESSAY}</article>")
    digest = _digest_with("m1", f'<a href="{tracking}">Read on web</a><p>{_ESSAY}</p>')
    digest.emails[0].processed.primary_url = tracking
    state.digest = digest
    response = app.test_client().post("/api/reading-list/add", json={"items": [
        {"url": "https://mail.google.com/#m1", "title": "Inline", "message_id": "m1", "self_article": True},
    ]})
    assert response.get_json()["urls"] == [web]
    [saved] = runner.reading_list.load(tmp_path)
    # The web page replaces the email: no email HTML, and the Gmail link lives on in the sender.
    assert saved.url == web
    assert saved.content_html == ""
    assert saved.sender is not None and saved.sender.gmail_url == "https://mail.google.com/#m1"


def test_reading_list_add_keeps_the_email_when_the_web_page_is_not_the_essay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    app.config["DAILY_DIGEST_FETCH_PAGE"] = lambda u: (u, "<p>Welcome to our homepage. Subscribe now.</p>")
    body = f'<a href="https://pub.co/">Home</a><p>{_ESSAY}</p>'
    digest = _digest_with("m1", body)
    digest.emails[0].processed.primary_url = "https://pub.co/"
    state.digest = digest
    app.test_client().post("/api/reading-list/add", json={"items": [
        {"url": "https://mail.google.com/#m1", "title": "Inline", "message_id": "m1", "self_article": True},
    ]})
    [saved] = runner.reading_list.load(tmp_path)
    assert saved.url == "https://mail.google.com/#m1"
    assert saved.content_html == body


def test_reading_list_add_keeps_the_email_when_the_page_cannot_be_fetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The conftest's fetcher refuses every page, as a 403, a timeout, or a paywall would.
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    body = f'<a href="https://open.substack.com/pub/x/p/essay">Read in app</a><p>{_ESSAY}</p>'
    digest = _digest_with("m1", body)
    digest.emails[0].processed.primary_url = "https://pub.co/essay"
    state.digest = digest
    response = app.test_client().post("/api/reading-list/add", json={"items": [
        {"url": "https://mail.google.com/#m1", "title": "Inline", "message_id": "m1", "self_article": True},
    ]})
    assert response.status_code == 200
    assert response.get_json()["urls"] == ["https://mail.google.com/#m1"]
    [saved] = runner.reading_list.load(tmp_path)
    assert (saved.url, saved.content_html) == ("https://mail.google.com/#m1", body)


def test_reading_list_add_prefers_the_substack_post_over_the_model_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    # Both pages carry the essay; the Substack post, named outright, comes first.
    app.config["DAILY_DIGEST_FETCH_PAGE"] = lambda u: (u, f"<article>{_ESSAY}</article>")
    post = "https://open.substack.com/pub/x/p/essay"
    digest = _digest_with("m1", f'<a href="{post}?r=abc&amp;utm_source=email">Read in app</a><p>{_ESSAY}</p>')
    digest.emails[0].processed.primary_url = "https://x.substack.com/p/essay"
    state.digest = digest
    response = app.test_client().post("/api/reading-list/add", json={"items": [
        {"url": "https://mail.google.com/#m1", "title": "Inline", "message_id": "m1", "self_article": True},
    ]})
    assert response.get_json()["urls"] == [post]
