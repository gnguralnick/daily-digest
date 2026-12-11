import json

from daily_digest import github
from daily_digest.gmail import parse_message
from daily_digest.models import RawEmail
from daily_digest.testing import FakeCurl, build_message


def _raw(**kw) -> RawEmail:
    return parse_message(build_message(**kw))


def test_pr_ref_from_headers_reads_owner_repo_number() -> None:
    raw = _raw(
        sender="Josh <notifications@github.com>",
        subject="Re: [o/r] Fix it (PR #206)",
        rfc_message_id="<imbue-ai/mngr-internal/pull/206/c51@github.com>",
        references="<imbue-ai/mngr-internal/pull/206@github.com>",
    )
    ref = github.pr_ref_from_headers(raw)
    assert ref is not None
    assert (ref.owner, ref.repo, ref.number) == ("imbue-ai", "mngr-internal", 206)
    assert ref.key == "imbue-ai/mngr-internal#206"
    assert ref.url == "https://github.com/imbue-ai/mngr-internal/pull/206"


def test_headers_path_never_calls_the_api() -> None:
    raw = _raw(
        sender="x <notifications@github.com>",
        rfc_message_id="<a/b/pull/9/review/1@github.com>",
    )
    curl = FakeCurl()
    ref = github.classify(raw, curl, {})
    assert ref is not None and ref.number == 9
    assert curl.calls == []  # no network for the header path


def test_non_github_mail_is_never_classified() -> None:
    raw = _raw(sender="Jane <jane@example.com>", subject="hi")
    curl = FakeCurl()
    assert github.classify(raw, curl, {}) is None
    assert curl.calls == []


def test_ci_email_resolves_pr_via_commit_lookup() -> None:
    raw = _raw(
        sender="Gabe <notifications@github.com>",
        subject="[imbue-ai/mngr-internal] PR run failed: CI - Do a thing (ee55091)",
        rfc_message_id="<imbue-ai/mngr-internal/check-suites/CS_xyz/1@github.com>",
        list_id="imbue-ai/mngr-internal <mngr-internal.imbue-ai.github.com>",
        github_reason="ci_activity",
    )
    curl = FakeCurl({"/commits/ee55091/pulls": [{"number": 222}]})
    ref = github.classify(raw, curl, {})
    assert ref is not None and ref.key == "imbue-ai/mngr-internal#222"


def test_ci_lookup_is_memoised_per_commit() -> None:
    raw = _raw(
        sender="Gabe <notifications@github.com>",
        subject="[o/r] PR run failed: CI - x (abc1234)",
        rfc_message_id="<o/r/check-suites/CS/1@github.com>",
        list_id="o/r <r.o.github.com>",
        github_reason="ci_activity",
    )
    curl = FakeCurl({"/commits/abc1234/pulls": [{"number": 5}]})
    cache: dict[str, int | None] = {}
    github.classify(raw, curl, cache)
    github.classify(raw, curl, cache)
    commit_calls = [c for c in curl.calls if any("/commits/abc1234/pulls" in a for a in c)]
    assert len(commit_calls) == 1  # second classify hit the cache


def test_ci_email_with_no_matching_pr_is_left_ungrouped() -> None:
    raw = _raw(
        sender="Gabe <notifications@github.com>",
        subject="[o/r] Run failed: CI - branch-push (deadbee)",
        rfc_message_id="<o/r/check-suites/CS/1@github.com>",
        list_id="o/r <r.o.github.com>",
        github_reason="ci_activity",
    )
    curl = FakeCurl({"/commits/deadbee/pulls": []})  # commit belongs to no PR
    assert github.classify(raw, curl, {}) is None


def test_fetch_pr_meta_collapses_merged_state() -> None:
    curl = FakeCurl({"/pulls/206": {"title": "The title", "state": "closed", "merged": True}})
    ref = github.pr_ref_from_headers(
        _raw(sender="x <notifications@github.com>", rfc_message_id="<o/r/pull/206@github.com>")
    )
    assert ref is not None
    meta = github.fetch_pr_meta(ref, curl)
    assert meta is not None
    assert meta.title == "The title"
    assert meta.state == "merged"


