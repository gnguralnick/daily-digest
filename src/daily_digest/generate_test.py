import json

from daily_digest import raw_cache
from daily_digest.generate import _order, generate_digest
from daily_digest.gmail import Account, CurlFn
from daily_digest.models import Category, DigestEmail, ProcessedEmail, RawEmail
from daily_digest.testing import FakeCurl, build_message, fake_complete


def _accounts(curl: CurlFn, email: str = "") -> list[Account]:
    """Wrap a single fake transport as the account list generate_digest expects."""
    return [Account(email=email, curl=curl)]


def _de(cat: Category, sort: float) -> DigestEmail:
    return DigestEmail(
        raw=RawEmail(
            message_id="m", thread_id="t", subject="s", sender_name="S", sender_email="s@x.co",
            date_display="", date_sort=sort, snippet="", body_text="", body_html="",
        ),
        processed=ProcessedEmail(category=cat, summary=""),
    )


def test_order_needs_you_first_then_by_recency() -> None:
    emails = [
        _de(Category.PROMOTION, 100.0),
        _de(Category.NEEDS_YOU, 1.0),
        _de(Category.NEEDS_YOU, 2.0),
        _de(Category.READING, 50.0),
    ]
    ordered = _order(emails)
    cats = [e.processed.category for e in ordered]
    assert cats[0] == Category.NEEDS_YOU
    assert cats[-1] == Category.PROMOTION
    # within needs_you, newer (higher date_sort) first
    assert ordered[0].raw.date_sort == 2.0


_EMAIL_JSON = '{"category": "reading", "summary": "s", "articles": [{"title": "A", "url": "https://x.co/a"}]}'


def test_generate_digest_end_to_end_offline() -> None:
    curl = FakeCurl({
        "/messages?": {"messages": [{"id": "id1"}, {"id": "id2"}], "resultSizeEstimate": 2},
        "/messages/id1": build_message(message_id="id1", subject="First", html="<p>one</p>"),
        "/messages/id2": build_message(message_id="id2", subject="Second", html="<p>two</p>"),
    })

    def complete(model: str, system: str, user: str, max_tokens: int) -> tuple[str, float]:
        return _EMAIL_JSON, 0.002

    digest = generate_digest(_accounts(curl), max_emails=5, complete=complete)
    assert digest.processed_count == 2
    assert digest.total_unread == 2  # fewer than max -> exact count
    assert {e.raw.subject for e in digest.emails} == {"First", "Second"}
    assert digest.cost_usd > 0


def test_generate_caches_per_email_across_runs(tmp_path) -> None:
    curl = FakeCurl({
        "/messages?": {"messages": [{"id": "id1"}, {"id": "id2"}]},
        "/messages/id1": build_message(message_id="id1", subject="First", html="<p>one</p>"),
        "/messages/id2": build_message(message_id="id2", subject="Second", html="<p>two</p>"),
    })
    per_email_calls = {"n": 0}

    def complete(model: str, system: str, user: str, max_tokens: int) -> tuple[str, float]:
        per_email_calls["n"] += 1
        return _EMAIL_JSON, 0.002

    # No max_emails -> processes all unread; cache_dir makes the second run cheap.
    first = generate_digest(_accounts(curl), complete=complete, cache_dir=tmp_path)
    assert first.processed_count == 2
    assert per_email_calls["n"] == 2

    second = generate_digest(_accounts(curl), complete=complete, cache_dir=tmp_path)
    assert second.processed_count == 2  # same result...
    assert per_email_calls["n"] == 2  # ...but no new per-email LLM calls


