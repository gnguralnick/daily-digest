"""Orchestrate a digest run: fetch unread mail, process it, order it.

This is the pipeline the web layer calls. It reports coarse progress through a
callback so the UI can show what stage it's in, and returns a fully assembled
``Digest`` (the web layer persists it and renders it).
"""

import concurrent.futures
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from loguru import logger

from daily_digest import cache as cache_store
from daily_digest import github, gmail, processor, raw_cache
from daily_digest import pr_cache as pr_cache_store
from daily_digest.github import GitHubCurlFn
from daily_digest.gmail import Account, GmailError, GmailRateLimitError
from daily_digest.models import (
    Category,
    Digest,
    DigestEmail,
    PullRequestCard,
    PullRequestRef,
    PullRequestUpdate,
    RawEmail,
)
from daily_digest.processor import (
    _LLM_ERRORS,
    DEFAULT_MODEL,
    CompleteFn,
    ProcessingError,
    process_inbox,
    summarize_pull_request,
)

# Progress callback: (stage, completed, total) -> None.
StageFn = Callable[[str, int, int], None]

# Display order of the cards: what needs action first, promotions last.
_CATEGORY_RANK = {
    Category.NEEDS_YOU: 0,
    Category.PERSONAL: 1,
    Category.READING: 2,
    Category.RECEIPT: 3,
    Category.OTHER: 4,
    Category.PROMOTION: 5,
    Category.JOB_OUTREACH: 6,
}


# How many messages are fetched at once, and the pauses before each retry of a
# fetch Gmail refused for quota. The limit is per user per minute, so the pauses
# step out to a full minute before a message is given up on for this run.
_FETCH_WORKERS = 4
_RATE_LIMIT_PAUSES: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0)

# Pauses between retries: an interruptible wait, not a blocking sleep. Tests
# pass their own to run instantly.
WaitFn = Callable[[float], object]


def _fetch_with_retry(account: Account, message_id: str, wait: WaitFn) -> RawEmail:
    """Fetch one message, pausing and retrying while Gmail refuses it for quota."""
    for pause in _RATE_LIMIT_PAUSES:
        try:
            return gmail.fetch_message(message_id, account.curl, account.email)
        except GmailRateLimitError:
            wait(pause)
    return gmail.fetch_message(message_id, account.curl, account.email)


def _fetch_all(
    jobs: list[tuple[Account, str]],
    on_progress: StageFn | None,
    known: dict[str, RawEmail] | None = None,
    wait: WaitFn = threading.Event().wait,
) -> list[RawEmail]:
    """Fetch and parse messages across every account, reusing ones already fetched.

    Each job pairs an account with one of its unread message ids; the fetched
    ``RawEmail`` is tagged with that account so triage can later route back to the
    inbox it came from. A message already in ``known`` (keyed by
    ``raw_cache.key``) is reused as is -- a Gmail message never changes -- so a
    refresh only fetches new mail. A fetch Gmail refuses for quota is retried after
    a pause; a message that still fails is skipped so one bad message never
    aborts a run.
    """
    known = known or {}
    raws: list[RawEmail] = []
    to_fetch: list[tuple[Account, str]] = []
    for account, mid in jobs:
        hit = known.get(raw_cache.key(account.email, mid))
        if hit is not None:
            raws.append(hit)
        else:
            to_fetch.append((account, mid))
    done = len(raws)
    total = len(jobs)
    if on_progress is not None:
        on_progress("fetching", done, total)
    with concurrent.futures.ThreadPoolExecutor(max_workers=_FETCH_WORKERS) as pool:
        futures = {
            pool.submit(_fetch_with_retry, account, mid, wait): (account, mid)
            for account, mid in to_fetch
        }
        for future in concurrent.futures.as_completed(futures):
            account, mid = futures[future]
            done += 1
            try:
                raws.append(future.result())
            except GmailError as e:
                logger.warning("Skipping message {} in {!r}: {}", mid, account.email, e)
            if on_progress is not None:
                on_progress("fetching", done, total)
    return raws


def _cache_key(raw: RawEmail) -> str:
    """The per-email cache key, namespaced by account so ids never collide."""
    return f"{raw.account}\t{raw.message_id}"


def _order(emails: list[DigestEmail]) -> list[DigestEmail]:
    return sorted(
        emails,
        key=lambda de: (_CATEGORY_RANK.get(de.processed.category, 99), -de.raw.date_sort),
    )


# How much of each PR email's body to feed the summarizer -- enough for a comment
# or review, capped so a long thread stays affordable.
_PR_BODY_CHARS = 1500


