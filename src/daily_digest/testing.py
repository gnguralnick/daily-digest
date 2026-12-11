"""Test helpers: a fake ``latchkey`` transport, Gmail message builders, and a
fake LLM completion. Imported by the ``*_test.py`` modules so no test ever makes
a real Gmail or LLM call.
"""

import base64
import json
from collections.abc import Mapping
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path

from daily_digest.models import (
    PROCESSED_VERSION,
    ActionDetail,
    ArticleItem,
    Category,
    Digest,
    DigestEmail,
    EventItem,
    LinkItem,
    ProcessedEmail,
    PullRequestCard,
    PullRequestUpdate,
    RawEmail,
    ReceiptDetail,
    RecruitingDetail,
)


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def build_message(
    message_id: str = "m1",
    thread_id: str = "t1",
    subject: str = "Hello",
    sender: str = "Jane Doe <jane@example.com>",
    date: str = "Fri, 18 Jul 2026 09:00:00 +0000",
    html: str = "",
    text: str = "",
    unsubscribe: str = "",
    snippet: str = "a snippet",
    label_ids: list[str] | None = None,
    rfc_message_id: str = "",
    references: str = "",
    in_reply_to: str = "",
    list_id: str = "",
    github_reason: str = "",
) -> dict:
    """Build a Gmail ``messages.get`` (format=full) response dict."""
    headers = [
        {"name": "From", "value": sender},
        {"name": "Subject", "value": subject},
        {"name": "Date", "value": date},
    ]
    if unsubscribe:
        headers.append({"name": "List-Unsubscribe", "value": unsubscribe})
    for name, value in (
        ("Message-ID", rfc_message_id),
        ("References", references),
        ("In-Reply-To", in_reply_to),
        ("List-ID", list_id),
        ("X-GitHub-Reason", github_reason),
    ):
        if value:
            headers.append({"name": name, "value": value})

    if html:
        payload = {"mimeType": "text/html", "headers": headers, "body": {"data": _b64url(html), "size": len(html)}}
    elif text:
        payload = {"mimeType": "text/plain", "headers": headers, "body": {"data": _b64url(text), "size": len(text)}}
    else:
        payload = {"mimeType": "text/plain", "headers": headers, "body": {"size": 0}}

    return {
        "id": message_id,
        "threadId": thread_id,
        "snippet": snippet,
        "labelIds": label_ids or ["UNREAD", "INBOX"],
        "payload": payload,
    }


class FakeCurl:
    """A stand-in for ``gmail._curl``.

    Records every call. Returns a response chosen by matching a registered
    substring against the request URL; POSTs that don't match return ``{}``.
    """

    def __init__(self, responses: Mapping[str, object] | None = None) -> None:
        self.calls: list[list[str]] = []
        # (url, JSON body) of every POST whose body came from a file
        # (``--data-binary @path``), read at call time since the file is temporary.
        self.file_posts: list[tuple[str, dict]] = []
        self._responses = responses or {}

    def __call__(self, args: list[str]) -> bytes:
        self.calls.append(args)
        if "--data-binary" in args:
            ref = args[args.index("--data-binary") + 1]
            post_url = next((a for a in args if a.startswith("http")), "")
            self.file_posts.append((post_url, json.loads(Path(ref.removeprefix("@")).read_text())))
        url = next((a for a in args if a.startswith("http")), "")
        for key, value in self._responses.items():
            if key in url:
                return json.dumps(value).encode("utf-8")
        return b"{}"

    def posts_to(self, needle: str) -> list[dict]:
        """Return the JSON bodies of recorded POSTs whose URL contains ``needle``."""
        bodies = []
        for args in self.calls:
            url = next((a for a in args if a.startswith("http")), "")
            if "-X" in args and "POST" in args and needle in url and "-d" in args:
                bodies.append(json.loads(args[args.index("-d") + 1]))
        return bodies


def sent_messages(curl: "FakeCurl") -> list[tuple[dict, "EmailMessage"]]:
    """Every ``messages/send`` call on ``curl``: its JSON body and the decoded MIME message."""
    out = []
    for url, body in curl.file_posts:
        if url.endswith("/messages/send"):
            msg = message_from_bytes(base64.urlsafe_b64decode(body["raw"]), policy=default_policy)
            out.append((body, msg))
    return out


def body_content(msg: EmailMessage, subtype: str) -> str:
    """The decoded ``text/<subtype>`` body of a sent message; fails the test if it has none."""
    part = msg.get_body((subtype,))
    assert part is not None, f"sent message has no text/{subtype} body"
    return part.get_content()


