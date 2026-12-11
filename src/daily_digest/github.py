"""Recognise GitHub PR notification mail and resolve it to a pull request.

GitHub sends a separate email for every event on a pull request -- a comment, a
review, a push, a merge, a CI failure -- so a single PR can leave a dozen unread
messages. This module recognises those emails and maps each to the pull request
it belongs to, so the digest can collapse them into one card per PR.

Two email families need two strategies:

- **Thread events** (comments, reviews, pushes, merges, review requests): the
  RFC ``Message-ID``/``References`` embed ``owner/repo/pull/NUMBER`` verbatim, so
  the PR is read straight from headers -- no network call.
- **CI failures** (GitHub Actions "run failed" mail): these carry only the repo
  (``List-ID``) and the failing commit's short SHA (in the subject), never the PR
  number. The PR is resolved with one GitHub API call -- ``commits/{sha}/pulls``
  -- through the same ``latchkey`` transport ``gmail.py`` uses. A failure to
  resolve simply leaves the email ungrouped (it renders as an ordinary card).

All GitHub calls go through ``latchkey curl`` so the user's credentials are
injected transparently; the transport is an injectable ``CurlFn`` defaulting to
the real ``_curl`` and faked in tests.
"""

import json
import re
import subprocess
from collections.abc import Callable

from loguru import logger

from daily_digest.models import PullRequestRef, PullRequestUpdate, RawEmail

API = "https://api.github.com"

# Notification mail comes from GitHub's servers; gate everything on the sender so
# ordinary mail never triggers a lookup.
_GITHUB_SENDER_SUFFIX = "@github.com"

# owner/repo/pull/NUMBER as embedded in a PR notification's Message-ID/References,
# e.g. "<imbue-ai/mngr-internal/pull/206/c5134132766@github.com>".
_PR_KEY_RE = re.compile(r"([A-Za-z0-9][\w.-]*)/([A-Za-z0-9][\w.-]*)/pull/(\d+)")

# The failing commit's short SHA sits in a CI subject's trailing parens,
# e.g. "[owner/repo] PR run failed: CI - <title> (ee55091)".
_SHA_RE = re.compile(r"\(([0-9a-f]{7,40})\)\s*$")

# The transport seam: run ``latchkey curl`` with these args, return stdout bytes.
CurlFn = Callable[[list[str]], bytes]
GitHubCurlFn = CurlFn  # a distinct alias for callers that also hold a Gmail CurlFn


class GitHubError(RuntimeError):
    """A GitHub API call through latchkey failed."""


