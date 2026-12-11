from datetime import date

from daily_digest.layout import build_layout
from daily_digest.models import ActionDetail, Category, EventItem, RecruitingDetail
from daily_digest.testing import (
    build_digest,
    build_digest_email,
    build_pr_card,
    build_pr_update,
)

TODAY = date(2026, 12, 6)


def _sections(digest, hidden=None):
    return {s.key: s for s in build_layout(digest, hidden, TODAY).sections}


def _all_ids(layout) -> list[str]:
    ids = []
    for s in layout.sections:
        for u in s.units + s.pr_units + [u for g in s.groups for u in g.units]:
            ids.extend(u.message_ids)
    return ids


def test_every_email_and_pr_lands_in_exactly_one_unit() -> None:
    emails = [
        build_digest_email(message_id="n", category=Category.NEEDS_YOU),
        build_digest_email(message_id="w", category=Category.WORK),
        build_digest_email(message_id="r", category=Category.READING),
        build_digest_email(message_id="e", category=Category.EVENTS),
        build_digest_email(message_id="c", category=Category.RECEIPT),
        build_digest_email(message_id="o", category=Category.OTHER, group="Travel & bookings"),
        build_digest_email(message_id="j", category=Category.JOB_OUTREACH),
        build_digest_email(message_id="p", category=Category.PROMOTION, group="Sales & shopping"),
    ]
    prs = [build_pr_card(key="o/r#1", updates=[build_pr_update(message_id="g1", actor="Reviewer", reason="reviewed")])]
    layout = build_layout(build_digest(emails, prs), None, TODAY)
    ids = _all_ids(layout)
    assert sorted(ids) == sorted(["n", "w", "r", "e", "c", "o", "j", "p", "g1"])
    assert layout.total == 9
    assert [s.key for s in layout.sections] == [
        "needs_you", "work", "reading", "events", "receipts", "notices", "recruiting", "promotions",
    ]


def test_needs_you_is_generous_but_skips_sales_and_recruiter_to_dos() -> None:
    todo = ActionDetail(action_required="Restart the database", urgency="medium")
    emails = [
        build_digest_email(message_id="work-todo", category=Category.WORK, action=todo),
        build_digest_email(message_id="personal", category=Category.PERSONAL),
        build_digest_email(message_id="promo-todo", category=Category.PROMOTION, action=todo),
        build_digest_email(message_id="recruiter-todo", category=Category.JOB_OUTREACH, action=todo),
    ]
    needs = _sections(build_digest(emails))["needs_you"]
    assert [u.key for u in needs.units] == ["work-todo", "personal"]  # a to-do ranks above a plain note
    assert all(u.default == "keep" for u in needs.units)


def test_repeats_from_one_sender_fold_into_one_line() -> None:
    emails = [
        build_digest_email(message_id=f"u{i}", category=Category.RECEIPT, sender_email="uber@uber.com",
                           merge_key="uber-trip", line=f"ride {i}", date_sort=float(i))
        for i in range(3)
    ] + [
        # Same merge key from a different sender stays separate.
        build_digest_email(message_id="lyft", category=Category.RECEIPT, sender_email="lyft@lyft.com", merge_key="uber-trip"),
    ]
    receipts = _sections(build_digest(emails))["receipts"]
    assert len(receipts.units) == 2
    fold = receipts.units[0]
    assert fold.message_ids == ["u2", "u1", "u0"]  # newest first
    assert fold.default == "receipts" and fold.offers_receipts
    assert receipts.count == 4


def test_bot_only_prs_fold_and_active_prs_get_their_own_line() -> None:
    bot = [build_pr_update(message_id=f"b{n}", actor="linear-code[bot]", reason="commented") for n in range(2)]
    prs = [
        build_pr_card(key="o/r#1", number=1, updates=[bot[0]]),
        build_pr_card(key="o/r#2", number=2, updates=[bot[1]]),
        build_pr_card(key="o/r#3", number=3, state="merged", updates=[build_pr_update(message_id="m", actor="Josh", reason="merged")]),
        build_pr_card(key="o/r#4", number=4, needs_you=True, updates=[build_pr_update(message_id="ci", actor="CI", reason="CI failed")]),
    ]
    work = _sections(build_digest([], prs))["work"]
    assert [u.key for u in work.pr_units] == ["o/r#4", "o/r#3"]  # needs-you first
    assert len(work.units) == 1 and work.units[0].message_ids == ["b0", "b1"]
    assert work.units[0].title == "2 pull requests"