def _partition_github(
    raws: list[RawEmail], gh_curl: GitHubCurlFn
) -> tuple[dict[str, tuple[PullRequestRef, list[RawEmail]]], list[RawEmail]]:
    """Split raws into PR groups (by pull request) and everything else.

    Non-GitHub mail never triggers a network call; only CI mail that lacks a PR
    number in its headers does a commit->PR lookup (memoised per commit).
    """
    groups: dict[str, tuple[PullRequestRef, list[RawEmail]]] = {}
    others: list[RawEmail] = []
    sha_cache: dict[str, int | None] = {}
    for raw in raws:
        ref = github.classify(raw, gh_curl, sha_cache)
        if ref is None:
            others.append(raw)
            continue
        _, members = groups.setdefault(ref.key, (ref, []))
        members.append(raw)
    return groups, others


def _build_pr_context(title: str, ref: PullRequestRef, state: str, ci_failing: bool, members: list[RawEmail]) -> str:
    """Assemble the summarizer prompt body from a PR's facts and its emails."""
    lines = [
        f"PR: {title}",
        f"Repo: {ref.owner}/{ref.repo}  #{ref.number}",
        f"State: {state}",
        f"CI: {'failing' if ci_failing else 'not reported failing'}",
        "",
        "Notification emails (oldest first):",
    ]
    for raw in sorted(members, key=lambda r: r.date_sort):
        reason, _, _ = github.describe_update(raw)
        lines.append(f"\n--- [{raw.date_display}] {raw.sender_name} — {reason}")
        body = raw.body_text.strip()
        if body:
            lines.append(body[:_PR_BODY_CHARS])
    return "\n".join(lines)


def _fallback_needs_you(state: str, ci_failing: bool, updates: list[PullRequestUpdate]) -> bool:
    """Whether a PR needs the reader, used when the LLM summary is unavailable."""
    if state != "open":
        return False
    if ci_failing:
        return True
    actionable = {"review requested", "mentioned you", "reviewed", "commented", "changes requested"}
    return any(u.reason in actionable for u in updates)


def _build_pr_card(
    ref: PullRequestRef,
    members: list[RawEmail],
    gh_curl: GitHubCurlFn,
    model: str,
    complete: CompleteFn,
) -> tuple[PullRequestCard, float]:
    """Build one PR card from its member emails (one API call + one LLM call).

    Degrades gracefully: if the GitHub metadata call or the LLM summary fails,
    the card still renders from header-derived facts rather than being dropped.
    """
    updates = sorted((github.build_update(r) for r in members), key=lambda u: u.when_sort)
    ci_failing = any(u.reason == "CI failed" for u in updates)

    meta = github.fetch_pr_meta(ref, gh_curl)
    # Prefer a real PR-thread subject for the fallback title (it carries a clean
    # "(PR #N)"); CI subjects are noisier.
    subject_source = next(
        (r for r in members if not github.is_ci_email(r)), members[-1]
    ).subject
    if meta is not None:
        title = meta.title or github.title_from_subject(subject_source)
        state = meta.state
    else:
        title = github.title_from_subject(subject_source)
        state = "merged" if any(u.reason == "merged" for u in updates) else "open"

    cost = 0.0
    context = _build_pr_context(title, ref, state, ci_failing, members)
    try:
        summary, cost = summarize_pull_request(context, model=model, complete=complete)
        headline = summary.headline
        summary_text = summary.summary
        needs_you = summary.needs_you and state == "open"
    except (ProcessingError, *_LLM_ERRORS) as e:
        logger.warning("Could not summarize PR {}: {}", ref.key, e)
        headline = updates[-1].reason if updates else ""
        summary_text = ""
        needs_you = _fallback_needs_you(state, ci_failing, updates)

    card = PullRequestCard(
        key=ref.key,
        owner=ref.owner,
        repo=ref.repo,
        number=ref.number,
        title=title,
        url=ref.url,
        state=state,
        ci_failing=ci_failing,
        needs_you=needs_you,
        headline=headline,
        summary=summary_text,
        updates=updates,
        latest_sort=updates[-1].when_sort if updates else 0.0,
    )
    return card, cost


def _order_pr_cards(cards: list[PullRequestCard]) -> list[PullRequestCard]:
    """Needs-you PRs first, then most-recently-active first."""
    return sorted(cards, key=lambda c: (0 if c.needs_you else 1, -c.latest_sort))


