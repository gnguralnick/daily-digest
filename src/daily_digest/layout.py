"""Arrange a digest into the sections the page shows, top to bottom.

Every unread email lands in exactly one *triage unit* -- the thing that carries
a destination (Keep / Archive / Receipts / Trash) and is filed by Finalize all.
A unit is usually one email; repeats of the same notice from one sender
(``merge_key``), one promotion sender's mail, and the pull requests that only
carry a bot comment are folded into one unit so they take one line. Nothing is
dropped: every folded email is still listed when its line is opened.

Sections, in order: Needs you (full cards), Work, Reading (by newsletter),
Events (one dated list across every email, plus the emails they came from),
Receipts, Notices (named groups), Recruiting, Promotions (one line per sender).
"""

import re
from collections import OrderedDict
from datetime import date, datetime, timedelta

from pydantic import BaseModel, Field

from daily_digest.models import (
    Category,
    Digest,
    DigestEmail,
    EventItem,
    PullRequestCard,
)

# Fixed sub-group order within Notices and Promotions; unknown groups follow.
NOTICE_GROUPS = [
    "Security & sign-ins",
    "Travel & bookings",
    "Bills & statements",
    "Accounts & services",
    "Confirmations & follow-ups",
    "Social notifications",
]
PROMO_GROUPS = ["Sales & shopping", "Venues & entertainment", "Political & causes"]
_OTHER_GROUP = "Everything else"

# Event days within this many days of today start expanded; later ones collapsed.
_OPEN_DAYS = 2


class Unit(BaseModel):
    """One triage unit: one or more emails sharing a destination and a line."""

    key: str  # stable DOM id: the message id, or a synthetic id for a fold
    emails: list[DigestEmail]
    default: str = "archive"  # the destination pre-selected
    title: str = ""  # bold lead (sender, company, PR title)
    line: str = ""  # the one-line gist
    prs: list[PullRequestCard] = Field(default_factory=list)  # PRs folded into this unit

    @property
    def message_ids(self) -> list[str]:
        ids = [de.raw.message_id for de in self.emails]
        for pr in self.prs:
            ids.extend(pr.message_ids)
        return ids

    @property
    def sender_email(self) -> str:
        return self.emails[0].raw.sender_email.lower() if self.emails else ""

    @property
    def offers_receipts(self) -> bool:
        return any(de.processed.receipt or de.processed.category == Category.RECEIPT for de in self.emails)


class Group(BaseModel):
    """A named run of units inside a section (a Notices sub-group, a newsletter)."""

    name: str
    units: list[Unit]


class EventRow(BaseModel):
    event: EventItem
    source: str  # sender name of the email it came from
    message_id: str


class EventDay(BaseModel):
    label: str  # "Today", "Tomorrow", "Wed Dec 9", or "Date not given"
    open: bool
    rows: list[EventRow]


class Section(BaseModel):
    key: str
    title: str
    note: str = ""
    units: list[Unit] = Field(default_factory=list)  # ungrouped units
    groups: list[Group] = Field(default_factory=list)
    pr_units: list[Unit] = Field(default_factory=list)  # Work: one unit per PR with real activity
    days: list[EventDay] = Field(default_factory=list)  # Events only

    @property
    def event_count(self) -> int:
        return sum(len(d.rows) for d in self.days)

    @property
    def count(self) -> int:
        """Emails in the section (what the reader triages), not lines."""
        units = self.units + self.pr_units + [u for g in self.groups for u in g.units]
        return sum(len(u.message_ids) for u in units)


class Layout(BaseModel):
    sections: list[Section]
    hidden: list[Unit]  # mail from hidden senders, one unit per email

    @property
    def total(self) -> int:
        return sum(s.count for s in self.sections)


_NOT_TASKS = {Category.PROMOTION, Category.JOB_OUTREACH, Category.READING, Category.EVENTS}


def is_needs_you(de: DigestEmail) -> bool:
    """Needs-you is generous on purpose: an action item is never folded away."""
    p = de.processed
    if p.category in (Category.NEEDS_YOU, Category.PERSONAL):
        return True
    # Any to-do counts, except the "act now" of sales pitches, recruiters, and
    # newsletters -- those have their own sections and are not the reader's tasks.
    return p.action is not None and p.category not in _NOT_TASKS


def _section_of(de: DigestEmail) -> str:
    if is_needs_you(de):
        return "needs_you"
    return {
        Category.WORK: "work",
        Category.READING: "reading",
        Category.EVENTS: "events",
        Category.RECEIPT: "receipts",
        Category.PROMOTION: "promotions",
        Category.JOB_OUTREACH: "recruiting",
    }.get(de.processed.category, "notices")