def test_events_from_every_email_are_deduplicated_and_grouped_by_day() -> None:
    show = EventItem(name="Paper Club!", date="2026-12-07", time="7:00 PM", url="https://x.co/1")
    emails = [
        build_digest_email(message_id="lu", category=Category.EVENTS, sender_name="Luma", events=[
            show,
            EventItem(name="Breakfast", date="2026-12-07", time="8:00 AM", url="https://x.co/2"),
            EventItem(name="Last week", date="2026-12-01", url="https://x.co/3"),
            EventItem(name="Market", date="", when="Now - December 20", url="https://x.co/4"),
            EventItem(name="Gala", date="2026-12-20", url="https://x.co/5"),
        ]),
        # The same event in a newsletter elsewhere appears once.
        build_digest_email(message_id="nl", category=Category.READING, events=[show.model_copy(update={"name": "Paper club"})]),
    ]
    events = _sections(build_digest(emails))["events"]
    labels = [(d.label, d.open, [r.event.name for r in d.rows]) for d in events.days]
    assert labels == [
        ("Tomorrow", True, ["Breakfast", "Paper Club!"]),  # sorted by time; past events dropped
        ("Sun Dec 20", False, ["Gala"]),
        ("Date not given", False, ["Market"]),
    ]
    assert events.event_count == 4
    # Only the event-listing email is triaged here; the newsletter stays under Reading.
    assert [u.key for g in events.groups for u in g.units] == ["lu"]


def test_reading_groups_issues_by_newsletter_and_notices_by_named_group() -> None:
    emails = [
        build_digest_email(message_id="g1", category=Category.READING, sender_name="Ground News", date_sort=2.0),
        build_digest_email(message_id="g2", category=Category.READING, sender_name="Ground News", date_sort=1.0),
        build_digest_email(message_id="t", category=Category.READING, sender_name="TLDR", date_sort=3.0),
        build_digest_email(message_id="bill", category=Category.OTHER, group="Bills & statements"),
        build_digest_email(message_id="login", category=Category.OTHER, group="Security & sign-ins"),
        build_digest_email(message_id="odd", category=Category.OTHER, group=""),
    ]
    s = _sections(build_digest(emails))
    assert [(g.name, [u.key for u in g.units]) for g in s["reading"].groups] == [("TLDR", ["t"]), ("Ground News", ["g1", "g2"])]
    assert [g.name for g in s["notices"].groups] == ["Security & sign-ins", "Bills & statements", "Everything else"]


def test_recruiting_and_promotions_read_as_one_line_each() -> None:
    emails = [
        build_digest_email(message_id="r", category=Category.JOB_OUTREACH, sender_name="Clare",
                           recruiting=RecruitingDetail(company="Valkai", role="Engineer", followup=True)),
        build_digest_email(message_id="p1", category=Category.PROMOTION, sender_email="b@barrys.com", sender_name="Barry's",
                           subject="Sale ends", group="Sales & shopping", date_sort=2.0),
        build_digest_email(message_id="p2", category=Category.PROMOTION, sender_email="b@barrys.com", sender_name="Barry's",
                           subject="Best prices", group="Sales & shopping", date_sort=1.0),
    ]
    s = _sections(build_digest(emails))
    rec = s["recruiting"].units[0]
    assert (rec.title, rec.line) == ("Valkai", "Engineer - follow-up")
    promo = s["promotions"].groups[0].units
    assert len(promo) == 1 and promo[0].line == "Sale ends / Best prices" and promo[0].message_ids == ["p1", "p2"]


def test_hidden_senders_leave_the_sections() -> None:
    emails = [
        build_digest_email(message_id="a", category=Category.PROMOTION, sender_email="Spam@X.com"),
        build_digest_email(message_id="b", category=Category.PROMOTION, sender_email="ok@x.com"),
    ]
    layout = build_layout(build_digest(emails), {"spam@x.com"}, TODAY)
    assert _all_ids(layout) == ["b"]
    assert [u.key for u in layout.hidden] == ["a"]


