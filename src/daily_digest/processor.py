"""LLM processing: read each email into structured facets.

Uses ``litellm`` (the keyed path -- ``ANTHROPIC_API_KEY`` is set) pointed at the
workspace LLM proxy. Each email is classified and summarized independently, so
the per-email calls run concurrently on a thread pool (litellm's ``completion``
is synchronous).
"""

import concurrent.futures
import json
from collections.abc import Callable
from datetime import datetime

from litellm import completion, completion_cost
from litellm.exceptions import (
    APIConnectionError,
    APIError,
    InternalServerError,
    NotFoundError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
)
from litellm.types.utils import Choices, ModelResponse
from loguru import logger
from pydantic import ValidationError

# LLM calls can fail transiently (rate limits, proxy hiccups, timeouts). A single
# email failing must never sink the whole digest, so per-email work catches these
# plus our own ProcessingError and simply drops the offending email.
_LLM_ERRORS = (
    APIConnectionError,
    APIError,
    InternalServerError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
)

from daily_digest import event_dates
from daily_digest.ai_credentials import read_workspace_ai_credentials
from daily_digest.models import (
    PROCESSED_VERSION,
    Category,
    DigestEmail,
    ProcessedEmail,
    PullRequestSummary,
    RawEmail,
)

DEFAULT_MODEL = "claude-haiku-5-5"

# Progress callback: (completed, total) -> None. Lets the caller report status.
ProgressFn = Callable[[int, int], None]

# The LLM seam: (model, system, user, max_tokens) -> (text, cost_usd). Production
# uses the litellm-backed ``_complete``; tests inject a fake so no network runs.
CompleteFn = Callable[[str, str, str, int], tuple[str, float]]


class ProcessingError(RuntimeError):
    """An LLM call or its parsing failed."""


_EMAIL_SCHEMA = """{
  "category": "needs_you" | "personal" | "work" | "reading" | "events" | "receipt" | "promotion" | "job_outreach" | "other",
  "summary": "1-3 sentence summary of what matters to the reader",
  "line": "one plain line, at most 90 characters: the single most useful fact",
  "group": "a sub-group label from the fixed lists below, or empty",
  "merge_key": "short key shared by repeats of the same kind of notice from this sender, or empty",
  "primary_url": "the single most relevant link to click (empty if none)",
  "primary_action_label": "a 1-3 word label for that link, e.g. Open document, Track package, Read on web (empty if no primary_url)",
  "article_in_body": true | false,
  "unsubscribe_url": "unsubscribe link if present (empty otherwise)",
  "links": [{"label": "1-3 word button label", "url": "string"}],
  "recruiting": null | {"company": "the hiring company", "role": "the role", "followup": true | false},
  "action": null | {"action_required": "what to do", "deadline": "free text or empty", "urgency": "high|medium|low"},
  "receipt": null | {"vendor": "string", "amount": "e.g. $19.96", "items": "brief description"},
  "events": [{"name": "string", "when": "e.g. Wed Jul 22 at 6:30 PM", "location": "venue or Online", "description": "string", "url": "string"}],
  "articles": [{"title": "string", "description": "string", "url": "string"}]
}"""