def _line(de: DigestEmail) -> str:
    return de.processed.line or de.processed.summary or de.raw.subject


def _single(de: DigestEmail, default: str = "archive", title: str | None = None) -> Unit:
    return Unit(
        key=de.raw.message_id,
        emails=[de],
        default=default,
        title=de.raw.sender_name if title is None else title,
        line=_line(de),
    )


def _merged(emails: list[DigestEmail], default: str = "archive") -> list[Unit]:
    """One unit per email, except repeats (same sender + merge_key) fold into one."""
    folds: OrderedDict[str, list[DigestEmail]] = OrderedDict()
    for de in emails:
        mk = de.processed.merge_key
        key = f"{de.raw.sender_email.lower()}|{mk}" if mk else f"_{de.raw.message_id}"
        folds.setdefault(key, []).append(de)
    units = []
    for members in folds.values():
        if len(members) == 1:
            units.append(_single(members[0], default))
            continue
        units.append(
            Unit(
                key="fold-" + members[0].raw.message_id,
                emails=members,
                default=default,
                title=members[0].raw.sender_name,
                line=f"{len(members)} like this: {_line(members[0])}",
            )
        )
    return units


def _newest_first(emails: list[DigestEmail]) -> list[DigestEmail]:
    return sorted(emails, key=lambda de: -de.raw.date_sort)


def _grouped(emails: list[DigestEmail], order: list[str], build) -> list[Group]:
    by: dict[str, list[DigestEmail]] = {}
    for de in emails:
        by.setdefault(de.processed.group or _OTHER_GROUP, []).append(de)
    names = [g for g in order if g in by] + sorted(g for g in by if g not in order)
    return [Group(name=g, units=build(by[g])) for g in names]


def _is_bot_only(pr: PullRequestCard) -> bool:
    """A PR whose every notification is a bot's comment: nothing a human did yet."""
    return bool(pr.updates) and not pr.needs_you and all(
        u.reason == "commented" and u.actor.strip().lower().endswith("[bot]") for u in pr.updates
    )


_PR_STATE_RANK = {"open": 0, "unknown": 1, "closed": 2, "merged": 3}


def _work(prs: list[PullRequestCard], emails: list[DigestEmail]) -> Section:
    active = [pr for pr in prs if not _is_bot_only(pr)]
    active.sort(key=lambda pr: (not pr.needs_you, _PR_STATE_RANK.get(pr.state, 1), -pr.latest_sort))
    pr_units = [Unit(key=pr.key, emails=[], prs=[pr], title=pr.title, line=pr.headline) for pr in active]
    units = []
    bots = [pr for pr in prs if _is_bot_only(pr)]
    if bots:
        units.append(
            Unit(
                key="fold-bot-prs",
                emails=[],
                prs=bots,
                title=f"{len(bots)} pull request{'s' if len(bots) != 1 else ''}",
                line="with only a bot comment, no review yet",
            )
        )
    units.extend(_merged(_newest_first(emails)))
    return Section(key="work", title="Work", pr_units=pr_units, units=units)


def _reading(emails: list[DigestEmail]) -> Section:
    by_sender: OrderedDict[str, list[DigestEmail]] = OrderedDict()
    for de in _newest_first(emails):
        by_sender.setdefault(de.raw.sender_name or de.raw.sender_email, []).append(de)
    groups = [Group(name=name, units=[_single(de, title=de.raw.subject) for de in issues]) for name, issues in by_sender.items()]
    n_articles = sum(len(de.processed.articles) for de in emails)
    note = f"{n_articles} article{'s' if n_articles != 1 else ''}" if n_articles else ""
    return Section(key="reading", title="Reading", groups=groups, note=note)


_TIME = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([AaPp])\.?[Mm]")


def _minutes(t: str) -> int:
    m = _TIME.search(t or "")
    if not m:
        return 24 * 60  # untimed events sort after timed ones that day
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
    return hour * 60 + int(m.group(2) or 0)


def _day_label(day: date, today: date) -> str:
    if day == today:
        return "Today"
    if day == today + timedelta(days=1):
        return "Tomorrow"
    return day.strftime("%a %b %-d")


def _event_key(ev: EventItem) -> str:
    return re.sub(r"[^a-z0-9]", "", ev.name.lower()) + "|" + ev.date