def test_every_email_is_triaged_once_across_sections_folds_and_hidden_senders() -> None:
    """The whole digest -- folds, bot-only PRs, hidden senders -- maps one-to-one onto units."""
    emails = [
        build_digest_email(message_id=f"alert{i}", category=Category.WORK, sender_email="ops@modal.com", merge_key="modal-failure")
        for i in range(3)
    ] + [
        build_digest_email(message_id="todo", category=Category.OTHER, action=ActionDetail(action_required="Pay")),
        build_digest_email(message_id="promo1", category=Category.PROMOTION, sender_email="shop@x.com", group="Sales & shopping"),
        build_digest_email(message_id="promo2", category=Category.PROMOTION, sender_email="SHOP@x.com", group="Sales & shopping"),
        build_digest_email(message_id="hid1", category=Category.READING, sender_email="Noisy@News.com"),
        build_digest_email(message_id="hid2", category=Category.NEEDS_YOU, sender_email="noisy@news.com"),
        build_digest_email(message_id="ev", category=Category.EVENTS, events=[EventItem(name="Gone", date="2026-11-01")]),
        build_digest_email(message_id="rec", category=Category.RECEIPT, receipt=None),
    ]
    prs = [
        build_pr_card(key="o/r#1", number=1, updates=[build_pr_update(message_id="bot1", actor="ci[bot]", reason="commented")]),
        build_pr_card(key="o/r#2", number=2, updates=[build_pr_update(message_id="human", actor="Ada", reason="commented")]),
    ]
    layout = build_layout(build_digest(emails, prs), {"noisy@news.com"}, TODAY)
    shown = _all_ids(layout)
    hidden = [i for u in layout.hidden for i in u.message_ids]
    every = [de.raw.message_id for de in emails] + ["bot1", "human"]
    assert sorted(shown + hidden) == sorted(every)  # nothing dropped, nothing twice
    assert sorted(hidden) == ["hid1", "hid2"]
    assert layout.total == len(every) - 2
    # Unit keys are unique, since the page addresses lines by them.
    keys = [u.key for s in layout.sections for u in s.units + s.pr_units + [u for g in s.groups for u in g.units]]
    assert len(keys) == len(set(keys))


def test_a_pr_counts_as_bot_only_only_when_every_update_is_a_bot_comment() -> None:
    def card(n: int, *updates, needs_you: bool = False):
        return build_pr_card(key=f"o/r#{n}", number=n, needs_you=needs_you, updates=list(updates))

    prs = [
        card(1, build_pr_update(message_id="a", actor="Linear-Code[Bot] ", reason="commented")),
        card(2, build_pr_update(message_id="b", actor="x[bot]", reason="commented"),
             build_pr_update(message_id="c", actor="Ada", reason="commented")),
        card(3, build_pr_update(message_id="d", actor="x[bot]", reason="reviewed")),
        card(4, build_pr_update(message_id="e", actor="x[bot]", reason="commented"), needs_you=True),
        card(5),  # no notifications at all: nothing to call bot-only
    ]
    work = _sections(build_digest([], prs))["work"]
    assert work.units[0].message_ids == ["a"]
    assert sorted(u.key for u in work.pr_units) == ["o/r#2", "o/r#3", "o/r#4", "o/r#5"]
    assert work.units[0].title == "1 pull request"


def test_events_section_stands_on_its_events_alone_and_leaves_when_all_are_past() -> None:
    upcoming = build_digest_email(message_id="n", category=Category.READING,
                                  events=[EventItem(name="Talk", date="2026-12-06", time="6:00 PM")])
    s = _sections(build_digest([upcoming]))
    assert s["events"].count == 0 and [d.label for d in s["events"].days] == ["Today"]
    past = build_digest_email(message_id="p", category=Category.READING, events=[EventItem(name="Old", date="2026-12-05")])
    assert "events" not in _sections(build_digest([past]))


def test_event_days_open_through_two_days_out_and_order_untimed_last() -> None:
    evs = [
        EventItem(name="Late", date="2026-12-08", when="Tue Dec 8"),
        EventItem(name="Noon", date="2026-12-08", time="12:00 PM"),
        EventItem(name="Midnight", date="2026-12-08", time="12:30 AM"),
        EventItem(name="Far", date="2026-12-09", time="9:00 AM"),
    ]
    events = _sections(build_digest([build_digest_email(message_id="x", category=Category.EVENTS, events=evs)]))["events"]
    assert [(d.label, d.open, [r.event.name for r in d.rows]) for d in events.days] == [
        ("Tue Dec 8", True, ["Midnight", "Noon", "Late"]),
        ("Wed Dec 9", False, ["Far"]),
    ]