_EMAIL_SYSTEM = f"""You read one email and return a structured summary of it.

Choose exactly one `category` -- this is the email's primary nature, used only to order it:
- `needs_you`: the reader must do something (reply, sign, pay, confirm, attend). Only when action is genuinely required, not mere notifications.
- `personal`: a real person writing personally (friend, family, colleague).
- `work`: developer and work-tool notifications -- CI and scheduled-job failures, cloud/database/infra alerts and maintenance notices, issue-tracker updates (Linear, Jira), code-host mail -- unless the reader must act, which makes it `needs_you`.
- `reading`: newsletters, digests, articles, essays -- things to read.
- `events`: mail whose main content is a listing of events -- event roundups (Luma, DICE, Eddie's List), venue and ticketing newsletters listing upcoming shows.
- `receipt`: orders, payments, shipping, transaction records.
- `promotion`: marketing, deals, sales, offers.
- `job_outreach`: a recruiter, sourcer, or hiring contact pitching a job opportunity, interview, or role -- cold or warm outreach about the reader's employment. Choose this over `promotion`/`needs_you` whenever the email's main purpose is to interest the reader in a job.
- `other`: automated notifications, confirmations, alerts that need no action.
A LinkedIn connection request is `other` unless it is clearly a recruiter pitching a job (then `job_outreach`). Fundraising from political organizations is `promotion`.

Then extract EVERY facet the email contains, independent of category. One email can have several:
- `action`: if the reader must do something, what it is, any deadline, and urgency.
- `receipt`: if it records a purchase/payment, the vendor, amount, and items.
- `events`: every event mentioned (invitations, or events listed in a newsletter). One entry each. When a newsletter carries a calendar or listing (often terse one-liners like "10/29 - Name, Venue"), include EVERY listed event, not a selection of highlights -- a 60-event listing yields 60 entries. Every event MUST have a real URL copied from the email -- never invent one; drop events with no link.
- `articles`: for newsletters/roundups, the real articles linked. Every article MUST have a real URL copied from the email -- never invent one; drop articles with no link. Do NOT include subscribe links, the publication's own homepage, "view in browser", or social links.

Then set the fields that place the email in a compact list:
- `line`: one plain line, at most 90 characters, the single most useful fact. Do not start with the sender's name (it is shown beside the line). For a receipt: "amount - what" (e.g. "$23.10 - ride from Mission to SoMa"). For job outreach: "role - stage" (e.g. "Founding engineer - third follow-up"). Otherwise the gist (e.g. "Bill ready; autopay of $51.30 on Dec 29").
- `group`: for `other`, exactly one of "Security & sign-ins", "Travel & bookings", "Bills & statements", "Accounts & services", "Confirmations & follow-ups", "Social notifications". For `promotion`, exactly one of "Sales & shopping", "Venues & entertainment", "Political & causes". Empty for every other category.
- `merge_key`: when this email is one of a repeating kind of notice from its sender (a ride receipt, a bike-return confirmation, a scheduled-job failure alert, a bank transfer alert), a short stable key naming that kind, e.g. "uber-trip", "bike-return", "modal-failure", "zelle-alert". Emails with the same sender and merge_key are shown as one line. Empty for one-off mail, newsletters, and anything personal or needing action.
- `links`: EVERY link in the email that the reader might act on or want to open, besides `primary_url`, each with a short button label -- e.g. "Reschedule", "Contact support", "View invoice", "RSVP", "Prepay bags", "Track package". Include all of them; do not pick a few. Leave out only boilerplate: account settings or "manage your account", email preferences, unsubscribe, privacy/terms/legal, "view in browser", help-center home, social media, app-store badges, the sender's homepage or logo link, and generic shop/browse links in marketing mail. Do not repeat `primary_url`, and do not repeat links already listed under `articles` or `events`. Copy URLs exactly.
- `recruiting`: for `job_outreach` only, the hiring company (not the agency), the role, and `followup` true when it is a nudge or reply in a thread that already started. Null otherwise.
These compact fields never replace the lists: `events` and `articles` must still be complete. Never shorten either list to save space.

Also set `article_in_body`:
- `article_in_body`: true when the email's OWN body is a full article or essay printed inline -- something the reader would sit and read in full right here, not a roundup of links to pieces hosted elsewhere. This is the newsletter that publishes its lead essay in the email itself. It is false for a short notification that merely links out to an article, for a roundup/digest of several linked articles, and for non-reading mail. When true, the email itself is the thing to read, so the reader can save it even if there is no external article link.

Rules:
- Copy URLs exactly from the email. Strip tracking query params (utm_*, mc_*, fbclid, gclid, etc.). NEVER invent a URL.
- Keep the summary concise and useful to the reader.
- Leave `action`/`receipt` null and `events`/`articles` empty when they don't apply.

Respond with ONLY a single JSON object (no prose, no code fence) matching:
{_EMAIL_SCHEMA}"""


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
    if text.endswith("```"):
        text = text.rsplit("```", 1)[0]
    return text.strip()


