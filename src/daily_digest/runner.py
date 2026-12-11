"""Daily Digest: an AI-read, triageable digest of your unread Gmail.

A single-user Flask service served at ``/service/daily-digest/``. It reads your
unread inbox through ``latchkey`` (no token ever in this process), has Claude
classify and summarize each message into per-email facets (an event, some
articles, an action, a receipt -- all shown together on one card), and lets you
triage the whole inbox in one pass, applying your keep/archive/trash decisions
back to Gmail. A background loop re-reads the inbox on a schedule so the digest
keeps itself in sync with Gmail (new unread mail added, handled mail dropped).

State conventions (``DATA_DIR`` / ``PORT`` overrides) are inherited from the
scaffold. The latest digest -- including each raw email's original HTML -- is
persisted under ``DATA_DIR`` so the "view original" affordance never needs a
refetch (the preserve-and-surface principle).
"""

import concurrent.futures
import json
import os
import threading
from pathlib import Path

from app_manifest.registry import SHELL_APP_CONTRACT_PATH, SHELL_CONTEXT_MENU_PATH
from flask import Flask, Response, request, send_file
from loguru import logger
from werkzeug.serving import run_simple

from daily_digest import (
    github,
    gmail,
    hidden_senders,
    links,
    processor,
    reading_list,
    web_version,
)
from daily_digest.digest import render_digest, render_status
from daily_digest.generate import generate_digest
from daily_digest.gmail import Account, CurlFn, GmailError
from daily_digest.models import Digest, EmailSender, RawEmail
from daily_digest.processor import _LLM_ERRORS, CompleteFn, ProcessingError

DATA_DIR = Path(os.environ.get("DAILY_DIGEST_DATA_DIR", "data/.apps/daily-digest"))
PORT = int(os.environ.get("DAILY_DIGEST_PORT", "8084"))
HOST = os.environ.get("DAILY_DIGEST_HOST", "127.0.0.1")

# How many of the newest unread messages a single run processes. Default 0 means
# "no limit -- process every unread email"; a positive value caps a run (the
# front page still reports the true total unread count). The per-email cache
# (see cache.py) keeps re-runs cheap even with no limit.
_MAX_EMAILS_ENV = int(os.environ.get("DAILY_DIGEST_MAX_EMAILS", "0"))
MAX_EMAILS: int | None = _MAX_EMAILS_ENV if _MAX_EMAILS_ENV > 0 else None

# How often the background loop re-reads the inbox to keep an existing digest in
# sync with Gmail (picks up new unread mail, drops mail that has left the inbox).
# Default one hour; the per-email cache keeps a no-op refresh essentially free.
REFRESH_SECONDS = int(os.environ.get("DAILY_DIGEST_REFRESH_SECONDS", str(60 * 60)))

# The Gmail inboxes the digest reads from, as a comma-separated list of account
# email addresses (each must be connected in latchkey). When unset, the list in
# ``settings.json`` under DATA_DIR (``{"accounts": [...]}``) applies; with neither,
# the single default latchkey account -- the original single-inbox behaviour.
_ACCOUNTS_ENV = [e.strip() for e in os.environ.get("DAILY_DIGEST_ACCOUNTS", "").split(",") if e.strip()]
_SETTINGS_FILE_NAME = "settings.json"

_DIGEST_FILE = DATA_DIR / "digest.json"
# Message ids the reader has already dismissed from the current digest. Dismiss
# applies the Gmail change immediately, but the persisted digest still lists the
# email; without this record a page refresh would re-render every dismissed card.
# Cleared whenever a fresh digest is generated (a new digest is a clean slate).
_HANDLED_FILE = DATA_DIR / "handled.json"
_ASSETS = Path(__file__).parent / "assets"

app = Flask("daily_digest", static_folder=None)


@app.get("/_static/<basename>")
def shell_module(basename: str) -> Response:
    path = {
        "app_contract.js": SHELL_APP_CONTRACT_PATH,
        "context_menu.js": SHELL_CONTEXT_MENU_PATH,
    }.get(basename)
    if path is None or not path.is_file():
        return Response("Not found", status=404)
    return send_file(path.absolute(), mimetype="text/javascript")