def _curl(args: list[str]) -> bytes:
    result = subprocess.run(
        ["latchkey", "curl", "-s", "-H", "Accept: application/vnd.github+json", *args],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace")[:500]
        raise GitHubError(f"latchkey curl failed ({result.returncode}): {detail}")
    return result.stdout


def _get_json(url: str, curl: CurlFn) -> object:
    raw = curl([url])
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise GitHubError(f"GitHub returned non-JSON for {url}: {raw[:200]!r}") from e


def is_github(raw: RawEmail) -> bool:
    """Whether an email came from GitHub's notification system."""
    return raw.sender_email.lower().endswith(_GITHUB_SENDER_SUFFIX)


def _owner_repo_from_list_id(list_id: str) -> tuple[str, str] | None:
    """Pull ``(owner, repo)`` out of a GitHub List-ID header.

    GitHub sets List-ID to ``"owner/repo <repo.owner.github.com>"``; the human
    part before the angle bracket is the reliable ``owner/repo``.
    """
    label = list_id.split("<", 1)[0].strip()
    if label.count("/") != 1:
        return None
    owner, repo = label.split("/", 1)
    if owner and repo:
        return owner, repo
    return None


def pr_ref_from_headers(raw: RawEmail) -> PullRequestRef | None:
    """Read the PR from a thread email's headers, or ``None`` if absent.

    Purely local -- no network call. Covers comment/review/push/merge/mention
    mail, whose Message-ID and References embed ``owner/repo/pull/NUMBER``.
    """
    match = _PR_KEY_RE.search(f"{raw.rfc_message_id} {raw.rfc_references}")
    if match is None:
        return None
    return PullRequestRef(owner=match.group(1), repo=match.group(2), number=int(match.group(3)))


def is_ci_email(raw: RawEmail) -> bool:
    """Whether an email is a GitHub Actions CI notification (a "run failed" mail)."""
    return (
        raw.github_reason == "ci_activity"
        or "/check-suites/" in raw.rfc_message_id
        or "/check-runs/" in raw.rfc_message_id
        or "run failed" in raw.subject.lower()
    )


def _sha_from_subject(subject: str) -> str | None:
    match = _SHA_RE.search(subject.strip())
    return match.group(1) if match else None


def resolve_pr_for_commit(
    owner: str, repo: str, sha: str, curl: CurlFn, sha_cache: dict[str, int | None]
) -> int | None:
    """Return the PR number a commit belongs to, or ``None`` if there is none.

    Memoised per ``owner/repo@sha`` so a run with many CI failures on the same
    commit costs one call. A network/parse error resolves to ``None`` (the email
    just stays ungrouped) rather than sinking the whole digest.
    """
    cache_key = f"{owner}/{repo}@{sha}"
    if cache_key in sha_cache:
        return sha_cache[cache_key]
    number: int | None = None
    try:
        data = _get_json(f"{API}/repos/{owner}/{repo}/commits/{sha}/pulls", curl)
        if isinstance(data, list) and data and isinstance(data[0], dict):
            raw_number = data[0].get("number")
            if isinstance(raw_number, int):
                number = raw_number
    except GitHubError as e:
        logger.warning("Could not resolve PR for {}/{}@{}: {}", owner, repo, sha, e)
    sha_cache[cache_key] = number
    return number


def classify(
    raw: RawEmail, curl: CurlFn, sha_cache: dict[str, int | None]
) -> PullRequestRef | None:
    """Map a GitHub email to its pull request, or ``None`` if it isn't one.

    Tries the header path first (free); falls back to a commit->PR lookup for CI
    mail. Non-GitHub mail returns ``None`` immediately without any network call.
    """
    if not is_github(raw):
        return None
    ref = pr_ref_from_headers(raw)
    if ref is not None:
        return ref
    if not is_ci_email(raw):
        return None
    owner_repo = _owner_repo_from_list_id(raw.list_id)
    sha = _sha_from_subject(raw.subject)
    if owner_repo is None or sha is None:
        return None
    owner, repo = owner_repo
    number = resolve_pr_for_commit(owner, repo, sha, curl, sha_cache)
    if number is None:
        return None
    return PullRequestRef(owner=owner, repo=repo, number=number)


class PrMeta:
    """Authoritative PR facts from the GitHub API: title and lifecycle state."""

    def __init__(self, title: str, state: str) -> None:
        self.title = title
        self.state = state  # "open" | "merged" | "closed"


def fetch_pr_meta(ref: PullRequestRef, curl: CurlFn) -> PrMeta | None:
    """Fetch a PR's real title and state, or ``None`` if the call fails.

    ``state`` collapses GitHub's ``state`` + ``merged`` into one of open/merged/
    closed. A ``None`` return lets the caller fall back to header-derived values
    rather than dropping the card.
    """
    try:
        data = _get_json(f"{API}/repos/{ref.owner}/{ref.repo}/pulls/{ref.number}", curl)
    except GitHubError as e:
        logger.warning("Could not fetch PR {}: {}", ref.key, e)
        return None
    if not isinstance(data, dict) or "title" not in data:
        return None
    if data.get("merged"):
        state = "merged"
    elif data.get("state") == "closed":
        state = "closed"
    else:
        state = "open"
    return PrMeta(title=str(data.get("title") or ""), state=state)


# A short comment/review quote for the timeline comes from Gmail's own snippet
# (the first ~100 chars of the message), trimmed of GitHub's boilerplate so only
# the actual comment text remains.
_MAX_QUOTE = 160

# GitHub prefixes a comment snippet with a notification line ("<user> left a
# comment (repo#12)", "commented on this pull request."); strip up to and
# including it so the quote is the human's words, not the wrapper.
_SNIPPET_LEAD_RE = re.compile(
    r"^.*?(?:left a comment(?:\s*\([^)]*\))?"
    r"|commented on this pull request"
    r"|approved these changes"
    r"|requested changes(?: on this pull request)?)[.:]?\s*",
    re.IGNORECASE,
)
_SNIPPET_TAIL_MARKERS = ("Reply to this email directly", "You can view, comment on")


def _quote_from_snippet(snippet: str) -> str:
    text = snippet.strip()
    for marker in _SNIPPET_TAIL_MARKERS:
        idx = text.find(marker)
        if idx != -1:
            text = text[:idx].strip()
    text = _SNIPPET_LEAD_RE.sub("", text, count=1).strip()
    if len(text) > _MAX_QUOTE:
        text = text[:_MAX_QUOTE].rstrip() + "…"
    return text


def describe_update(raw: RawEmail) -> tuple[str, bool, str]:
    """Classify one PR email into a timeline label ``(reason, negative, detail)``.

    Reads the RFC Message-ID path and X-GitHub-Reason -- both set by GitHub -- so
    a comment, a review, a push, a merge and a CI failure each read distinctly.
    ``negative`` drives the red styling; ``detail`` is a failing commit SHA (CI)
    or a short comment quote.
    """
    if is_ci_email(raw):
        failed = "run failed" in raw.subject.lower()
        return ("CI failed" if failed else "CI update", failed, _sha_from_subject(raw.subject) or "")

    msg_id = raw.rfc_message_id
    reason = raw.github_reason
    quote = _quote_from_snippet(raw.snippet)

    if re.search(r"/pull/\d+/review/", msg_id):
        return "reviewed", False, quote
    if "/before/" in msg_id and "/after/" in msg_id:
        return "pushed commits", False, ""
    if re.search(r"/pull/\d+/c\d+", msg_id):
        return "commented", False, quote
    if re.search(r"\bmerged\b", raw.body_text[:400], re.IGNORECASE):
        return "merged", False, ""

    label = {
        "review_requested": "review requested",
        "mention": "mentioned you",
        "assign": "assigned you",
        "comment": "commented",
        "state_change": "updated",
    }.get(reason, reason.replace("_", " ") if reason else "updated")
    return label, False, quote if label == "commented" else ""


def build_update(raw: RawEmail) -> PullRequestUpdate:
    """Turn one PR notification email into a single timeline entry."""
    reason, negative, detail = describe_update(raw)
    return PullRequestUpdate(
        account=raw.account,
        message_id=raw.message_id,
        actor=raw.sender_name,
        when=raw.date_display,
        when_sort=raw.date_sort,
        reason=reason,
        negative=negative,
        detail=detail,
        gmail_url=raw.gmail_url,
        body_html=raw.body_html,
    )


def title_from_subject(subject: str) -> str:
    """Best-effort PR title from an email subject, for when the API is unavailable.

    Strips a leading ``Re:``, a ``[owner/repo]`` prefix, and a trailing
    ``(PR #NN)`` / ``(#NN)`` so ``"Re: [o/r] Fix the thing (PR #12)"`` becomes
    ``"Fix the thing"``.
    """
    text = subject.strip()
    text = re.sub(r"^(re:\s*)+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^\[[^\]]+\]\s*", "", text)
    # CI subjects read "PR run failed: CI - <title> (sha)"; peel back to the title.
    text = re.sub(r"^(PR\s+)?run failed:\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^CI\s*[-:]\s*", "", text)
    text = re.sub(r"\s*\([0-9a-f]{7,40}\)\s*$", "", text)  # trailing commit sha
    text = re.sub(r"\s*\(#?(?:PR\s*)?#?\d+\)\s*$", "", text, flags=re.IGNORECASE)
    return text.strip()