def test_generate_merges_multiple_accounts() -> None:
    curl_a = FakeCurl({
        "/messages?": {"messages": [{"id": "a1"}]},
        "/messages/a1": build_message(message_id="a1", subject="From A", html="<p>a</p>"),
    })
    curl_b = FakeCurl({
        "/messages?": {"messages": [{"id": "b1"}]},
        "/messages/b1": build_message(message_id="b1", subject="From B", html="<p>b</p>"),
    })
    accounts = [Account(email="a@x.co", curl=curl_a), Account(email="b@y.co", curl=curl_b)]
    digest = generate_digest(accounts, complete=fake_complete(_EMAIL_JSON))
    # Both inboxes are merged into one digest, each email tagged with its source.
    assert digest.total_unread == 2
    assert {e.raw.subject for e in digest.emails} == {"From A", "From B"}
    assert {e.raw.account for e in digest.emails} == {"a@x.co", "b@y.co"}


def test_generate_cache_is_namespaced_by_account(tmp_path) -> None:
    # Two accounts that happen to share a Gmail message id must NOT collide in the
    # per-email cache -- each is processed independently.
    curl_a = FakeCurl({
        "/messages?": {"messages": [{"id": "dup"}]},
        "/messages/dup": build_message(message_id="dup", subject="A copy", html="<p>a</p>"),
    })
    curl_b = FakeCurl({
        "/messages?": {"messages": [{"id": "dup"}]},
        "/messages/dup": build_message(message_id="dup", subject="B copy", html="<p>b</p>"),
    })
    calls = {"n": 0}

    def complete(model, system, user, max_tokens):
        calls["n"] += 1
        return _EMAIL_JSON, 0.002

    accounts = [Account(email="a@x.co", curl=curl_a), Account(email="b@y.co", curl=curl_b)]
    digest = generate_digest(accounts, complete=complete, cache_dir=tmp_path)
    assert calls["n"] == 2  # both processed despite the shared id
    assert {e.raw.account for e in digest.emails} == {"a@x.co", "b@y.co"}


# --- GitHub PR grouping -------------------------------------------------------

_PR_SUMMARY_JSON = '{"headline": "CI failing", "summary": "Fix CI.", "needs_you": true}'


def _gh_message(mid, subject, msgid, sender="Dev <notifications@github.com>", **kw):
    return build_message(message_id=mid, subject=subject, sender=sender,
                         rfc_message_id=msgid, html="<p>x</p>", **kw)


def test_generate_collapses_pr_emails_into_one_card() -> None:
    gmail_curl = FakeCurl({
        "/messages?": {"messages": [{"id": "a"}, {"id": "b"}, {"id": "c"}]},
        "/messages/a": _gh_message("a", "Re: [o/r] Fix (PR #206)", "<o/r/pull/206/c1@github.com>",
                                   references="<o/r/pull/206@github.com>", github_reason="comment"),
        "/messages/b": _gh_message("b", "Re: [o/r] Fix (PR #206)", "<o/r/pull/206/review/2@github.com>",
                                   references="<o/r/pull/206@github.com>"),
        "/messages/c": _gh_message("c", "[o/r] PR run failed: CI - Fix (abc1234)",
                                   "<o/r/check-suites/CS/3@github.com>",
                                   list_id="o/r <r.o.github.com>", github_reason="ci_activity"),
    })
    gh_curl = FakeCurl({
        "/commits/abc1234/pulls": [{"number": 206}],
        "/pulls/206": {"title": "Fix", "state": "open", "merged": False},
    })

    digest = generate_digest(
        _accounts(gmail_curl), max_emails=5, gh_curl=gh_curl,
        complete=fake_complete(_PR_SUMMARY_JSON, cost=0.004),
    )

    assert len(digest.pull_requests) == 1
    assert digest.emails == []
    card = digest.pull_requests[0]
    assert card.key == "o/r#206"
    assert set(card.message_ids) == {"a", "b", "c"}
    assert card.ci_failing is True
    assert card.state == "open"
    assert card.title == "Fix"
    assert card.needs_you is True
    assert digest.processed_count == 3


