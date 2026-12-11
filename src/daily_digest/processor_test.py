import pytest

from daily_digest.models import PROCESSED_VERSION, Category, RawEmail
from daily_digest.processor import (
    ProcessingError,
    _strip_fences,
    process_email,
    process_inbox,
    summarize_pull_request,
)
from daily_digest.testing import fake_complete

_EMAIL_JSON = """{
  "category": "reading",
  "summary": "A weekly roundup.",
  "primary_url": "https://x.co/web",
  "primary_action_label": "Read on web",
  "unsubscribe_url": "",
  "action": null,
  "receipt": null,
  "events": [{"name": "Meetup", "when": "Wed", "location": "SF", "description": "", "url": "https://x.co/e"}],
  "articles": [{"title": "A", "description": "", "url": "https://x.co/a"}]
}"""


def _raw(subject: str = "Hi") -> RawEmail:
    return RawEmail(
        message_id="m1", thread_id="t1", subject=subject, sender_name="S",
        sender_email="s@x.co", date_display="9:00 AM", date_sort=1.0,
        snippet="", body_text="body", body_html="<p>body</p>",
    )


def test_strip_fences_removes_code_fence() -> None:
    assert _strip_fences('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert _strip_fences('{"a": 1}') == '{"a": 1}'


def test_process_email_parses_facets() -> None:
    processed, cost = process_email(_raw(), complete=fake_complete(_EMAIL_JSON, cost=0.002))
    assert processed.category == Category.READING
    assert processed.primary_action_label == "Read on web"
    assert len(processed.events) == 1 and processed.events[0].url == "https://x.co/e"
    assert len(processed.articles) == 1
    assert processed.article_in_body is False  # absent in JSON -> defaults False
    assert cost == 0.002


def test_process_email_reads_article_in_body_flag() -> None:
    # A newsletter that prints its essay inline sets article_in_body true.
    inline = '{"category": "reading", "summary": "An essay.", "article_in_body": true}'
    processed, _ = process_email(_raw(), complete=fake_complete(inline))
    assert processed.article_in_body is True


def test_process_email_coerces_non_bool_article_in_body() -> None:
    # A non-boolean value for the flag is coerced rather than dropping the email.
    messy = '{"category": "reading", "summary": "ok", "article_in_body": "yes"}'
    processed, _ = process_email(_raw(), complete=fake_complete(messy))
    assert processed.article_in_body is True


def test_process_email_raises_on_invalid_json() -> None:
    # Truncated / non-JSON output can't be salvaged -> the email is dropped.
    with pytest.raises(ProcessingError):
        process_email(_raw(), complete=fake_complete('{"category": "reading", "summary": "cut o'))


def test_process_email_salvages_schema_mismatch() -> None:
    # Valid JSON but a bad shape: out-of-set category, an event with no name, an
    # article with no title, an action with no action_required. The email should
    # still come through with the good parts kept and the bad parts dropped.
    messy = (
        '{"category": "banana", "summary": "ok",'
        ' "events": [{"name": "Good", "url": "https://x.co/e"}, {"when": "Fri"}],'
        ' "articles": [{"title": "A", "url": "https://x.co/a"}, {"url": "https://x.co/b"}],'
        ' "action": {"deadline": "Fri"}}'
    )
    processed, _ = process_email(_raw(), complete=fake_complete(messy))
    assert processed.category == Category.OTHER  # unknown category coerced
    assert [e.name for e in processed.events] == ["Good"]  # nameless event dropped
    assert [a.title for a in processed.articles] == ["A"]  # titleless article dropped
    assert processed.action is None  # action without action_required nulled


def test_process_inbox_skips_failures_and_sums_cost() -> None:
    raws = [_raw("good1"), _raw("bad"), _raw("good2")]

    def complete(model: str, system: str, user: str, max_tokens: int) -> tuple[str, float]:
        # The middle email returns unparseable output and must be dropped.
        return ("garbage", 0.0) if "bad" in user else (_EMAIL_JSON, 0.003)

    results, cost = process_inbox(raws, complete=complete)
    assert len(results) == 2
    assert cost == pytest.approx(0.006)


def test_process_inbox_reports_progress() -> None:
    seen: list[tuple[int, int]] = []
    process_inbox([_raw(), _raw()], on_progress=lambda d, t: seen.append((d, t)), complete=fake_complete(_EMAIL_JSON))
    assert seen[-1] == (2, 2)


_PR_JSON = '{"headline": "CI failing", "summary": "Two runs failed; fix CI.", "needs_you": true}'


def test_summarize_pull_request_parses() -> None:
    summary, cost = summarize_pull_request("ctx", complete=fake_complete(_PR_JSON, cost=0.003))
    assert summary.headline == "CI failing"
    assert summary.summary == "Two runs failed; fix CI."
    assert summary.needs_you is True
    assert cost == 0.003


def test_summarize_pull_request_tolerates_fenced_json() -> None:
    summary, _ = summarize_pull_request("ctx", complete=fake_complete(f"```json\n{_PR_JSON}\n```"))
    assert summary.headline == "CI failing"


def test_summarize_pull_request_raises_on_garbage() -> None:
    with pytest.raises(ProcessingError):
        summarize_pull_request("ctx", complete=fake_complete("not json at all"))


_SECTIONED_JSON = """{
  "category": "receipt",
  "summary": "Your ride receipt.",
  "line": "$23.10 - ride to SoMa",
  "group": 7,
  "merge_key": "uber-trip",
  "primary_url": "https://x.co/receipt",
  "primary_action_label": "View receipt",
  "links": [
    {"label": "Rate or tip", "url": "https://x.co/rate"},
    {"label": "Same as primary", "url": "https://x.co/receipt"},
    {"label": "No address", "url": "javascript:void(0)"},
    {"url": "https://x.co/unlabeled"}
  ],
  "recruiting": "not an object",
  "events": [
    {"name": "Show", "when": "Wed Dec 9 at 6:00 PM", "url": "https://x.co/s", "date": "ignored"},
    {"name": "Fair", "when": "Now - December 20", "url": "https://x.co/f"}
  ],
  "articles": []
}"""


def test_process_email_reads_the_compact_line_fields() -> None:
    raw = _raw().model_copy(update={"date_sort": 1796500000.0})  # early Dec 2026
    processed, _ = process_email(raw, complete=fake_complete(_SECTIONED_JSON))
    assert processed.line == "$23.10 - ride to SoMa"
    assert processed.group == ""  # a non-string group is dropped, not fatal
    assert processed.merge_key == "uber-trip"
    # Only labeled, real links that are not the main link become buttons.
    assert [(l.label, l.url) for l in processed.links] == [("Rate or tip", "https://x.co/rate")]
    assert processed.recruiting is None
    # Event dates are worked out from "when", never taken from the model.
    assert [(e.date, e.time) for e in processed.events] == [("2026-12-09", "6:00 PM"), ("", "")]
    assert processed.version == PROCESSED_VERSION


def test_process_email_keeps_every_action_link() -> None:
    # No fixed cap: an email with many real action links shows them all.
    links = ",".join(f'{{"label": "Action {n}", "url": "https://x.co/{n}"}}' for n in range(7))
    text = '{"category": "needs_you", "summary": "s", "links": [' + links + "]}"
    processed, _ = process_email(_raw(), complete=fake_complete(text))
    assert [l.label for l in processed.links] == [f"Action {n}" for n in range(7)]


def test_process_email_salvages_a_loosely_shaped_recruiting_read() -> None:
    # Wrong types inside "recruiting" keep the email and its fields, not drop it.
    text = (
        '{"category": "job_outreach", "summary": "s",'
        ' "recruiting": {"company": " Valkai ", "role": null, "followup": "yes", "extra": 1}}'
    )
    processed, _ = process_email(_raw(), complete=fake_complete(text))
    assert processed.recruiting is not None
    assert processed.recruiting.model_dump() == {"company": "Valkai", "role": "", "followup": True}