def _settings_accounts() -> list[str]:
    """The inbox addresses listed in ``settings.json``; [] when it is absent or unreadable.

    Read on every call, so an edit takes effect at the next refresh without a restart.
    """
    path = DATA_DIR / _SETTINGS_FILE_NAME
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        logger.warning("Ignoring unreadable {}: {}", path, e)
        return []
    accounts = settings.get("accounts") if isinstance(settings, dict) else None
    if not isinstance(accounts, list):
        return []
    return [a.strip() for a in accounts if isinstance(a, str) and a.strip()]


def _account_emails() -> list[str]:
    """The configured inbox addresses; ``[""]`` (the default account) if none set.

    Precedence: app config (tests), the ``DAILY_DIGEST_ACCOUNTS`` env var, then
    ``settings.json`` under DATA_DIR.
    """
    configured = app.config.get("DAILY_DIGEST_ACCOUNTS") or _ACCOUNTS_ENV or _settings_accounts()
    return list(configured) if configured else [""]


def _account_curl(email: str) -> CurlFn:
    """The Gmail transport for one account.

    Injection precedence: a per-account factory (``DAILY_DIGEST_CURL_FOR_ACCOUNT``,
    ``email -> CurlFn``) if present, else a single account-agnostic fake
    (``DAILY_DIGEST_CURL``) that stands in for every account; otherwise each
    account gets a real latchkey transport bound to its own address (empty =
    latchkey's default account).
    """
    factory = app.config.get("DAILY_DIGEST_CURL_FOR_ACCOUNT")
    if factory is not None:
        return factory(email)
    override = app.config.get("DAILY_DIGEST_CURL")
    if override is not None:
        return override
    return gmail.make_curl(email or None)


def _accounts() -> list[Account]:
    """Every inbox the digest reads from, each with its bound Gmail transport."""
    return [Account(email=email, curl=_account_curl(email)) for email in _account_emails()]


def _curl_for_message(message_id: str) -> CurlFn:
    """The Gmail transport for the account a given message belongs to.

    Triage decisions target a message by id; the account that message came from is
    recorded when the digest is built, so the decision routes back to the right
    inbox. An unknown id falls back to the default account transport.
    """
    with state.lock:
        email = state.account_by_message.get(message_id, "")
    return _account_curl(email)


def _complete() -> CompleteFn:
    """The LLM completion, overridable via app config so tests inject a fake."""
    return app.config.get("DAILY_DIGEST_COMPLETE", processor._complete)


def _gh_curl():
    """The GitHub API transport, overridable via app config so tests inject a fake."""
    return app.config.get("DAILY_DIGEST_GH_CURL", github._curl)


def _resolve():
    """The saved-link resolver, overridable via app config so tests inject a fake."""
    return app.config.get("DAILY_DIGEST_RESOLVE", links.resolve_final_url)


def _fetch_page() -> web_version.FetchFn:
    """The web-page fetcher for confirming an essay's web version; tests inject a fake."""
    return app.config.get("DAILY_DIGEST_FETCH_PAGE", web_version.fetch_page)