def test_non_pr_mail_still_flows_through_the_email_path() -> None:
    gmail_curl = FakeCurl({
        "/messages?": {"messages": [{"id": "a"}, {"id": "n"}]},
        "/messages/a": _gh_message("a", "Re: [o/r] Fix (PR #9)", "<o/r/pull/9/c1@github.com>",
                                   references="<o/r/pull/9@github.com>", github_reason="comment"),
        "/messages/n": build_message(message_id="n", subject="Newsletter", html="<p>read me</p>"),
    })
    gh_curl = FakeCurl({"/pulls/9": {"title": "Fix", "state": "open", "merged": False}})

    def complete(model, system, user, max_tokens):
        if "pull request" in system:
            return _PR_SUMMARY_JSON, 0.004
        return '{"category": "reading", "summary": "s"}', 0.001

    digest = generate_digest(_accounts(gmail_curl), max_emails=5, gh_curl=gh_curl, complete=complete)
    assert len(digest.pull_requests) == 1
    assert {e.raw.subject for e in digest.emails} == {"Newsletter"}


def test_pr_card_survives_a_failed_summary() -> None:
    gmail_curl = FakeCurl({
        "/messages?": {"messages": [{"id": "c"}]},
        "/messages/c": _gh_message("c", "[o/r] PR run failed: CI - Fix (abc1234)",
                                   "<o/r/check-suites/CS/3@github.com>",
                                   list_id="o/r <r.o.github.com>", github_reason="ci_activity"),
    })
    gh_curl = FakeCurl({
        "/commits/abc1234/pulls": [{"number": 206}],
        "/pulls/206": {"title": "Fix", "state": "open", "merged": False},
    })
    digest = generate_digest(
        _accounts(gmail_curl), max_emails=5, gh_curl=gh_curl, complete=fake_complete("not json"),
    )
    assert len(digest.pull_requests) == 1
    card = digest.pull_requests[0]
    assert card.ci_failing is True
    assert card.needs_you is True  # CI failing on an open PR -> needs you (fallback heuristic)


def test_generate_reports_a_pull_requests_progress_stage() -> None:
    gmail_curl = FakeCurl({
        "/messages?": {"messages": [{"id": "a"}, {"id": "b"}]},
        "/messages/a": _gh_message("a", "Re: [o/r] Fix (PR #1)", "<o/r/pull/1/c1@github.com>",
                                   references="<o/r/pull/1@github.com>", github_reason="comment"),
        "/messages/b": _gh_message("b", "Re: [o/r] Other (PR #2)", "<o/r/pull/2/c1@github.com>",
                                   references="<o/r/pull/2@github.com>", github_reason="comment"),
    })
    gh_curl = FakeCurl({
        "/pulls/1": {"title": "Fix", "state": "open", "merged": False},
        "/pulls/2": {"title": "Other", "state": "open", "merged": False},
    })
    stages: list[tuple[str, int, int]] = []
    generate_digest(
        _accounts(gmail_curl), max_emails=5, gh_curl=gh_curl,
        complete=fake_complete(_PR_SUMMARY_JSON, cost=0.004),
        on_progress=lambda stage, done, total: stages.append((stage, done, total)),
    )
    pr_stages = [s for s in stages if s[0] == "pull_requests"]
    # The stage is reported (so the UI moves off "fetching"), and its last tick
    # reflects every PR group built.
    assert pr_stages, "expected a pull_requests progress stage"
    assert pr_stages[-1] == ("pull_requests", 2, 2)


def test_pr_cards_cached_across_runs(tmp_path) -> None:
    gmail_curl = FakeCurl({
        "/messages?": {"messages": [{"id": "a"}]},
        "/messages/a": _gh_message("a", "Re: [o/r] Fix (PR #206)", "<o/r/pull/206/c1@github.com>",
                                   references="<o/r/pull/206@github.com>", github_reason="comment"),
    })
    gh_curl = FakeCurl({"/pulls/206": {"title": "Fix", "state": "open", "merged": False}})
    summary_calls = {"n": 0}

    def complete(model, system, user, max_tokens):
        summary_calls["n"] += 1
        return _PR_SUMMARY_JSON, 0.004

    generate_digest(_accounts(gmail_curl), max_emails=5, gh_curl=gh_curl, complete=complete, cache_dir=tmp_path)
    generate_digest(_accounts(gmail_curl), max_emails=5, gh_curl=gh_curl, complete=complete, cache_dir=tmp_path)
    assert summary_calls["n"] == 1  # second run reused the cached PR card