def _complete(model: str, system: str, user: str, max_tokens: int) -> tuple[str, float]:
    """Run one completion, returning (text, cost_usd)."""
    # Resolve credentials at call time (not import time): a supervised service
    # inherits a frozen supervisord env that carries neither ANTHROPIC_API_KEY nor
    # ANTHROPIC_BASE_URL, so litellm would otherwise find no key. The resolver reads
    # the data/.secrets/anthropic.env snapshot first, then Claude settings, then the
    # env -- and picking it up per call lets a re-snapshot take effect without a
    # service restart. litellm is picky about a trailing slash on the base URL.
    creds = read_workspace_ai_credentials()
    response = completion(
        model=f"anthropic/{model}",
        api_key=creds.api_key,
        api_base=(creds.base_url or "").rstrip("/") or None,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        max_tokens=max_tokens,
    )
    # Not a streaming call, so the result is a ModelResponse with message choices.
    assert isinstance(response, ModelResponse)
    choice = response.choices[0]
    assert isinstance(choice, Choices)
    text = choice.message.content or ""
    cost = 0.0
    try:
        cost = completion_cost(completion_response=response) or 0.0
    except (NotFoundError, KeyError, TypeError, ValueError) as e:
        logger.debug("Could not price completion for {}: {}", model, e)
    return text, cost


def _build_user_content(raw: RawEmail) -> str:
    # A full date, not just the display string: event dates resolve against it.
    sent = datetime.fromtimestamp(raw.date_sort).strftime("%A %Y-%m-%d %H:%M") if raw.date_sort else raw.date_display
    return (
        f"Subject: {raw.subject}\n"
        f"From: {raw.sender_name} <{raw.sender_email}>\n"
        f"Date: {sent}\n\n"
        f"{raw.body_text}"
    )


_VALID_CATEGORIES = {c.value for c in Category}


def _coerce_processed(data: dict, sent: datetime | None = None) -> ProcessedEmail:
    """Salvage a valid ProcessedEmail from a loosely-shaped LLM object.

    The model occasionally returns JSON that parses but doesn't fit the schema --
    an out-of-set category, an event missing its name, an action with no
    action_required. Rather than drop the whole email, drop just the offending
    pieces and keep the rest (summary, valid facets), so the email still shows.
    """
    out = dict(data)

    if out.get("category") not in _VALID_CATEGORIES:
        out["category"] = Category.OTHER.value
    if not isinstance(out.get("summary"), str):
        out["summary"] = ""
    for key in ("primary_url", "primary_action_label", "unsubscribe_url"):
        if not isinstance(out.get(key), str):
            out[key] = ""
    out["article_in_body"] = bool(out.get("article_in_body"))

    # Events need a name; articles need a title -- drop entries that lack them.
    out["events"] = [
        e for e in (out.get("events") or [])
        if isinstance(e, dict) and str(e.get("name") or "").strip()
    ]
    out["articles"] = [
        a for a in (out.get("articles") or [])
        if isinstance(a, dict) and str(a.get("title") or "").strip()
    ]

    for key in ("line", "group", "merge_key"):
        if not isinstance(out.get(key), str):
            out[key] = ""
    out["links"] = [
        {"label": str(link["label"]).strip(), "url": str(link["url"]).strip()}
        for link in (out.get("links") or [])
        if isinstance(link, dict) and str(link.get("label") or "").strip() and str(link.get("url") or "").startswith("http")
        and str(link.get("url")).strip() != out.get("primary_url")
    ]
    for ev in out["events"]:
        ev["date"], ev["time"] = event_dates.parse_when(str(ev.get("when") or ""), sent)
    recruiting = out.get("recruiting")
    out["recruiting"] = (
        {
            "company": str(recruiting.get("company") or "").strip(),
            "role": str(recruiting.get("role") or "").strip(),
            "followup": bool(recruiting.get("followup")),
        }
        if isinstance(recruiting, dict)
        else None
    )
    out["version"] = PROCESSED_VERSION

    action = out.get("action")
    if not (isinstance(action, dict) and str(action.get("action_required") or "").strip()):
        out["action"] = None
    if not isinstance(out.get("receipt"), dict):
        out["receipt"] = None

    return ProcessedEmail.model_validate(out)


# Room for a newsletter listing dozens of events, each with its own link; a cap
# too low truncates the JSON mid-list.
_EMAIL_MAX_TOKENS = 32_000