class _State:
    """In-memory generation status plus the last rendered digest.

    A single lock guards the whole thing; generation runs on one background
    thread at a time, and reads (status polls, page loads) are cheap.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.status: dict = {"state": "idle", "stage": "", "done": 0, "total": 0, "error": ""}
        self.digest: Digest | None = _load_digest()
        # message id -> owning account, so triage routes each decision back to the
        # inbox its email came from. Rebuilt whenever a fresh digest is swapped in.
        self.account_by_message: dict[str, str] = _account_map(self.digest)
        self.handled: set[str] = _load_handled()
        # True while a fetch/process run is in flight (manual or the hourly
        # background refresh). Only one runs at a time; the other is skipped.
        self.generation_active: bool = False
        # Progress of the current/last "Finalize all" run. The finalize applies a
        # whole inbox on a background thread and the client polls this, so the
        # request that starts it returns immediately instead of riding one long
        # connection that an intermediary can time out. ``results`` accumulates
        # per-item outcomes as they land.
        self.finalize: dict = _idle_finalize()


def _idle_finalize() -> dict:
    return {"state": "idle", "total": 0, "done": 0, "ok": True, "results": []}


def _account_map(digest: Digest | None) -> dict[str, str]:
    """Map every message id in a digest to the account it came from.

    Covers both ordinary emails and the notification emails folded into PR cards,
    so any triaged id resolves to the right inbox.
    """
    if digest is None:
        return {}
    mapping: dict[str, str] = {de.raw.message_id: de.raw.account for de in digest.emails}
    for pr in digest.pull_requests:
        for update in pr.updates:
            mapping[update.message_id] = update.account
    return mapping


def _load_digest() -> Digest | None:
    if not _DIGEST_FILE.exists():
        return None
    try:
        return Digest.model_validate_json(_DIGEST_FILE.read_text())
    except (OSError, ValueError) as e:
        logger.warning("Could not load persisted digest: {}", e)
        return None


def _save_digest(digest: Digest) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _DIGEST_FILE.write_text(digest.model_dump_json())


def _load_handled() -> set[str]:
    if not _HANDLED_FILE.exists():
        return set()
    try:
        return set(json.loads(_HANDLED_FILE.read_text()))
    except (OSError, ValueError) as e:
        logger.warning("Could not load handled set: {}", e)
        return set()


def _save_handled(handled: set[str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Write-then-rename so a concurrent reader never sees a half-written file.
    tmp = _HANDLED_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(sorted(handled)))
    tmp.replace(_HANDLED_FILE)


state = _State()


def _generate(announce: bool) -> None:
    """Fetch, process, and swap in a fresh digest.

    ``announce`` drives the user-facing status. The manual "Generate"/"Regenerate"
    flow shows fetch/process progress on the landing page (announce=True); the
    hourly background refresh runs silently (announce=False), leaving the current
    digest on screen until the new one is ready to swap in.

    Runs on a background thread, so every expected failure must be caught here --
    an unhandled error would silently kill the thread and, when announcing, leave
    the status pinned on "generating" with no recovery. ``generation_active`` is
    always cleared so the next run (manual or scheduled) is not blocked.
    """
    def on_progress(stage: str, done: int, total: int) -> None:
        if not announce:
            return
        with state.lock:
            state.status.update({"state": "generating", "stage": stage, "done": done, "total": total})

    try:
        digest = generate_digest(
            _accounts(), max_emails=MAX_EMAILS, on_progress=on_progress,
            complete=_complete(), gh_curl=_gh_curl(), cache_dir=DATA_DIR,
        )
    except (GmailError, OSError, ProcessingError, *_LLM_ERRORS) as e:
        logger.error("Digest generation failed: {}", e)
        with state.lock:
            state.generation_active = False
            if announce:
                state.status = {"state": "error", "stage": "", "done": 0, "total": 0, "error": str(e)}
        return

    _save_digest(digest)
    with state.lock:
        state.digest = digest
        state.account_by_message = _account_map(digest)
        # Keep the reader's dismissals across a refresh, but only for mail still in
        # the inbox: an email dismissed as "keep" is still unread and must stay
        # hidden, while anything that left the inbox drops out of the handled set
        # too (its card is already gone from the fresh digest).
        current_ids = {de.raw.message_id for de in digest.emails}
        current_ids |= {mid for pr in digest.pull_requests for mid in pr.message_ids}
        state.handled &= current_ids
        _save_handled(state.handled)
        state.generation_active = False
        if announce:
            state.status = {"state": "ready", "stage": "", "done": 0, "total": 0, "error": ""}


def _refresh_once() -> None:
    """Run one silent background refresh, unless a generation is already active.

    Only refreshes once a digest exists: the very first digest stays user-initiated
    (so a fresh install shows its landing page rather than silently spending on an
    unrequested run), and from then on the digest keeps itself in sync with Gmail.
    """
    with state.lock:
        if state.generation_active or state.digest is None:
            return
        state.generation_active = True
    _generate(announce=False)


# Signals the background refresh loop to stop. Never set in production (the daemon
# thread dies with the process); tests set it so the loop exits promptly.
_stop_refresh = threading.Event()


def _auto_refresh_loop(interval_seconds: int) -> None:
    """Refresh the digest every ``interval_seconds`` until asked to stop.

    ``Event.wait`` blocks for the interval and returns ``True`` only when a stop
    is requested -- an interruptible wait with an explicit exit condition, not a
    busy poll or a blocking sleep.
    """
    while not _stop_refresh.wait(interval_seconds):
        _refresh_once()


@app.route("/")
def index() -> Response:
    with state.lock:
        digest = state.digest
        generating = state.status["state"] == "generating"
        handled = set(state.handled)
    if digest is not None and not generating:
        # Hide emails already dismissed from this digest so a refresh doesn't
        # resurrect their cards (dismiss persists via the handled set). A PR card
        # is dismissed only once every one of its folded emails has been handled.
        visible = [de for de in digest.emails if de.raw.message_id not in handled]
        visible_prs = [
            pr for pr in digest.pull_requests
            if not (pr.message_ids and all(mid in handled for mid in pr.message_ids))
        ]
        changed = len(visible) != len(digest.emails) or len(visible_prs) != len(digest.pull_requests)
        shown = digest.model_copy(update={"emails": visible, "pull_requests": visible_prs}) if changed else digest
        return Response(render_digest(shown, hidden_senders.addresses(DATA_DIR)), mimetype="text/html")
    unread = None
    if not generating:
        # Sum unread across every configured inbox; if every account fails, leave
        # the count off rather than break the landing page.
        total = 0
        any_ok = False
        for account in _accounts():
            try:
                total += gmail.count_unread(account.curl)
                any_ok = True
            except GmailError as e:
                logger.warning("Could not count unread for {!r}: {}", account.email, e)
        unread = total if any_ok else None
    return Response(render_status(generating, unread), mimetype="text/html")


@app.route("/api/generate", methods=["POST"])
def api_generate() -> Response:
    with state.lock:
        if state.generation_active:
            return Response(json.dumps({"ok": True, "already": True}), mimetype="application/json")
        state.generation_active = True
        state.status = {"state": "generating", "stage": "fetching", "done": 0, "total": 0, "error": ""}
    threading.Thread(target=_generate, args=(True,), name="digest-gen", daemon=True).start()
    return Response(json.dumps({"ok": True}), mimetype="application/json")


@app.route("/api/status")
def api_status() -> Response:
    with state.lock:
        return Response(json.dumps(state.status), mimetype="application/json")


@app.route("/api/handled")
def api_handled() -> Response:
    """Return the durable set of already-handled message ids.

    This is the source of truth the client reconciles against when a finalize
    response is lost in transit (the batch can take long enough that an
    intermediary drops the connection while the server runs to completion). By
    reading the handled set back the client can tell which cards actually landed
    rather than guessing from a failed request.
    """
    with state.lock:
        return Response(
            json.dumps({"handled": sorted(state.handled)}),
            mimetype="application/json",
        )


def _message_ids_of(body: dict) -> list[str]:
    """The message ids a triage request targets: a list (PR card) or one id."""
    ids = body.get("message_ids")
    if isinstance(ids, list):
        return [str(m) for m in ids if m]
    single = body.get("message_id", "")
    return [str(single)] if single else []


@app.route("/api/act", methods=["POST"])
def api_act() -> Response:
    """Apply a card's triage decision to Gmail, immediately (per-card dismiss).

    A card is one or more Gmail messages: an ordinary email is one, a PR card is
    every notification email folded into it. The same decision applies to each,
    and every message that lands is recorded in the durable handled set.
    """
    body = request.get_json(silent=True) or {}
    message_ids = _message_ids_of(body)
    decision = body.get("decision", "keep")
    if not message_ids:
        return Response(json.dumps({"ok": False, "error": "missing message_id"}), mimetype="application/json", status=400)
    errors: list[str] = []
    for message_id in message_ids:
        try:
            gmail.apply_decision(message_id, decision, _curl_for_message(message_id))
        except GmailError as e:
            logger.warning("Failed to apply {} to {}: {}", decision, message_id, e)
            errors.append(str(e))
            continue
        with state.lock:
            state.handled.add(message_id)
            _save_handled(state.handled)
    if errors:
        return Response(json.dumps({"ok": False, "error": errors[0]}), mimetype="application/json", status=502)
    return Response(json.dumps({"ok": True}), mimetype="application/json")


def _apply_one_item(item: dict) -> dict:
    """Apply one finalize item's decision to Gmail, returning its per-item result.

    Routes to the transport of the account the message came from.
    """
    message_id = (item or {}).get("message_id", "")
    decision = (item or {}).get("decision", "archive")
    if not message_id:
        return {"message_id": message_id, "ok": False, "error": "missing message_id"}
    try:
        gmail.apply_decision(message_id, decision, _curl_for_message(message_id))
        return {"message_id": message_id, "ok": True}
    except GmailError as e:
        logger.warning("Failed to apply {} to {}: {}", decision, message_id, e)
        return {"message_id": message_id, "ok": False, "error": str(e)}


def _run_finalize(items: list[dict]) -> None:
    """Apply a whole finalize batch on a background thread, reporting progress.

    Each item is applied independently on a bounded pool so one Gmail failure
    doesn't abort the rest, and every success is recorded in the durable handled
    set the moment it lands -- so a crash mid-run never loses what was already
    done, and the client's poll (and a plain page refresh) reflects real progress.
    """
    def apply(item: dict) -> None:
        result = _apply_one_item(item)
        with state.lock:
            state.finalize["done"] += 1
            state.finalize["results"].append(result)
            if result["ok"]:
                state.handled.add(result["message_id"])
                _save_handled(state.handled)

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(apply, items))
    finally:
        with state.lock:
            state.finalize["ok"] = all(r["ok"] for r in state.finalize["results"])
            state.finalize["state"] = "done"


@app.route("/api/act-all", methods=["POST"])
def api_act_all() -> Response:
    """Start applying every remaining email's chosen destination (Finalize all).

    Returns immediately after kicking off a background run; the client polls
    ``/api/act-all/status`` for progress and per-item outcomes. Applying a whole
    inbox takes long enough (each item is an independent latchkey request) that a
    single synchronous response would ride a connection past an intermediary's
    timeout even though the work completed -- so the long part runs off-request
    and only short status polls cross the wire.
    """
    body = request.get_json(silent=True) or {}
    items = body.get("items", [])
    with state.lock:
        if state.finalize["state"] == "running":
            # A run is already in flight (e.g. a double-submit or a reconnect);
            # don't start a second. The client attaches to it via the status poll.
            return Response(
                json.dumps({"ok": True, "already": True, "state": "running", "total": state.finalize["total"]}),
                mimetype="application/json",
            )
        state.finalize = {"state": "running", "total": len(items), "done": 0, "ok": True, "results": []}
    if not items:
        with state.lock:
            state.finalize["state"] = "done"
        return Response(json.dumps({"ok": True, "state": "done", "total": 0}), mimetype="application/json")
    threading.Thread(
        target=_run_finalize, args=(items,), name="digest-finalize", daemon=True
    ).start()
    return Response(json.dumps({"ok": True, "state": "running", "total": len(items)}), mimetype="application/json")


@app.route("/api/act-all/status")
def api_act_all_status() -> Response:
    """Report finalize progress: overall state, how many are done, and per-item outcomes."""
    with state.lock:
        f = state.finalize
        return Response(
            json.dumps({
                "state": f["state"],
                "total": f["total"],
                "done": f["done"],
                "ok": f["ok"],
                "results": list(f["results"]),
            }),
            mimetype="application/json",
        )


@app.route("/api/undo", methods=["POST"])
def api_undo() -> Response:
    """Reverse a just-applied triage decision, restoring the email to the inbox."""
    body = request.get_json(silent=True) or {}
    message_ids = _message_ids_of(body)
    decision = body.get("decision", "")
    if not message_ids:
        return Response(json.dumps({"ok": False, "error": "missing message_id"}), mimetype="application/json", status=400)
    errors: list[str] = []
    for message_id in message_ids:
        try:
            gmail.undo_decision(message_id, decision, _curl_for_message(message_id))
        except GmailError as e:
            logger.warning("Failed to undo {} on {}: {}", decision, message_id, e)
            errors.append(str(e))
            continue
        with state.lock:
            state.handled.discard(message_id)
            _save_handled(state.handled)
    if errors:
        return Response(json.dumps({"ok": False, "error": errors[0]}), mimetype="application/json", status=502)
    return Response(json.dumps({"ok": True}), mimetype="application/json")


@app.route("/api/reading-list")
def api_reading_list() -> Response:
    items = reading_list.load(DATA_DIR)
    return Response(
        json.dumps({"items": [i.model_dump() for i in items], "count": len(items)}),
        mimetype="application/json",
    )


def _email_body_html(message_id: str) -> str:
    """The stored original HTML for one message id, or "" if not in the digest."""
    with state.lock:
        digest = state.digest
    if digest is None:
        return ""
    for de in digest.emails:
        if de.raw.message_id == message_id:
            return de.raw.body_html
    return ""


def _email_sender(message_id: str) -> dict | None:
    """The sender record for one message id (see ``EmailSender``), or None if not in the digest."""
    raw = _raw_email(message_id)
    if raw is None:
        return None
    return EmailSender(
        name=raw.sender_name,
        email=raw.sender_email,
        subject=raw.subject,
        message_id=raw.message_id,
        account=raw.account,
        gmail_url=raw.gmail_url,
        date_display=raw.date_display,
        is_newsletter=bool(raw.list_id or raw.list_unsubscribe or raw.unsubscribe_url),
    ).model_dump()


@app.route("/api/reading-list/add", methods=["POST"])
def api_reading_list_add() -> Response:
    body = request.get_json(silent=True) or {}
    items = body.get("items", [])
    resolve = _resolve()
    for item in items:
        item = item or {}
        message_id = item.get("message_id", "")
        if message_id:
            # Remember which email it came from, so the reader can see who shared it
            # and get back to the message to follow up.
            item["sender"] = _email_sender(message_id)
        if message_id and item.get("self_article"):
            body_html = _email_body_html(message_id)
            # The emailed essay is usually also published on the web; save that page
            # when one is confirmed to carry the email's text, so the reader captures
            # it with its images. The sender record keeps the Gmail link either way.
            web_url = web_version.find_web_version(
                body_html,
                [web_version.substack_post_url(body_html), _primary_url(message_id)],
                _fetch_page(),
            )
            if web_url:
                item["url"] = web_url
            else:
                # No confirmed web version: the email itself is the article. Attach
                # its own HTML as the saved content so the reader renders the email
                # body, and keep the url as the given back-reference (the Gmail deep
                # link), unresolved -- resolving a Gmail link would only chase it
                # away from the message.
                item["content_html"] = body_html
        else:
            # Store the real destination, not the newsletter's click-tracking
            # wrapper, so the saved link opens reliably later (resolved once here).
            url = item.get("url")
            if url:
                item["url"] = resolve(url)
    count = reading_list.add(DATA_DIR, items)
    # The addresses as stored, so the page can un-save by the same key.
    urls = [(item or {}).get("url", "") for item in items]
    return Response(json.dumps({"count": count, "urls": urls}), mimetype="application/json")


@app.route("/api/reading-list/remove", methods=["POST"])
def api_reading_list_remove() -> Response:
    body = request.get_json(silent=True) or {}
    url = body.get("url", "")
    kind = body.get("kind")
    count = reading_list.remove(DATA_DIR, url, kind)
    return Response(json.dumps({"count": count}), mimetype="application/json")


@app.route("/api/reading-list/clear", methods=["POST"])
def api_reading_list_clear() -> Response:
    """Remove every saved item of one kind (the "Remove all" control).

    ``kind`` is required: each "Remove all" button clears only its own list, and
    omitting it would fall through to clearing every kind at once. Guarding here
    keeps a malformed request from wiping the other list too.
    """
    body = request.get_json(silent=True) or {}
    kind = body.get("kind")
    if not kind:
        return Response(json.dumps({"ok": False, "error": "missing kind"}), mimetype="application/json", status=400)
    count = reading_list.clear(DATA_DIR, kind)
    return Response(json.dumps({"count": count}), mimetype="application/json")


def _primary_url(message_id: str) -> str:
    """The email's main link as the model read it (e.g. "Read on web"), or ""."""
    with state.lock:
        digest = state.digest
    if digest is None:
        return ""
    return next((de.processed.primary_url for de in digest.emails if de.raw.message_id == message_id), "")


