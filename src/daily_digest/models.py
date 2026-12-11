"""Data models for the daily digest.

The pipeline has three stages, each with its own model:

- ``RawEmail`` -- an unread message as fetched from Gmail (headers, plain-text
  body for the LLM, and the original HTML for "view original").
- ``ProcessedEmail`` -- the LLM's structured read of one email. It carries a
  single primary ``category`` (used only to order and filter cards) plus every
  *facet* the email contains -- an action, a receipt, events, articles -- so a
  single email renders as one card showing all of its own content together.
- ``DigestEmail`` / ``Digest`` -- the raw email joined to its processed read,
  and the whole assembled digest (an ordered list of cards).
"""

from enum import Enum

from pydantic import BaseModel, Field


class Category(str, Enum):
    """The primary nature of an email -- used only to order and filter cards.

    Facets (events, articles, actions, receipts) are extracted independently of
    this, so an email in any category can still surface an event or an article.
    """

    NEEDS_YOU = "needs_you"  # requires the reader to do something
    PERSONAL = "personal"  # a real person writing personally
    READING = "reading"  # newsletters, articles, essays -- things to read
    RECEIPT = "receipt"  # orders, payments, transaction records
    PROMOTION = "promotion"  # marketing, deals, offers
    JOB_OUTREACH = "job_outreach"  # recruiter/hiring outreach pitching a job
    WORK = "work"  # developer and work-tool notifications (CI, infra alerts, issue trackers)
    EVENTS = "events"  # mail whose main content is a listing of events (venue/roundup newsletters)
    OTHER = "other"  # notifications, confirmations, automated alerts


class ActionDetail(BaseModel):
    """What the reader needs to do, for an email that requires action."""

    action_required: str
    deadline: str = ""  # free-form, e.g. "by Friday" or "2026-03-01"
    urgency: str = ""  # "high", "medium", or "low"


class ReceiptDetail(BaseModel):
    """Transaction details extracted from a receipt or order email."""

    vendor: str = ""
    amount: str = ""  # e.g. "$63.18"
    items: str = ""  # brief description of what was purchased


class EventItem(BaseModel):
    """A single event mentioned anywhere in an email."""

    name: str
    when: str = ""  # e.g. "Wed Jul 22 at 6:30 PM"
    location: str = ""  # venue or "Online"
    description: str = ""
    url: str = ""
    date: str = ""  # ISO "YYYY-MM-DD" when the email pins one down, else "" (ongoing / unknown)
    time: str = ""  # start time, e.g. "7:30 PM", else ""


class ArticleItem(BaseModel):
    """A single linked article or content item (from a newsletter or roundup)."""

    title: str
    description: str = ""
    url: str = ""


class LinkItem(BaseModel):
    """A link the reader may want to act on, shown as a button (e.g. "Pay bill")."""

    label: str
    url: str


class RecruitingDetail(BaseModel):
    """Who is hiring and for what, for recruiter outreach."""

    company: str = ""
    role: str = ""
    followup: bool = False  # a nudge or reply in a thread that already started


# Bumped whenever the LLM read gains fields the layout depends on, so cached reads
# made by an older prompt are re-processed rather than shown half-empty.
PROCESSED_VERSION = 3


class ProcessedEmail(BaseModel):
    """The LLM's structured read of one email: a category plus every facet."""

    category: Category
    summary: str  # 1-3 sentences, what matters to the reader
    primary_url: str = ""  # the single most relevant link (view doc, track order, read on web)
    primary_action_label: str = ""  # plain label for that link, e.g. "Track package"
    # True when the email's own body IS the article to read (an essay/newsletter
    # printed in full inline), not merely a pointer to one hosted elsewhere. Such
    # mail often has no canonical article link at all, so "Read later" saves the
    # email's own HTML as the article rather than a (frequently just-the-homepage)
    # URL. See ``SavedItem.content_html`` and the reading-room importer.
    article_in_body: bool = False
    unsubscribe_url: str = ""
    action: ActionDetail | None = None
    receipt: ReceiptDetail | None = None
    events: list[EventItem] = Field(default_factory=list)
    articles: list[ArticleItem] = Field(default_factory=list)
    # The fields below drive the sectioned layout (see ``layout.py``).
    line: str = ""  # one plain line: the single most useful fact, for compact rows
    group: str = ""  # sub-group within a section, e.g. "Travel & bookings" (see processor)
    merge_key: str = ""  # repeats of the same kind of notice from one sender share it
    links: list[LinkItem] = Field(default_factory=list)  # action links beyond primary_url
    recruiting: RecruitingDetail | None = None
    version: int = 0  # PROCESSED_VERSION of the prompt that produced this read


class PullRequestSummary(BaseModel):
    """The LLM's read of a whole PR thread: a status line and whether it needs you."""

    headline: str = ""  # one-line current status
    summary: str = ""  # 1-3 sentences across the thread
    needs_you: bool = False


