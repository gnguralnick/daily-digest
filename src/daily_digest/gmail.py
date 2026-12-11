"""Gmail access for the daily digest.

Every Gmail call goes through ``latchkey curl`` so the user's stored Google
credentials are injected transparently -- there is never a token in this
process (the same seam ``pr-review`` uses for GitHub). The transport is a single
injectable ``CurlFn`` defaulting to the real ``_curl``; tests pass a fake so no
real network call ever runs.

This module fetches unread inbox messages, parses each into a ``RawEmail``
(headers, a plain-text body for the LLM, and the original HTML for "view
original"), and applies the reader's triage decisions back to Gmail (mark read,
archive, trash).
"""

import base64
import binascii
import html
import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime

import html2text
from loguru import logger
from pydantic import BaseModel, ConfigDict

from daily_digest.models import RawEmail

GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"

# Cap the plain-text body handed to the LLM to control cost. Set high enough for a
# full event-listing newsletter: those run 30-40k characters, mostly tracking
# links, and every listing past the cap is lost from the card.
MAX_BODY_CHARS = 80_000

# The Gmail label receipts are filed into when the reader picks "Receipts" during
# triage. Overridable per account via env; the name must match a real label.
RECEIPTS_LABEL_NAME = os.environ.get("DAILY_DIGEST_RECEIPTS_LABEL", "Receipts and invoices")

# The transport seam: runs ``latchkey curl`` with the given argument list and
# returns stdout bytes. Production callers use the default ``_curl``; tests
# inject a fake so no real Gmail call ever runs.
CurlFn = Callable[[list[str]], bytes]


class GmailError(RuntimeError):
    """A Gmail call through latchkey failed."""


class GmailRateLimitError(GmailError):
    """Gmail refused a call for going over a quota or rate limit; worth retrying later."""


def _api_error(where: str, error: object) -> GmailError:
    """The error to raise for a Gmail ``{"error": ...}`` response.

    A quota or rate refusal (HTTP 429, or a 403 whose reason is a rate limit) is a
    ``GmailRateLimitError``, which callers retry after a pause; anything else is
    a plain ``GmailError``.
    """
    if not isinstance(error, dict):
        return GmailError(f"Gmail API error for {where}: {error}")
    message = error.get("message", str(error))
    reasons = {e.get("reason", "") for e in error.get("errors", []) if isinstance(e, dict)}
    is_rate_limited = (
        error.get("code") == 429
        or error.get("status") == "RESOURCE_EXHAUSTED"
        or bool(reasons & {"rateLimitExceeded", "userRateLimitExceeded"})
        or "Quota exceeded" in message
    )
    cls = GmailRateLimitError if is_rate_limited else GmailError
    return cls(f"Gmail API error for {where}: {message}")


def _latchkey_argv(args: list[str], account: str | None) -> list[str]:
    """Build the ``latchkey [--account <account>] curl -s ...`` argv.

    ``--account`` must sit right after ``latchkey`` (before the ``curl``
    subcommand); an empty/None account omits it, selecting latchkey's default.
    """
    prefix = ["latchkey"]
    if account:
        prefix += ["--account", account]
    return [*prefix, "curl", "-s", *args]