def process_email(
    raw: RawEmail, model: str = DEFAULT_MODEL, complete: CompleteFn = _complete
) -> tuple[ProcessedEmail, float]:
    """Classify and summarize one email into structured facets.

    A larger max_tokens keeps big event/article newsletters from truncating into
    invalid JSON; ``_coerce_processed`` salvages schema mismatches.
    """
    text, cost = complete(model, _EMAIL_SYSTEM, _build_user_content(raw), _EMAIL_MAX_TOKENS)
    cleaned = _strip_fences(text)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise ProcessingError(f"Could not parse LLM JSON for {raw.subject!r}: {e}") from e
    try:
        sent = datetime.fromtimestamp(raw.date_sort) if raw.date_sort else None
        processed = _coerce_processed(data, sent)
    except (ValidationError, ValueError) as e:
        raise ProcessingError(f"Could not build ProcessedEmail for {raw.subject!r}: {e}") from e
    return processed, cost


_PR_SCHEMA = """{
  "headline": "one short line (<= 12 words) stating the PR's current status, e.g. 'Changes requested; CI still failing'",
  "summary": "1-3 sentences on what happened across the thread and what, if anything, is left to do",
  "needs_you": true | false
}"""

_PR_SYSTEM = f"""You read every notification email for ONE GitHub pull request and summarize its current state for the PR's author.

You are given the PR title, repo, its current lifecycle state (open/merged/closed), whether CI is failing, and the notification emails in time order (oldest first). Produce a single status for the whole PR -- not a per-email list.

- `headline`: the current status in one short line. Reflect the latest state (merged, changes requested, CI failing, awaiting review, etc.).
- `summary`: 1-3 sentences. What happened and what the author should do next (reply to a review, fix CI, nothing if merged). Be concrete; name reviewers if relevant.
- `needs_you`: true if the author must act (CI failing on an open PR, a review requesting changes, a direct question/mention). false for merged/closed PRs or purely informational activity.

Respond with ONLY a single JSON object (no prose, no code fence) matching:
{_PR_SCHEMA}"""


def summarize_pull_request(
    context: str, model: str = DEFAULT_MODEL, complete: CompleteFn = _complete
) -> tuple[PullRequestSummary, float]:
    """Summarize a whole PR thread into a status line + needs-you flag.

    ``context`` is the pre-built prompt body (PR facts + the thread's emails in
    order). Raises ProcessingError on an unparseable/invalid response so the
    caller can fall back to a mechanically-derived card rather than dropping it.
    """
    text, cost = complete(model, _PR_SYSTEM, context, 1200)
    cleaned = _strip_fences(text)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise ProcessingError(f"Could not parse PR summary JSON: {e}") from e
    if not isinstance(data, dict):
        raise ProcessingError(f"PR summary was not a JSON object: {cleaned[:120]!r}")
    try:
        summary = PullRequestSummary.model_validate(
            {
                "headline": str(data.get("headline") or ""),
                "summary": str(data.get("summary") or ""),
                "needs_you": bool(data.get("needs_you")),
            }
        )
    except (ValidationError, ValueError) as e:
        raise ProcessingError(f"Could not build PullRequestSummary: {e}") from e
    return summary, cost


def process_inbox(
    raws: list[RawEmail],
    model: str = DEFAULT_MODEL,
    max_workers: int = 8,
    on_progress: ProgressFn | None = None,
    complete: CompleteFn = _complete,
) -> tuple[list[DigestEmail], float]:
    """Process every email concurrently. Skips (with a warning) any that fail."""
    results: list[DigestEmail] = []
    total_cost = 0.0
    completed = 0
    total = len(raws)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(process_email, raw, model, complete): raw for raw in raws}
        for future in concurrent.futures.as_completed(futures):
            raw = futures[future]
            completed += 1
            try:
                processed, cost = future.result()
            except (ProcessingError, *_LLM_ERRORS) as e:
                # A single email failing (parse error, transient LLM error) must
                # not abort the whole digest; log and drop just that one.
                logger.warning("Skipping email {!r}: {}", raw.subject, e)
                if on_progress is not None:
                    on_progress(completed, total)
                continue
            total_cost += cost
            results.append(DigestEmail(raw=raw, processed=processed))
            if on_progress is not None:
                on_progress(completed, total)

    return results, total_cost