class RawEmail(BaseModel):
    """An unread email as fetched from Gmail."""

    account: str = ""  # which inbox this came from (email address); "" = the single default account
    message_id: str
    thread_id: str
    subject: str
    sender_name: str
    sender_email: str
    reply_to: str = ""  # the Reply-To header, if any -- where a reply goes instead of the sender
    date_display: str  # human-friendly, e.g. "7:52 AM" or "Jul 16, 4:02 PM"
    date_sort: float  # unix timestamp for ordering (0.0 if unparseable)
    snippet: str
    body_text: str  # markdown-ish plain text, fed to the LLM
    body_html: str  # original HTML, shown in "view original"
    unsubscribe_url: str = ""  # parsed from the List-Unsubscribe header, if any
    # The List-Unsubscribe header as sent: it marks mailing-list mail even when it
    # offers only a mailto: (so ``unsubscribe_url`` stays empty).
    list_unsubscribe: str = ""
    gmail_url: str = ""  # deep link to open the message in Gmail
    # Raw headers used to recognise and group GitHub notification mail (empty for
    # ordinary mail). The RFC Message-ID/References of a PR notification embed
    # ``owner/repo/pull/NUMBER``; List-ID and X-GitHub-Reason label the repo and
    # the kind of activity. See ``github.py``.
    rfc_message_id: str = ""
    rfc_references: str = ""  # References + In-Reply-To, joined
    list_id: str = ""
    github_reason: str = ""  # X-GitHub-Reason, e.g. "comment", "ci_activity", "review_requested"


class PullRequestRef(BaseModel):
    """Identity of a GitHub pull request a notification email belongs to."""

    owner: str
    repo: str
    number: int

    @property
    def key(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"


class PullRequestUpdate(BaseModel):
    """One notification email folded into a PR card -- a single timeline entry.

    Keeps the raw per-email facts (who, when, which Gmail message) so the card
    can list the activity and still link back to each original email.
    """

    account: str = ""  # which inbox this notification landed in, so triage routes to the right account
    message_id: str  # the Gmail id -- triage and "view original" key back to it
    actor: str  # sender display name
    when: str  # date_display
    when_sort: float  # unix timestamp for ordering
    reason: str  # human label: "commented", "reviewed", "pushed commits", "CI failed", "merged"...
    negative: bool = False  # red styling: CI failed, changes requested, closed-unmerged
    detail: str = ""  # short extra, e.g. the failing commit sha
    gmail_url: str = ""
    body_html: str = ""  # original HTML, served by "view original" (not rendered on the card)


class PullRequestCard(BaseModel):
    """Every notification email for one pull request, collapsed into one card."""

    key: str  # owner/repo#number -- the card's stable id
    owner: str
    repo: str
    number: int
    title: str
    url: str  # the PR on GitHub
    state: str  # "open" | "merged" | "closed" | "unknown"
    ci_failing: bool = False
    needs_you: bool = False
    headline: str = ""  # one-line current status
    summary: str = ""  # 1-3 sentences across the whole thread
    updates: list["PullRequestUpdate"] = Field(default_factory=list)  # chronological
    latest_sort: float = 0.0  # newest update's timestamp, for ordering

    @property
    def message_ids(self) -> list[str]:
        return [u.message_id for u in self.updates]


class EmailSender(BaseModel):
    """Who sent the email an item was saved from, and how to get back to it.

    Kept so a reader can follow up with a person who shared an article directly
    (``is_newsletter`` False) and skip the bulk senders (newsletters, alerts).
    """

    name: str = ""
    email: str = ""
    subject: str = ""
    message_id: str = ""
    account: str = ""  # which inbox it landed in
    gmail_url: str = ""  # deep link to the original message
    date_display: str = ""
    # True for mailing-list mail (a List-ID or List-Unsubscribe header): nobody to
    # reply to about the article.
    is_newsletter: bool = False


class SavedItem(BaseModel):
    """One thing saved for later -- an article ("Read later") or an event.

    Both kinds live in the same persistent store (keyed by kind+url) and outlive
    any single digest, accumulating across daily runs until the reader opens or
    removes them. ``kind`` separates the two lists; ``subtitle`` carries an
    event's time/place (unused for articles).
    """

    url: str
    title: str
    source: str = ""  # where it came from, e.g. the newsletter name
    kind: str = "article"  # "article" or "event"
    subtitle: str = ""  # for events: "when · location"
    # For an article whose full text lives inside the email itself (no canonical
    # web page), the email's own HTML -- so a reader (reading-room) renders the
    # email body as the article instead of fetching ``url`` (which for this case
    # is only a back-reference, the Gmail deep link). Empty for ordinary items.
    content_html: str = ""
    # The email it was saved from, when known -- so a reader can show who shared
    # it and link back to the message. None for items saved before this existed.
    sender: EmailSender | None = None
    added_at: str  # ISO timestamp, for ordering
    added_day: str  # display string, e.g. "Saturday, July 18"


class HiddenSender(BaseModel):
    """A sender the reader chose to hide: their mail collapses into a "Hidden senders" group.

    Keyed by the lower-cased address, persisted across digests until unhidden.
    """

    email: str
    name: str = ""
    hidden_at: str  # ISO timestamp


class DigestEmail(BaseModel):
    """A raw email joined to the LLM's read of it."""

    raw: RawEmail
    processed: ProcessedEmail


class Digest(BaseModel):
    """The complete assembled digest, ready to render."""

    generated_at: str  # display string
    total_unread: int  # total unread in the inbox
    processed_count: int  # how many were actually processed this run
    model: str
    cost_usd: float
    pull_requests: list[PullRequestCard] = Field(default_factory=list)  # one card per PR, shown first
    emails: list[DigestEmail] = Field(default_factory=list)  # ordered for display
