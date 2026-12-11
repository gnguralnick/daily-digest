import pytest

from daily_digest import gmail
from daily_digest.gmail import GmailError
from daily_digest.models import RawEmail
from daily_digest.testing import (
    FakeCurl,
    body_content,
    build_digest_email,
    build_message,
    sent_messages,
)


def test_parse_message_extracts_headers_and_html_body() -> None:
    msg = build_message(
        message_id="abc",
        subject="Weekly roundup",
        sender="The Dispatch <weekly@dispatch.co>",
        html="<html><body><h1>Hi</h1><a href='https://x.co/a'>read</a></body></html>",
    )
    raw = gmail.parse_message(msg)

    assert raw.message_id == "abc"
    assert raw.subject == "Weekly roundup"
    assert raw.sender_name == "The Dispatch"
    assert raw.sender_email == "weekly@dispatch.co"
    assert "read" in raw.body_text  # html converted to markdown-ish text
    assert "x.co/a" in raw.body_text
    assert raw.body_html.startswith("<html>")
    assert raw.gmail_url.endswith("#all/abc")


def test_parse_message_uses_email_as_name_when_no_display_name() -> None:
    raw = gmail.parse_message(build_message(sender="solo@example.com"))
    assert raw.sender_name == "solo@example.com"
    assert raw.sender_email == "solo@example.com"


def test_parse_message_tags_the_source_account() -> None:
    raw = gmail.parse_message(build_message(message_id="x"), account="gabriel@imbue.com")
    assert raw.account == "gabriel@imbue.com"


def test_fetch_message_tags_the_source_account() -> None:
    curl = FakeCurl({"/messages/xyz": build_message(message_id="xyz")})
    raw = gmail.fetch_message("xyz", curl, account="me@work.co")
    assert raw.account == "me@work.co"


def test_latchkey_argv_injects_account_before_curl() -> None:
    # An account inserts --account right after "latchkey", before "curl".
    argv = gmail._latchkey_argv(["https://api"], "me@work.co")
    assert argv[:4] == ["latchkey", "--account", "me@work.co", "curl"]
    assert argv[-1] == "https://api"


def test_latchkey_argv_omits_account_when_empty() -> None:
    # No account -> latchkey's default; no --account flag in the argv.
    assert gmail._latchkey_argv(["https://api"], None)[:2] == ["latchkey", "curl"]
    assert gmail._latchkey_argv(["https://api"], "")[:2] == ["latchkey", "curl"]


def test_parse_message_parses_unsubscribe_header() -> None:
    raw = gmail.parse_message(
        build_message(unsubscribe="<mailto:u@x.co>, <https://x.co/unsub?token=1>")
    )
    assert raw.unsubscribe_url == "https://x.co/unsub?token=1"


def test_parse_message_keeps_a_mailto_only_unsubscribe_header() -> None:
    # No https link to offer, but the header still marks it as list mail.
    raw = gmail.parse_message(build_message(unsubscribe="<mailto:leave@list.co>"))
    assert raw.unsubscribe_url == ""
    assert raw.list_unsubscribe == "<mailto:leave@list.co>"


def test_parse_message_body_truncated_when_huge() -> None:
    big = "word " * 20000
    raw = gmail.parse_message(build_message(text=big))
    assert len(raw.body_text) <= gmail.MAX_BODY_CHARS + 50
    assert raw.body_text.endswith("[... truncated ...]")


def test_parse_message_handles_bad_date_gracefully() -> None:
    raw = gmail.parse_message(build_message(date="not a date"))
    assert raw.date_sort == 0.0


def test_list_unread_ids_returns_ids() -> None:
    curl = FakeCurl({"/messages?": {"messages": [{"id": "a"}, {"id": "b"}], "resultSizeEstimate": 2}})
    assert gmail.list_unread_ids(10, curl) == ["a", "b"]


def test_list_unread_ids_caps_to_max() -> None:
    curl = FakeCurl({"/messages?": {"messages": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}})
    assert gmail.list_unread_ids(2, curl) == ["a", "b"]