def _run_latchkey_curl(args: list[str], account: str | None) -> bytes:
    """Run ``latchkey [--account <account>] curl`` and return stdout bytes.

    ``account`` selects which stored Google credential latchkey injects; ``None``
    (or empty) uses latchkey's default account -- the single-account behaviour.
    """
    result = subprocess.run(
        _latchkey_argv(args, account),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace")[:500]
        raise GmailError(f"latchkey curl failed ({result.returncode}): {detail}")
    return result.stdout


def make_curl(account: str | None) -> CurlFn:
    """A Gmail transport bound to one latchkey account (``None`` = the default)."""
    def curl(args: list[str]) -> bytes:
        return _run_latchkey_curl(args, account)
    return curl


def _curl(args: list[str]) -> bytes:
    return _run_latchkey_curl(args, None)


class Account(BaseModel):
    """One Gmail inbox the digest reads from: its address and bound transport.

    ``email`` labels which account a fetched message belongs to (so triage routes
    the decision back to the right inbox); ``curl`` is the latchkey transport
    bound to that account (a plain callable, not serialized -- hence
    ``arbitrary_types_allowed``). An empty ``email`` means the single default
    account.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    email: str
    curl: CurlFn


def _get_json(path: str, curl: CurlFn) -> dict:
    raw = curl([f"{GMAIL_API}{path}"])
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise GmailError(f"Gmail returned non-JSON for {path}: {raw[:200]!r}") from e
    if isinstance(data, dict) and "error" in data:
        raise _api_error(path, data["error"])
    return data


def _post_json(path: str, body: dict | None, curl: CurlFn) -> dict:
    args = [
        "-X",
        "POST",
        f"{GMAIL_API}{path}",
        "-H",
        "Content-Type: application/json",
        "-d",
        json.dumps(body or {}),
    ]
    return _parse_post_response(path, curl(args))


def _parse_post_response(path: str, raw: bytes) -> dict:
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise GmailError(f"Gmail returned non-JSON for POST {path}: {raw[:200]!r}") from e
    if isinstance(data, dict) and "error" in data:
        raise _api_error(f"POST {path}", data["error"])
    return data


def _post_json_via_file(path: str, body: dict, curl: CurlFn) -> dict:
    """POST a JSON body read from a temp file rather than passed on the command line.

    A sent message carries the whole quoted original (a newsletter's HTML can run
    past the OS's per-argument limit), so the body goes through ``-d @file``.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as f:
        json.dump(body, f)
        f.flush()
        raw = curl(["-X", "POST", f"{GMAIL_API}{path}", "-H", "Content-Type: application/json", "--data-binary", f"@{f.name}"])
    return _parse_post_response(path, raw)


def count_unread(curl: CurlFn = _curl) -> int:
    """Return the number of unread inbox messages.

    Gmail's ``resultSizeEstimate`` is wildly inaccurate for a tiny page, so we
    ask for a full page (100) -- for inboxes with fewer than 100 unread (the
    common case) the returned message count is exact.
    """
    data = _get_json("/messages?q=is:unread%20in:inbox&maxResults=100", curl)
    messages = data.get("messages", [])
    if len(messages) < 100:
        return len(messages)
    return int(data.get("resultSizeEstimate", len(messages)))


def list_unread_ids(max_emails: int | None = None, curl: CurlFn = _curl) -> list[str]:
    """Return unread inbox message ids, newest first.

    With ``max_emails`` set, returns at most that many (a single page). With
    ``max_emails=None`` it pages through the whole unread set. The ``range``
    bound is a safety backstop far above any real inbox, not a functional cap.
    """
    per_page = 500 if max_emails is None else min(max_emails, 500)
    ids: list[str] = []
    page_token = ""
    for _ in range(1000):
        query = f"/messages?q=is:unread%20in:inbox&maxResults={per_page}"
        if page_token:
            query += f"&pageToken={page_token}"
        data = _get_json(query, curl)
        ids.extend(m["id"] for m in data.get("messages", []))
        if max_emails is not None and len(ids) >= max_emails:
            return ids[:max_emails]
        page_token = data.get("nextPageToken", "")
        if not page_token:
            break
    return ids


def _b64url_decode(data: str) -> bytes:
    padded = data + "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError):
        return b""


def _collect_bodies(part: dict, html_parts: list[str], text_parts: list[str]) -> None:
    """Walk a MIME part tree, gathering decoded HTML and plain-text bodies."""
    mime_type = part.get("mimeType", "")
    body = part.get("body", {})
    data = body.get("data")
    if data:
        decoded = _b64url_decode(data).decode("utf-8", errors="replace")
        if mime_type == "text/html":
            html_parts.append(decoded)
        elif mime_type == "text/plain":
            text_parts.append(decoded)
    for sub in part.get("parts", []) or []:
        _collect_bodies(sub, html_parts, text_parts)


def _html_to_markdown(html: str) -> str:
    """Convert email HTML to compact markdown, keeping links and images."""
    converter = html2text.HTML2Text()
    converter.body_width = 0
    converter.ignore_images = False  # keep ![alt](url) so the LLM can find hero/thumb images
    converter.ignore_emphasis = True
    converter.protect_links = True
    converter.unicode_snob = True
    return converter.handle(html)


def _format_date(raw_date: str) -> tuple[str, float]:
    """Return (display string, unix timestamp) for a raw RFC-2822 Date header."""
    if not raw_date:
        return "", 0.0
    try:
        dt = parsedate_to_datetime(raw_date)
    except (TypeError, ValueError):
        return raw_date, 0.0
    if dt is None:
        return raw_date, 0.0
    display = dt.strftime("%b %-d, %-I:%M %p")
    return display, dt.timestamp()


def _parse_unsubscribe(header_value: str) -> str:
    """Pull the first https URL out of a List-Unsubscribe header, if present."""
    for chunk in header_value.split(","):
        chunk = chunk.strip().strip("<>").strip()
        if chunk.startswith("https://"):
            return chunk
    return ""


def parse_message(message: dict, account: str = "") -> RawEmail:
    """Convert a Gmail ``messages.get`` (format=full) response into a RawEmail.

    ``account`` tags which inbox the message came from, so triage later routes the
    decision back to the right account (empty for the single-account case).
    """
    payload = message.get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}

    sender_name, sender_email = parseaddr(headers.get("from", ""))
    if not sender_name:
        sender_name = sender_email

    html_parts: list[str] = []
    text_parts: list[str] = []
    _collect_bodies(payload, html_parts, text_parts)
    body_html = "\n".join(html_parts)

    if body_html:
        body_text = _html_to_markdown(body_html)
    else:
        body_text = "\n".join(text_parts)
    if len(body_text) > MAX_BODY_CHARS:
        body_text = body_text[:MAX_BODY_CHARS] + "\n\n[... truncated ...]"

    date_display, date_sort = _format_date(headers.get("date", ""))
    message_id = message.get("id", "")

    # References + In-Reply-To together carry the PR-thread anchor GitHub sets, so
    # join them for the identity regex in github.py; both may be present or absent.
    references = " ".join(
        v for v in (headers.get("references", ""), headers.get("in-reply-to", "")) if v
    )

    return RawEmail(
        account=account,
        message_id=message_id,
        thread_id=message.get("threadId", ""),
        subject=headers.get("subject", "(no subject)"),
        sender_name=sender_name,
        sender_email=sender_email,
        reply_to=parseaddr(headers.get("reply-to", ""))[1],
        date_display=date_display,
        date_sort=date_sort,
        snippet=message.get("snippet", ""),
        body_text=body_text,
        body_html=body_html,
        unsubscribe_url=_parse_unsubscribe(headers.get("list-unsubscribe", "")),
        list_unsubscribe=headers.get("list-unsubscribe", ""),
        gmail_url=f"https://mail.google.com/mail/u/0/#all/{message_id}",
        rfc_message_id=headers.get("message-id", ""),
        rfc_references=references,
        list_id=headers.get("list-id", ""),
        github_reason=headers.get("x-github-reason", ""),
    )


def fetch_message(message_id: str, curl: CurlFn = _curl, account: str = "") -> RawEmail:
    """Fetch and parse a single unread message by id, tagged with its account."""
    data = _get_json(f"/messages/{message_id}?format=full", curl)
    return parse_message(data, account)


# --- Triage actions ------------------------------------------------------------


# Resolved label-name -> label-id cache, so filing many receipts in one apply
# doesn't re-list labels for each message.
_label_id_cache: dict[str, str] = {}


def get_label_id(name: str, curl: CurlFn = _curl) -> str:
    """Resolve a Gmail label name to its id, caching the result."""
    if name in _label_id_cache:
        return _label_id_cache[name]
    data = _get_json("/labels", curl)
    for label in data.get("labels", []):
        if label.get("name") == name:
            _label_id_cache[name] = label["id"]
            return label["id"]
    raise GmailError(f"Gmail label {name!r} not found")


def mark_read(message_id: str, curl: CurlFn = _curl) -> None:
    """Mark a message as read (remove the UNREAD label), leaving it in place."""
    _post_json(f"/messages/{message_id}/modify", {"removeLabelIds": ["UNREAD"]}, curl)


def move_to_label(message_id: str, label_id: str, curl: CurlFn = _curl) -> None:
    """File a message under a label and remove it from the inbox (and mark read)."""
    _post_json(
        f"/messages/{message_id}/modify",
        {"addLabelIds": [label_id], "removeLabelIds": ["INBOX", "UNREAD"]},
        curl,
    )


def archive(message_id: str, curl: CurlFn = _curl) -> None:
    """Archive a message: remove it from the inbox and mark it read."""
    _post_json(
        f"/messages/{message_id}/modify",
        {"removeLabelIds": ["INBOX", "UNREAD"]},
        curl,
    )


def trash(message_id: str, curl: CurlFn = _curl) -> None:
    """Move a message to the trash."""
    _post_json(f"/messages/{message_id}/trash", None, curl)


def apply_decision(message_id: str, decision: str, curl: CurlFn = _curl) -> None:
    """Apply one triage decision.

    'keep' marks read and leaves it in the inbox; 'archive' removes it from the
    inbox; 'trash' bins it; 'receipts' files it under the receipts label.
    """
    if decision == "keep":
        mark_read(message_id, curl)
    elif decision == "archive":
        archive(message_id, curl)
    elif decision == "trash":
        trash(message_id, curl)
    elif decision == "receipts":
        move_to_label(message_id, get_label_id(RECEIPTS_LABEL_NAME, curl), curl)
    else:
        logger.warning("Unknown triage decision {!r} for {}; skipping", decision, message_id)


def untrash(message_id: str, curl: CurlFn = _curl) -> None:
    """Pull a message back out of the trash (restores its prior labels)."""
    _post_json(f"/messages/{message_id}/untrash", None, curl)


def undo_decision(message_id: str, decision: str, curl: CurlFn = _curl) -> None:
    """Reverse a just-applied triage decision, restoring the email to the
    unread inbox (the state every digest email starts in).

    Every digest email is unread-and-in-inbox before triage, so undoing simply
    re-adds the INBOX and UNREAD labels (and, for receipts, strips the filed
    label). Trash is the exception -- untrash restores the message's prior
    labels on its own, so we don't re-add them.
    """
    if decision == "keep":
        # 'keep' only removed UNREAD; the message never left the inbox.
        _post_json(f"/messages/{message_id}/modify", {"addLabelIds": ["UNREAD"]}, curl)
    elif decision == "archive":
        _post_json(f"/messages/{message_id}/modify", {"addLabelIds": ["INBOX", "UNREAD"]}, curl)
    elif decision == "trash":
        untrash(message_id, curl)
    elif decision == "receipts":
        _post_json(
            f"/messages/{message_id}/modify",
            {"addLabelIds": ["INBOX", "UNREAD"], "removeLabelIds": [get_label_id(RECEIPTS_LABEL_NAME, curl)]},
            curl,
        )
    else:
        logger.warning("Unknown triage decision {!r} for {}; nothing to undo", decision, message_id)


# --- Reply / forward -----------------------------------------------------------


def _prefixed(subject: str, prefix: str) -> str:
    """``Re: x`` / ``Fwd: x`` -- without stacking a prefix the subject already has."""
    if subject.lower().startswith(prefix.lower()):
        return subject
    return f"{prefix} {subject}"


def reply_subject(subject: str) -> str:
    return _prefixed(subject, "Re:")


def forward_subject(subject: str) -> str:
    return _prefixed(subject, "Fwd:")


def reply_address(raw: RawEmail) -> str:
    """Where a reply goes: the Reply-To address if the email set one, else the sender."""
    return raw.reply_to or raw.sender_email


def _one_line(value: str) -> str:
    """A header value with every run of whitespace, line breaks included, collapsed to one space.

    Some senders' subjects carry line breaks, and a header holding one is refused
    when the message is built.
    """
    return " ".join(value.split())


def _text_to_html(text: str) -> str:
    return html.escape(text).replace("\n", "<br>")


def _original_html(raw: RawEmail) -> str:
    return raw.body_html or f"<pre>{html.escape(raw.body_text)}</pre>"


def _sender_label(raw: RawEmail) -> str:
    if raw.sender_name and raw.sender_name != raw.sender_email:
        return f"{raw.sender_name} <{raw.sender_email}>"
    return raw.sender_email


def build_outgoing(raw: RawEmail, mode: str, to: str, subject: str, body: str) -> EmailMessage:
    """Build the MIME message for a reply to, or a forward of, ``raw``.

    Both quote the original below the reader's text, as Gmail does: a reply in a
    blockquote under an "On <date>, <sender> wrote:" line, a forward under a
    "Forwarded message" header block. A reply carries In-Reply-To/References so
    it threads under the original for every recipient. (Attachments on the
    original are not carried along.)
    """
    msg = EmailMessage()
    msg["To"] = _one_line(to)
    msg["Subject"] = _one_line(subject)
    quoted_text = "\n".join(f"> {line}" for line in raw.body_text.splitlines())
    if mode == "reply":
        if raw.rfc_message_id:
            msg["In-Reply-To"] = _one_line(raw.rfc_message_id)
            msg["References"] = _one_line(f"{raw.rfc_references} {raw.rfc_message_id}")
        intro = f"On {raw.date_display}, {_sender_label(raw)} wrote:"
        text = f"{body}\n\n{intro}\n{quoted_text}"
        html_body = (
            f"<div>{_text_to_html(body)}</div><br>"
            f'<div class="gmail_quote"><div>{html.escape(intro)}</div>'
            f'<blockquote class="gmail_quote" style="margin:0 0 0 .8ex;border-left:1px solid #ccc;padding-left:1ex">'
            f"{_original_html(raw)}</blockquote></div>"
        )
    else:
        header_lines = [
            "---------- Forwarded message ---------",
            f"From: {_sender_label(raw)}",
            f"Date: {raw.date_display}",
            f"Subject: {raw.subject}",
        ]
        if raw.account:
            header_lines.append(f"To: {raw.account}")
        text = "\n".join([body, "", *header_lines, "", raw.body_text])
        html_body = (
            f"<div>{_text_to_html(body)}</div><br>"
            f'<div class="gmail_quote">{"<br>".join(html.escape(h) for h in header_lines)}<br><br>'
            f"{_original_html(raw)}</div>"
        )
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    return msg


def send_message(msg: EmailMessage, thread_id: str, curl: CurlFn = _curl) -> dict:
    """Send a built message from the account ``curl`` is bound to.

    Gmail fills in From with that account. ``thread_id`` files a reply into the
    original's conversation; pass "" for a forward, which starts a new one.
    """
    body: dict = {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")}
    if thread_id:
        body["threadId"] = thread_id
    return _post_json_via_file("/messages/send", body, curl)