def _raw_email(message_id: str) -> RawEmail | None:
    """The stored raw email for one message id, or None if not in the digest."""
    with state.lock:
        digest = state.digest
    if digest is None:
        return None
    return next((de.raw for de in digest.emails if de.raw.message_id == message_id), None)


@app.route("/api/send", methods=["POST"])
def api_send() -> Response:
    """Send a reply to, or a forward of, one digest email from the inbox it landed in.

    The reader writes the text; the original is quoted beneath it (see
    ``gmail.build_outgoing``). A reply threads into the original conversation, a
    forward starts a new one. The email's triage state is untouched -- the card
    stays until the reader dismisses it.
    """
    body = request.get_json(silent=True) or {}
    message_id = str(body.get("message_id", ""))
    mode = body.get("mode", "")
    to = str(body.get("to", "")).strip()
    raw = _raw_email(message_id) if message_id else None
    if raw is None:
        return Response(json.dumps({"ok": False, "error": "That email is no longer in the digest."}), mimetype="application/json", status=404)
    if mode not in ("reply", "forward"):
        return Response(json.dumps({"ok": False, "error": "unknown mode"}), mimetype="application/json", status=400)
    if not to:
        return Response(json.dumps({"ok": False, "error": "Add at least one recipient."}), mimetype="application/json", status=400)
    default_subject = gmail.reply_subject(raw.subject) if mode == "reply" else gmail.forward_subject(raw.subject)
    subject = str(body.get("subject", "")).strip() or default_subject
    msg = gmail.build_outgoing(raw, mode, to, subject, str(body.get("body", "")))
    try:
        gmail.send_message(msg, raw.thread_id if mode == "reply" else "", _curl_for_message(message_id))
    except GmailError as e:
        logger.warning("Failed to send {} of {}: {}", mode, message_id, e)
        return Response(json.dumps({"ok": False, "error": str(e)}), mimetype="application/json", status=502)
    return Response(json.dumps({"ok": True}), mimetype="application/json")