def _build_pr_cards(
    groups: dict[str, tuple[PullRequestRef, list[RawEmail]]],
    gh_curl: GitHubCurlFn,
    model: str,
    complete: CompleteFn,
    cache_dir: Path | None,
    on_progress: StageFn | None = None,
) -> tuple[list[PullRequestCard], float]:
    """Build every PR card, reusing cached cards whose member set is unchanged.

    Reports coarse progress under the ``pull_requests`` stage as each card is
    assembled -- building a card can cost a GitHub call plus an LLM summary, so
    without this the UI would sit pinned at the end of the fetch stage while the
    PR work runs.
    """
    cache = pr_cache_store.load(cache_dir) if cache_dir is not None else {}
    fresh: dict[str, tuple[str, PullRequestCard]] = {}
    cards: list[PullRequestCard] = []
    total_cost = 0.0
    total = len(groups)
    done = 0
    for key, (ref, members) in groups.items():
        signature = pr_cache_store.signature_for(key, [r.message_id for r in members])
        hit = cache.get(key)
        if hit is not None and hit[0] == signature:
            cards.append(hit[1])
            fresh[key] = hit
        else:
            card, cost = _build_pr_card(ref, members, gh_curl, model, complete)
            total_cost += cost
            cards.append(card)
            fresh[key] = (signature, card)
        done += 1
        if on_progress is not None:
            on_progress("pull_requests", done, total)
    if cache_dir is not None:
        pr_cache_store.save(cache_dir, fresh, keep_keys=set(groups))
    return _order_pr_cards(cards), total_cost


def generate_digest(
    accounts: list[Account],
    max_emails: int | None = None,
    model: str = DEFAULT_MODEL,
    on_progress: StageFn | None = None,
    complete: CompleteFn = processor._complete,
    gh_curl: GitHubCurlFn = github._curl,
    cache_dir: Path | None = None,
    wait: WaitFn = threading.Event().wait,
) -> Digest:
    """Run the full pipeline over every account and return one merged ``Digest``.

    Unread mail from all ``accounts`` is fetched, tagged with its source inbox,
    and merged into a single ordered digest. ``max_emails`` caps each account's
    run. A per-email cache under ``cache_dir`` (keyed by account + Gmail message
    id) means a re-run only calls the LLM for emails not seen before. GitHub PR
    notifications are pulled out of the per-email path and collapsed into one card
    per pull request (``gh_curl`` is the GitHub API transport), cached by PR so an
    unchanged thread is free.
    """
    jobs: list[tuple[Account, str]] = []
    total_unread = 0
    for account in accounts:
        ids = gmail.list_unread_ids(max_emails, account.curl)
        # When capped and the cap was hit, ask Gmail for this account's true unread
        # total; otherwise the ids we listed ARE its every unread message.
        if max_emails is not None and len(ids) >= max_emails:
            total_unread += gmail.count_unread(account.curl)
        else:
            total_unread += len(ids)
        jobs.extend((account, mid) for mid in ids)

    if on_progress is not None:
        on_progress("fetching", 0, len(jobs))
    known = raw_cache.load(cache_dir) if cache_dir is not None else {}
    raws = _fetch_all(jobs, on_progress, known, wait)
    if cache_dir is not None:
        # Keep a copy of every message still unread; drop what has left the inbox.
        fetched = {raw_cache.key(r.account, r.message_id): r for r in raws}
        raw_cache.save(cache_dir, {**known, **fetched}, keep_keys={raw_cache.key(a.email, mid) for a, mid in jobs})

    # Pull GitHub PR notifications out first -- they're grouped per pull request,
    # not summarized one email at a time.
    groups, raws = _partition_github(raws, gh_curl)
    if on_progress is not None and groups:
        on_progress("pull_requests", 0, len(groups))
    pr_cards, pr_cost = _build_pr_cards(
        groups, gh_curl, model, complete, cache_dir, on_progress
    )

    # Split the remaining mail into cache hits (skip the LLM) and misses.
    cache = cache_store.load(cache_dir) if cache_dir is not None else {}
    cached: list[DigestEmail] = []
    uncached: list[RawEmail] = []
    for raw in raws:
        hit = cache.get(_cache_key(raw))
        if hit is not None:
            cached.append(DigestEmail(raw=raw, processed=hit))
        else:
            uncached.append(raw)
    if on_progress is not None:
        on_progress("processing", len(cached), len(raws))

    def _proc_progress(done: int, total: int) -> None:
        if on_progress is not None:
            on_progress("processing", len(cached) + done, len(raws))

    newly, process_cost = process_inbox(
        uncached, model=model, on_progress=_proc_progress, complete=complete
    )

    processed = cached + newly

    # Update + persist the cache (pruned to the current non-PR unread set, across
    # every account -- keys are namespaced by account so ids can't collide).
    if cache_dir is not None:
        for de in newly:
            cache[_cache_key(de.raw)] = de.processed
        cache_store.save(cache_dir, cache, keep_ids={_cache_key(r) for r in raws})

    return Digest(
        generated_at=datetime.now().strftime("%A, %B %-d · %-I:%M %p"),
        total_unread=total_unread,
        processed_count=len(processed) + sum(len(m) for _, m in groups.values()),
        model=model,
        cost_usd=round(process_cost + pr_cost, 4),
        pull_requests=pr_cards,
        emails=_order(processed),
    )
