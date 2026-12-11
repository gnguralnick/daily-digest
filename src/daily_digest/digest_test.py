import re
from datetime import date

from daily_digest.digest import render_digest
from daily_digest.models import (
    Category,
    Digest,
    DigestEmail,
    EventItem,
    ProcessedEmail,
    RawEmail,
    ReceiptDetail,
)
from daily_digest.testing import (
    build_digest,
    build_digest_email,
    build_pr_card,
    build_pr_update,
)


def _email(cat: Category, subject: str, events=None, receipt=None) -> DigestEmail:
    return DigestEmail(
        raw=RawEmail(
            message_id=f"id-{subject}", thread_id="t", subject=subject, sender_name="Sender",
            sender_email="s@x.co", date_display="9:00 AM", date_sort=1.0, snippet="",
            body_text="", body_html="<p>hi</p>",
        ),
        processed=ProcessedEmail(
            category=cat, summary=f"summary of {subject}",
            events=events or [], receipt=receipt,
        ),
    )


def _digest(emails: list[DigestEmail]) -> Digest:
    return Digest(
        generated_at="Saturday, July 18 · 9:00 AM", total_unread=len(emails),
        processed_count=len(emails), model="claude-haiku-5-5", cost_usd=0.01,
        emails=emails,
    )


def test_section_bar_counts_emails_per_section() -> None:
    emails = [
        _email(Category.NEEDS_YOU, "a"),
        _email(Category.READING, "b", events=[EventItem(name="E", url="https://x.co/e", date="2099-01-02")]),
        _email(Category.RECEIPT, "c", receipt=ReceiptDetail(vendor="V", amount="$1")),
    ]
    html = render_digest(_digest(emails))
    assert '<b data-count-for="needs_you">1</b>' in html
    assert '<b data-count-for="receipts">1</b>' in html
    assert 'href="#sec-events"' in html  # the event list gets its own section
    assert 'href="#sec-promotions"' not in html  # empty sections are left out


def test_render_digest_shows_content_and_controls() -> None:
    html = render_digest(_digest([_email(Category.NEEDS_YOU, "Sign this")]))
    assert "Sign this" in html
    assert "summary of Sign this" in html
    assert 'class="dismiss"' in html
    assert 'data-decision="keep" aria-pressed="true"' in html  # Needs you defaults to Keep
    assert "open-readinglist" in html  # reading-list button present


def test_render_digest_receipts_button_only_on_receipts() -> None:
    reading = render_digest(_digest([_email(Category.READING, "news")]))
    assert 'data-decision="receipts"' not in reading

    receipt = render_digest(_digest([_email(Category.RECEIPT, "order", receipt=ReceiptDetail(vendor="V", amount="$9"))]))
    assert 'data-decision="receipts"' in receipt


def test_render_self_article_readlater_carries_message_id() -> None:
    # An email whose body IS the article renders a read-later that carries its
    # message id and the self-article flag, so the save can attach the email HTML.
    email = DigestEmail(
        raw=RawEmail(
            message_id="mid-99", thread_id="t", subject="The Essay", sender_name="Noema",
            sender_email="n@x.co", date_display="9:00 AM", date_sort=1.0, snippet="",
            body_text="", body_html="<p>the whole essay</p>", gmail_url="https://mail.google.com/#mid-99",
        ),
        processed=ProcessedEmail(category=Category.READING, summary="An essay.", article_in_body=True),
    )
    html = render_digest(_digest([email]))
    assert 'data-self-article="1"' in html
    assert 'data-message-id="mid-99"' in html
    assert 'data-url="https://mail.google.com/#mid-99"' in html  # the Gmail back-reference


def test_render_pointer_reading_email_readlater_saves_the_link() -> None:
    # A reading email that merely links out (not article_in_body) still saves the
    # external URL, with no self-article marker.
    email = DigestEmail(
        raw=RawEmail(
            message_id="mid-1", thread_id="t", subject="New post", sender_name="Blog",
            sender_email="b@x.co", date_display="9:00 AM", date_sort=1.0, snippet="",
            body_text="", body_html="<p>hi</p>",
        ),
        processed=ProcessedEmail(
            category=Category.READING, summary="A link.", primary_url="https://blog.co/post",
        ),
    )
    html = render_digest(_digest([email]))
    assert 'data-url="https://blog.co/post"' in html
    assert 'data-message-id="mid-1"' in html  # so the save records who sent it
    assert "data-self-article" not in html


def test_render_digest_events_render_with_link() -> None:
    html = render_digest(_digest([
        _email(Category.READING, "roundup", events=[EventItem(name="Paper Club", when="Thu", url="https://x.co/pc")]),
    ]))
    assert "Paper Club" in html
    assert "https://x.co/pc" in html


# --- Pull-request cards -------------------------------------------------------