def test_list_unread_ids_paginates_when_unlimited() -> None:
    curl = FakeCurl({
        "pageToken=TOK": {"messages": [{"id": "c"}]},  # page 2, no further token
        "/messages?": {"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "TOK"},  # page 1
    })
    assert gmail.list_unread_ids(None, curl) == ["a", "b", "c"]


def test_count_unread_counts_full_page() -> None:
    curl = FakeCurl({"/messages?": {"messages": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}})
    assert gmail.count_unread(curl) == 3


def test_fetch_message_round_trips() -> None:
    curl = FakeCurl({"/messages/xyz": build_message(message_id="xyz", subject="Yo")})
    raw = gmail.fetch_message("xyz", curl)
    assert raw.subject == "Yo"


def test_get_json_raises_on_api_error() -> None:
    curl = FakeCurl({"/messages": {"error": {"message": "bad auth"}}})
    with pytest.raises(GmailError, match="bad auth"):
        gmail.list_unread_ids(10, curl)


def test_apply_decision_keep_marks_read_only() -> None:
    curl = FakeCurl()
    gmail.apply_decision("m1", "keep", curl)
    bodies = curl.posts_to("/messages/m1/modify")
    assert bodies == [{"removeLabelIds": ["UNREAD"]}]


def test_apply_decision_archive_removes_inbox_and_unread() -> None:
    curl = FakeCurl()
    gmail.apply_decision("m1", "archive", curl)
    assert curl.posts_to("/messages/m1/modify") == [{"removeLabelIds": ["INBOX", "UNREAD"]}]


def test_apply_decision_trash_calls_trash_endpoint() -> None:
    curl = FakeCurl()
    gmail.apply_decision("m1", "trash", curl)
    assert curl.posts_to("/messages/m1/trash") == [{}]


def test_apply_decision_receipts_files_under_label() -> None:
    gmail._label_id_cache.clear()
    curl = FakeCurl({"/labels": {"labels": [{"name": "Receipts and invoices", "id": "Label_7"}]}})
    gmail.apply_decision("m1", "receipts", curl)
    assert curl.posts_to("/messages/m1/modify") == [
        {"addLabelIds": ["Label_7"], "removeLabelIds": ["INBOX", "UNREAD"]}
    ]


def test_get_label_id_raises_when_missing() -> None:
    gmail._label_id_cache.clear()
    curl = FakeCurl({"/labels": {"labels": [{"name": "Other", "id": "L1"}]}})
    with pytest.raises(GmailError, match="not found"):
        gmail.get_label_id("Receipts and invoices", curl)


def test_undo_decision_keep_restores_unread() -> None:
    curl = FakeCurl()
    gmail.undo_decision("m1", "keep", curl)
    assert curl.posts_to("/messages/m1/modify") == [{"addLabelIds": ["UNREAD"]}]


def test_undo_decision_archive_restores_inbox_and_unread() -> None:
    curl = FakeCurl()
    gmail.undo_decision("m1", "archive", curl)
    assert curl.posts_to("/messages/m1/modify") == [{"addLabelIds": ["INBOX", "UNREAD"]}]


def test_undo_decision_trash_calls_untrash_endpoint() -> None:
    curl = FakeCurl()
    gmail.undo_decision("m1", "trash", curl)
    assert curl.posts_to("/messages/m1/untrash") == [{}]


def test_undo_decision_receipts_unfiles_and_restores_inbox() -> None:
    gmail._label_id_cache.clear()
    curl = FakeCurl({"/labels": {"labels": [{"name": "Receipts and invoices", "id": "Label_7"}]}})
    gmail.undo_decision("m1", "receipts", curl)
    assert curl.posts_to("/messages/m1/modify") == [
        {"addLabelIds": ["INBOX", "UNREAD"], "removeLabelIds": ["Label_7"]}
    ]


# --- reply / forward ---


def _raw_for_reply() -> RawEmail:
    return build_digest_email(
        message_id="m1", subject="Dinner Friday?", sender_name="Jane", sender_email="jane@example.com",
        body_html="<p>Are you free?</p>", rfc_message_id="<abc@mail.example.com>",
    ).raw.model_copy(update={"rfc_references": "<root@mail.example.com>", "body_text": "Are you free?"})


def test_reply_subject_and_address() -> None:
    assert gmail.reply_subject("Dinner") == "Re: Dinner"
    assert gmail.reply_subject("RE: Dinner") == "RE: Dinner"
    assert gmail.forward_subject("Dinner") == "Fwd: Dinner"
    raw = _raw_for_reply()
    assert gmail.reply_address(raw) == "jane@example.com"
    assert gmail.reply_address(raw.model_copy(update={"reply_to": "list@example.com"})) == "list@example.com"


def test_parse_message_reads_reply_to() -> None:
    message = build_message()
    message["payload"]["headers"].append({"name": "Reply-To", "value": "Team <team@example.com>"})
    assert gmail.parse_message(message).reply_to == "team@example.com"


def test_reply_threads_and_quotes_original() -> None:
    raw = _raw_for_reply()
    curl = FakeCurl()
    msg = gmail.build_outgoing(raw, "reply", "jane@example.com", "Re: Dinner Friday?", "Yes!\nSee you")
    gmail.send_message(msg, raw.thread_id, curl)
    [(body, sent)] = sent_messages(curl)
    assert body["threadId"] == "t1"
    assert sent["To"] == "jane@example.com"
    assert sent["In-Reply-To"] == "<abc@mail.example.com>"
    assert sent["References"] == "<root@mail.example.com> <abc@mail.example.com>"
    html_part = body_content(sent, "html")
    assert "Yes!<br>See you" in html_part
    assert "wrote:" in html_part and "<p>Are you free?</p>" in html_part
    assert "> Are you free?" in body_content(sent, "plain")


def test_forward_starts_new_thread_with_forwarded_header() -> None:
    raw = _raw_for_reply()
    curl = FakeCurl()
    msg = gmail.build_outgoing(raw, "forward", "bob@example.com", "Fwd: Dinner Friday?", "FYI")
    gmail.send_message(msg, "", curl)
    [(body, sent)] = sent_messages(curl)
    assert "threadId" not in body
    assert sent["In-Reply-To"] is None
    html_part = body_content(sent, "html")
    assert "Forwarded message" in html_part and "From: Jane &lt;jane@example.com&gt;" in html_part
    assert "<p>Are you free?</p>" in html_part


def test_send_surfaces_gmail_error() -> None:
    curl = FakeCurl({"/messages/send": {"error": {"message": "Request had insufficient authentication scopes."}}})
    with pytest.raises(GmailError, match="insufficient"):
        gmail.send_message(gmail.build_outgoing(_raw_for_reply(), "reply", "x@example.com", "Re: x", "hi"), "t1", curl)


def test_headers_with_line_breaks_are_flattened_not_refused() -> None:
    # A real newsletter subject carried blank lines; a header holding a line
    # break makes the message unbuildable, so it is collapsed to one line.
    raw = _raw_for_reply().model_copy(update={"rfc_references": "<a@x>\r\n <b@x>"})
    curl = FakeCurl()
    msg = gmail.build_outgoing(raw, "reply", " jane@example.com\n", "Re: Win a trip!\n\n\nDonate to win ...", "ok")
    gmail.send_message(msg, raw.thread_id, curl)
    [(_body, sent)] = sent_messages(curl)
    assert sent["Subject"] == "Re: Win a trip! Donate to win ..."
    assert sent["To"] == "jane@example.com"
    assert sent["References"] == "<a@x> <b@x> <abc@mail.example.com>"


def test_reply_without_message_id_sets_no_threading_headers() -> None:
    raw = _raw_for_reply().model_copy(update={"rfc_message_id": ""})
    sent = gmail.build_outgoing(raw, "reply", "jane@example.com", "Re: x", "ok")
    assert sent["In-Reply-To"] is None and sent["References"] is None


def test_non_ascii_text_survives_the_round_trip() -> None:
    raw = _raw_for_reply().model_copy(update={"sender_name": "Zoë", "subject": "Café"})
    curl = FakeCurl()
    gmail.send_message(gmail.build_outgoing(raw, "forward", "bob@example.com", "Fwd: Café — menu", "Voilà ✓"), "", curl)
    [(_body, sent)] = sent_messages(curl)
    assert sent["Subject"] == "Fwd: Café — menu"
    plain = body_content(sent, "plain")
    assert plain.startswith("Voilà ✓")
    assert "From: Zoë <jane@example.com>" in plain and "Subject: Café" in plain


def test_send_puts_a_large_body_in_a_file_not_the_command_line() -> None:
    raw = _raw_for_reply().model_copy(update={"body_html": "<p>" + "x" * 300_000 + "</p>"})
    curl = FakeCurl()
    gmail.send_message(gmail.build_outgoing(raw, "forward", "bob@example.com", "Fwd: big", "see below"), "", curl)
    [args] = curl.calls
    assert max(len(a) for a in args) < 1_000
    [(_body, sent)] = sent_messages(curl)
    assert "x" * 300_000 in body_content(sent, "html")


def test_quota_refusal_raises_rate_limit_error() -> None:
    curl = FakeCurl({"/messages/m1": {"error": {"code": 429, "message": "Quota exceeded for quota metric"}}})
    with pytest.raises(gmail.GmailRateLimitError):
        gmail.fetch_message("m1", curl)
    curl = FakeCurl({"/messages/m1": {"error": {"code": 403, "message": "x", "errors": [{"reason": "userRateLimitExceeded"}]}}})
    with pytest.raises(gmail.GmailRateLimitError):
        gmail.fetch_message("m1", curl)


def test_other_api_errors_are_not_rate_limits() -> None:
    curl = FakeCurl({"/messages/m1": {"error": {"code": 404, "message": "Requested entity was not found."}}})
    with pytest.raises(GmailError) as excinfo:
        gmail.fetch_message("m1", curl)
    assert not isinstance(excinfo.value, gmail.GmailRateLimitError)