def fake_complete(text: str, cost: float = 0.001):
    """Return a ``CompleteFn`` that always yields ``(text, cost)``."""
    def _complete(model: str, system: str, user: str, max_tokens: int) -> tuple[str, float]:
        return text, cost
    return _complete


def build_digest_email(
    message_id: str = "m1",
    subject: str = "Hello",
    category: Category = Category.READING,
    summary: str = "A short summary.",
    body_html: str = "<p>original body</p>",
    events: list[EventItem] | None = None,
    articles: list[ArticleItem] | None = None,
    receipt: ReceiptDetail | None = None,
    primary_url: str = "",
    sender_name: str = "Sender Name",
    sender_email: str = "sender@example.com",
    reply_to: str = "",
    rfc_message_id: str = "",
    account: str = "",
    date_sort: float = 1.0,
    action: ActionDetail | None = None,
    line: str = "",
    group: str = "",
    merge_key: str = "",
    links: list[LinkItem] | None = None,
    recruiting: RecruitingDetail | None = None,
    article_in_body: bool = False,
) -> DigestEmail:
    """Build one assembled ``DigestEmail`` (raw email joined to its LLM read)."""
    raw = RawEmail(
        account=account,
        message_id=message_id,
        thread_id="t1",
        subject=subject,
        sender_name=sender_name,
        sender_email=sender_email,
        reply_to=reply_to,
        rfc_message_id=rfc_message_id,
        date_display="9:00 AM",
        date_sort=date_sort,
        snippet="a snippet",
        body_text="body text",
        body_html=body_html,
        gmail_url=f"https://mail.google.com/mail/u/0/#all/{message_id}",
    )
    processed = ProcessedEmail(
        category=category,
        summary=summary,
        primary_url=primary_url,
        events=events or [],
        articles=articles or [],
        receipt=receipt,
        action=action,
        line=line,
        group=group,
        merge_key=merge_key,
        links=links or [],
        recruiting=recruiting,
        article_in_body=article_in_body,
        version=PROCESSED_VERSION,
    )
    return DigestEmail(raw=raw, processed=processed)


def build_pr_update(
    message_id: str = "g1",
    actor: str = "Reviewer",
    reason: str = "commented",
    when: str = "Jul 30, 9:00 AM",
    when_sort: float = 1.0,
    negative: bool = False,
    detail: str = "",
    body_html: str = "<p>comment body</p>",
) -> PullRequestUpdate:
    """Build one PR timeline entry."""
    return PullRequestUpdate(
        message_id=message_id,
        actor=actor,
        when=when,
        when_sort=when_sort,
        reason=reason,
        negative=negative,
        detail=detail,
        gmail_url=f"https://mail.google.com/mail/u/0/#all/{message_id}",
        body_html=body_html,
    )


def build_pr_card(
    key: str = "octo/repo#7",
    owner: str = "octo",
    repo: str = "repo",
    number: int = 7,
    title: str = "Fix the thing",
    state: str = "open",
    ci_failing: bool = False,
    needs_you: bool = False,
    headline: str = "Awaiting review",
    summary: str = "A short PR summary.",
    updates: list[PullRequestUpdate] | None = None,
) -> PullRequestCard:
    """Build one assembled ``PullRequestCard`` for render/triage tests."""
    resolved = updates if updates is not None else [build_pr_update()]
    return PullRequestCard(
        key=key,
        owner=owner,
        repo=repo,
        number=number,
        title=title,
        url=f"https://github.com/{owner}/{repo}/pull/{number}",
        state=state,
        ci_failing=ci_failing,
        needs_you=needs_you,
        headline=headline,
        summary=summary,
        updates=resolved,
        latest_sort=resolved[-1].when_sort if resolved else 0.0,
    )


def build_digest(
    emails: list[DigestEmail] | None = None,
    pull_requests: list[PullRequestCard] | None = None,
) -> Digest:
    """Build a complete ``Digest`` ready to render or persist."""
    resolved_emails = emails if emails is not None else [build_digest_email()]
    resolved_prs = pull_requests or []
    return Digest(
        generated_at="Saturday, July 18 · 9:00 AM",
        total_unread=len(resolved_emails) + len(resolved_prs),
        processed_count=len(resolved_emails) + len(resolved_prs),
        model="claude-haiku-5-5",
        cost_usd=0.0123,
        pull_requests=resolved_prs,
        emails=resolved_emails,
    )