@app.route("/api/senders/hide", methods=["POST"])
def api_senders_hide() -> Response:
    """Hide a sender: their cards, now and in future digests, collapse into "Hidden senders"."""
    body = request.get_json(silent=True) or {}
    email = str(body.get("email", "")).strip()
    if not email:
        return Response(json.dumps({"ok": False, "error": "missing email"}), mimetype="application/json", status=400)
    count = hidden_senders.hide(DATA_DIR, email, str(body.get("name", "")))
    return Response(json.dumps({"ok": True, "count": count}), mimetype="application/json")


@app.route("/api/senders/unhide", methods=["POST"])
def api_senders_unhide() -> Response:
    body = request.get_json(silent=True) or {}
    email = str(body.get("email", "")).strip()
    if not email:
        return Response(json.dumps({"ok": False, "error": "missing email"}), mimetype="application/json", status=400)
    count = hidden_senders.unhide(DATA_DIR, email)
    return Response(json.dumps({"ok": True, "count": count}), mimetype="application/json")


@app.route("/api/original/<message_id>")
def api_original(message_id: str) -> Response:
    """Serve one email's original HTML, sandboxed so it can't run or phone home."""
    with state.lock:
        digest = state.digest
    html = ""
    if digest is not None:
        for de in digest.emails:
            if de.raw.message_id == message_id:
                html = de.raw.body_html or f"<pre>{de.raw.snippet}</pre>"
                break
        # PR cards fold several notification emails; each keeps its own HTML so a
        # timeline "view" still opens the real message.
        if not html:
            for pr in digest.pull_requests:
                for update in pr.updates:
                    if update.message_id == message_id:
                        html = update.body_html
                        break
                if html:
                    break
    if not html:
        html = "<p style='font-family:sans-serif;color:#666'>Original message not available.</p>"
    # The frame's sandbox lets a link open only as a new tab (allow-popups), so
    # every link is sent there; a link left to navigate the frame goes nowhere.
    resp = Response('<base target="_blank">' + html, mimetype="text/html")
    # Block scripts and remote loads (tracking pixels included); allow inline
    # styles and data-URI images so the email still renders faithfully.
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:;"
    )
    return resp


@app.route("/app.css")
def app_css() -> Response:
    return Response((_ASSETS / "app.css").read_text(), mimetype="text/css")


@app.route("/app.js")
def app_js() -> Response:
    return Response((_ASSETS / "app.js").read_text(), mimetype="application/javascript")


@app.route("/health")
def health() -> Response:
    return Response('{"status": "ok"}', mimetype="application/json")


def main() -> None:
    # Keep the digest in sync with Gmail without the reader having to click
    # "Regenerate": a daemon thread re-reads the inbox every REFRESH_SECONDS.
    threading.Thread(
        target=_auto_refresh_loop, args=(REFRESH_SECONDS,), name="digest-refresh", daemon=True
    ).start()
    run_simple(HOST, PORT, app, threaded=True, use_reloader=False, use_debugger=False)


if __name__ == "__main__":
    main()