def _events(all_emails: list[DigestEmail], event_emails: list[DigestEmail], today: date) -> Section:
    """Every event from every email (any section), deduplicated, by day."""
    seen: set[str] = set()
    by_day: dict[str, list[EventRow]] = {}
    for de in _newest_first(all_emails):
        for ev in de.processed.events:
            k = _event_key(ev)
            if k in seen:
                continue
            seen.add(k)
            by_day.setdefault(ev.date, []).append(EventRow(event=ev, source=de.raw.sender_name, message_id=de.raw.message_id))
    days = []
    for d in sorted(by_day, key=lambda d: d or "9999"):
        rows = sorted(by_day[d], key=lambda r: _minutes(r.event.time or r.event.when))
        if d:
            day = date.fromisoformat(d)
            if day < today:
                continue  # already happened
            days.append(EventDay(label=_day_label(day, today), open=day <= today + timedelta(days=_OPEN_DAYS), rows=rows))
        else:
            days.append(EventDay(label="Date not given", open=False, rows=rows))
    n = sum(len(d.rows) for d in days)
    sources = [_single(de, title=de.raw.sender_name) for de in _newest_first(event_emails)]
    return Section(
        key="events",
        title="Events",
        days=days,
        groups=[Group(name="The emails these came from", units=sources)] if sources else [],
        note=f"{n} event{'s' if n != 1 else ''} from every email, by day" if n else "",
    )


def _promotions(emails: list[DigestEmail]) -> Section:
    def per_sender(members: list[DigestEmail]) -> list[Unit]:
        by: OrderedDict[str, list[DigestEmail]] = OrderedDict()
        for de in _newest_first(members):
            by.setdefault(de.raw.sender_email.lower(), []).append(de)
        units = []
        for mail in by.values():
            if len(mail) == 1:
                units.append(_single(mail[0], title=mail[0].raw.sender_name))
                units[-1].line = mail[0].raw.subject.strip()
            else:
                units.append(
                    Unit(
                        key="fold-" + mail[0].raw.message_id,
                        emails=mail,
                        title=mail[0].raw.sender_name,
                        line=" / ".join(de.raw.subject.strip() for de in mail),
                    )
                )
        return units

    return Section(key="promotions", title="Promotions", groups=_grouped(emails, PROMO_GROUPS, per_sender))


def _recruiting(emails: list[DigestEmail]) -> Section:
    units = []
    for de in _newest_first(emails):
        rec = de.processed.recruiting
        unit = _single(de, title=(rec.company if rec and rec.company else de.raw.sender_name))
        if rec and rec.role:
            unit.line = rec.role + (" - follow-up" if rec.followup else "")
        units.append(unit)
    return Section(key="recruiting", title="Recruiting", units=units)


def _needs_you(emails: list[DigestEmail]) -> Section:
    urgency = {"high": 0, "medium": 1, "low": 2}

    def rank(de: DigestEmail) -> tuple:
        a = de.processed.action
        return (urgency.get(a.urgency.lower(), 3) if a else 3, -de.raw.date_sort)

    return Section(
        key="needs_you",
        title="Needs you",
        units=[_single(de, default="keep") for de in sorted(emails, key=rank)],
    )


def build_layout(digest: Digest, hidden_addresses: set[str] | None = None, today: date | None = None) -> Layout:
    """Sort every email and PR in ``digest`` into the page's sections."""
    today = today or datetime.now().date()
    hidden_set = hidden_addresses or set()
    hidden = [de for de in digest.emails if de.raw.sender_email.lower() in hidden_set]
    shown = [de for de in digest.emails if de.raw.sender_email.lower() not in hidden_set]

    by: dict[str, list[DigestEmail]] = {}
    for de in shown:
        by.setdefault(_section_of(de), []).append(de)

    sections = [
        _needs_you(by.get("needs_you", [])),
        _work(digest.pull_requests, by.get("work", [])),
        _reading(by.get("reading", [])),
        _events(shown, by.get("events", []), today),
        Section(key="receipts", title="Receipts", units=_merged(_newest_first(by.get("receipts", [])), default="receipts")),
        Section(key="notices", title="Notices", groups=_grouped(_newest_first(by.get("notices", [])), NOTICE_GROUPS, _merged)),
        _recruiting(by.get("recruiting", [])),
        _promotions(by.get("promotions", [])),
    ]
    return Layout(
        sections=[s for s in sections if s.count or s.days],
        hidden=[_single(de) for de in _newest_first(hidden)],
    )