# --- Gmail quota: fetch only new mail, retry refusals ---


_QUOTA = {"error": {"code": 429, "message": "Quota exceeded for quota metric 'Total Query Cost' and limit 'Units per minute per user'"}}


def _fetches(curl: FakeCurl) -> list[str]:
    return [next(a for a in args if a.startswith("http")) for args in curl.calls if any("format=full" in a for a in args)]


def test_refresh_fetches_only_new_mail(tmp_path) -> None:
    responses = {
        "/messages?": {"messages": [{"id": "id1"}, {"id": "id2"}]},
        "/messages/id1": build_message(message_id="id1", subject="First"),
        "/messages/id2": build_message(message_id="id2", subject="Second"),
        "/messages/id3": build_message(message_id="id3", subject="Third"),
    }
    curl = FakeCurl(responses)
    complete = fake_complete(_EMAIL_JSON)
    generate_digest(_accounts(curl), complete=complete, cache_dir=tmp_path)
    assert len(_fetches(curl)) == 2

    # id3 arrives, id1 leaves the inbox: only id3 is fetched, and id1's copy is dropped.
    responses["/messages?"] = {"messages": [{"id": "id2"}, {"id": "id3"}]}
    second = generate_digest(_accounts(curl), complete=complete, cache_dir=tmp_path)
    assert {e.raw.subject for e in second.emails} == {"Second", "Third"}
    assert len(_fetches(curl)) == 3 and _fetches(curl)[-1].endswith("/messages/id3?format=full")
    assert set(raw_cache.load(tmp_path)) == {raw_cache.key("", "id2"), raw_cache.key("", "id3")}


class _FlakyQuotaCurl(FakeCurl):
    """Refuses the first ``refusals`` fetches of every message for quota, then serves it."""

    def __init__(self, responses: dict[str, dict], refusals: int) -> None:
        super().__init__(responses)
        self._refusals = refusals
        self._seen: dict[str, int] = {}

    def __call__(self, args: list[str]) -> bytes:
        url = next((a for a in args if a.startswith("http")), "")
        if "format=full" in url:
            self._seen[url] = self._seen.get(url, 0) + 1
            if self._seen[url] <= self._refusals:
                self.calls.append(args)
                return json.dumps(_QUOTA).encode()
        return super().__call__(args)


def test_quota_refusals_are_retried_not_dropped(tmp_path) -> None:
    curl = _FlakyQuotaCurl({
        "/messages?": {"messages": [{"id": "id1"}, {"id": "id2"}]},
        "/messages/id1": build_message(message_id="id1", subject="First"),
        "/messages/id2": build_message(message_id="id2", subject="Second"),
    }, refusals=2)
    pauses: list[float] = []
    digest = generate_digest(
        _accounts(curl), complete=fake_complete(_EMAIL_JSON), cache_dir=tmp_path, wait=pauses.append
    )
    assert {e.raw.subject for e in digest.emails} == {"First", "Second"}
    assert sorted(pauses) == [5.0, 5.0, 15.0, 15.0]


def test_message_still_refused_after_every_retry_is_skipped(tmp_path) -> None:
    curl = _FlakyQuotaCurl({
        "/messages?": {"messages": [{"id": "id1"}]},
        "/messages/id1": build_message(message_id="id1", subject="First"),
    }, refusals=99)
    pauses: list[float] = []
    digest = generate_digest(
        _accounts(curl), complete=fake_complete(_EMAIL_JSON), cache_dir=tmp_path, wait=pauses.append
    )
    assert digest.emails == []
    assert pauses == [5.0, 15.0, 30.0, 60.0]
    # Nothing was stored for it, so the next refresh tries it again.
    assert raw_cache.load(tmp_path) == {}