def test_render_pr_card_shows_status_timeline_and_multi_id_triage() -> None:
    card = build_pr_card(
        key="octo/repo#7", owner="octo", repo="repo", number=7, title="Fix the thing",
        state="open", ci_failing=True, needs_you=True, headline="CI failing",
        summary="Two runs failed.",
        updates=[
            build_pr_update(message_id="u1", actor="CI", reason="CI failed", negative=True, detail="abc1234", when_sort=1.0),
            build_pr_update(message_id="u2", actor="Reviewer", reason="commented", detail="please fix", when_sort=2.0),
        ],
    )
    digest = Digest(
        generated_at="x", total_unread=1, processed_count=1, model="m", cost_usd=0.0,
        pull_requests=[card], emails=[],
    )
    html = render_digest(digest)
    assert "repo #7" in html
    assert "Fix the thing" in html
    assert "CI failing" in html  # both the headline and the CI tag text
    assert "needs you" in html
    assert "abc1234" in html  # CI commit shown on the timeline
    assert "please fix" in html  # comment quote shown
    # Triage targets every folded email, and each has its own "view original".
    assert 'data-ids="u1,u2"' in html
    assert 'data-id="octo/repo#7"' in html  # the dismiss/card id is the PR key
    assert html.count('class="tl-view view-original"') == 2


def test_render_merged_pr_uses_merged_badge() -> None:
    card = build_pr_card(key="o/r#3", number=3, state="merged", needs_you=False)
    digest = Digest(
        generated_at="x", total_unread=1, processed_count=1, model="m", cost_usd=0.0,
        pull_requests=[card], emails=[],
    )
    html = render_digest(digest)
    assert "pr-merged" in html
    assert ">merged</span>" in html


def test_hidden_sender_cards_render_in_collapsed_group() -> None:
    emails = [
        build_digest_email(message_id="keep-me", sender_email="friend@example.com"),
        build_digest_email(message_id="hide-me", sender_email="News@Example.com"),
    ]
    html = render_digest(build_digest(emails), {"news@example.com"})
    main, group = html.split('id="hidden-group"', 1)
    assert 'data-id="keep-me"' in main and 'data-id="hide-me"' not in main
    assert 'data-id="hide-me"' in group and "Unhide sender" in group
    assert 'href="#hidden-group"' in html
    assert ">Hidden senders</span> <span class=\"n\" id=\"hidden-count\">1</span>" in html


def test_no_hidden_senders_leaves_group_hidden_and_offers_actions() -> None:
    html = render_digest(build_digest([build_digest_email(message_id="a", reply_to="list@example.com")]))
    assert '<details class="hidden-group" id="hidden-group" hidden>' in html
    assert 'href="#hidden-group"' not in html
    assert 'data-mode="reply" data-to="list@example.com"' in html
    assert 'data-message-id="a" data-mode="reply"' in html  # compose names its own email
    assert 'data-mode="forward"' in html
    assert ">Hide sender</button>" in html


def test_compose_subject_is_one_line_and_hidden_cards_still_offer_compose() -> None:
    emails = [
        build_digest_email(message_id="a", subject="Win a trip!\n\n\nDonate", sender_email="x@example.com"),
    ]
    html = render_digest(build_digest(emails), {"x@example.com"})
    main, group = html.split('id="hidden-group"', 1)
    assert 'data-subject="Win a trip! Donate"' in group
    assert 'data-mode="reply"' in group and 'data-mode="forward"' in group
    # Everything hidden: the main list holds no email cards at all.
    assert 'data-id="a"' not in main


def test_every_rendered_line_carries_inline_triage_buttons_and_each_email_once() -> None:
    """Each email sits in exactly one rendered card, and every card files with buttons, never a menu."""
    emails = [
        build_digest_email(message_id=f"u{i}", category=Category.RECEIPT, sender_email="u@uber.com", merge_key="trip")
        for i in range(2)
    ] + [
        build_digest_email(message_id="n", category=Category.NEEDS_YOU),
        build_digest_email(message_id="r", category=Category.READING),
        build_digest_email(message_id="o", category=Category.OTHER, group="Travel & bookings"),
        build_digest_email(message_id="h", category=Category.PROMOTION, sender_email="hide@x.com"),
    ]
    prs = [build_pr_card(key="o/r#1", updates=[build_pr_update(message_id="b", actor="x[bot]", reason="commented")])]
    html = render_digest(build_digest(emails, prs), {"hide@x.com"}, date(2026, 12, 6))
    assert "<select" not in html and "<option" not in html
    cards = re.findall(r'<article class="card[^"]*"([^>]*)>', html)
    ids = [i for attrs in cards for i in re.findall(r'data-ids="([^"]*)"', attrs)[0].split(",")]
    assert sorted(ids) == ["b", "h", "n", "o", "r", "u0", "u1"]
    assert html.count('class="triage"') == len(cards)
    for decision in ("keep", "archive", "trash"):
        assert html.count(f'data-decision="{decision}"') == len(cards)