def test_fetch_pr_meta_open_and_closed() -> None:
    ref = github.pr_ref_from_headers(
        _raw(sender="x <notifications@github.com>", rfc_message_id="<o/r/pull/1@github.com>")
    )
    assert ref is not None
    open_meta = github.fetch_pr_meta(ref, FakeCurl({"/pulls/1": {"title": "t", "state": "open", "merged": False}}))
    closed_meta = github.fetch_pr_meta(ref, FakeCurl({"/pulls/1": {"title": "t", "state": "closed", "merged": False}}))
    assert open_meta is not None and open_meta.state == "open"
    assert closed_meta is not None and closed_meta.state == "closed"


def test_title_from_subject_strips_decorations() -> None:
    assert github.title_from_subject("Re: [imbue-ai/mngr-internal] Fix the bug (PR #206)") == "Fix the bug"
    assert github.title_from_subject("[o/r] PR run failed: CI - Do a thing (ee55091)") == "Do a thing"


def test_describe_update_labels_each_event_kind() -> None:
    def desc(**kw):
        return github.describe_update(_raw(sender="a <notifications@github.com>", **kw))

    ci = desc(subject="[o/r] PR run failed: CI - x (ee55091)", github_reason="ci_activity",
              rfc_message_id="<o/r/check-suites/CS/1@github.com>")
    assert ci[0] == "CI failed" and ci[1] is True and ci[2] == "ee55091"

    review = desc(rfc_message_id="<o/r/pull/3/review/9@github.com>", snippet="looks good to me")
    assert review[0] == "reviewed"

    push = desc(rfc_message_id="<o/r/pull/3/before/AA/after/BB@github.com>", github_reason="push")
    assert push[0] == "pushed commits"

    comment = desc(rfc_message_id="<o/r/pull/3/c77@github.com>", github_reason="comment",
                   snippet="joshalbrecht left a comment (o/r#3) actual words here")
    assert comment[0] == "commented"
    assert comment[2] == "actual words here"  # boilerplate stripped


def test_quote_from_snippet_strips_boilerplate_and_footer() -> None:
    # A real GitHub comment snippet: "<user> left a comment (repo#N) <text>",
    # sometimes trailed by the "Reply to this email..." footer.
    q = github._quote_from_snippet(
        "octocat left a comment (o/r#3) Can we avoid the extra API call?\n\n"
        "Reply to this email directly or view it on GitHub."
    )
    assert q == "Can we avoid the extra API call?"
    # Review verbs are stripped the same way.
    assert github._quote_from_snippet("dev approved these changes Ship it!") == "Ship it!"
    assert (
        github._quote_from_snippet("dev requested changes on this pull request Needs a test.")
        == "Needs a test."
    )
    # A pure-boilerplate footer with no human words collapses to empty (no quote).
    assert github._quote_from_snippet("You can view, comment on, or merge this online") == ""


def test_quote_from_snippet_truncates_long_text() -> None:
    q = github._quote_from_snippet("octocat left a comment (o/r#3) " + "word " * 100)
    assert q.endswith("…")
    assert len(q) <= github._MAX_QUOTE + 1  # +1 for the ellipsis


def test_build_update_carries_ids_and_html() -> None:
    raw = _raw(
        message_id="gm1",
        sender="Reviewer <notifications@github.com>",
        rfc_message_id="<o/r/pull/3/review/9@github.com>",
        html="<p>hi</p>",
    )
    update = github.build_update(raw)
    assert update.message_id == "gm1"
    assert update.body_html == "<p>hi</p>"
    assert update.gmail_url.endswith("gm1")


def test_parse_message_captures_github_headers() -> None:
    raw = _raw(
        rfc_message_id="<o/r/pull/3@github.com>",
        references="<o/r/pull/3@github.com>",
        in_reply_to="<o/r/pull/3@github.com>",
        list_id="o/r <r.o.github.com>",
        github_reason="comment",
    )
    assert raw.rfc_message_id == "<o/r/pull/3@github.com>"
    assert "in-reply-to" not in raw.rfc_references  # header names not leaked
    assert raw.rfc_references.count("<o/r/pull/3@github.com>") == 2  # references + in-reply-to
    assert raw.list_id == "o/r <r.o.github.com>"
    assert raw.github_reason == "comment"


def test_fake_curl_returns_valid_json_for_lists() -> None:
    # Guards the test double: classify relies on a JSON array coming back.
    curl = FakeCurl({"/commits/x/pulls": [{"number": 1}]})
    assert json.loads(curl(["https://api.github.com/repos/o/r/commits/x/pulls"])) == [{"number": 1}]
