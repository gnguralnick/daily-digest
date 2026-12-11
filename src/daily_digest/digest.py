"""Render an assembled ``Digest`` (and the landing/generating page) to HTML.

Server-side Jinja rendering from the persisted digest, so the derived view and
the raw records it was built from stay in one place (see ``runner`` for the
"view original" route that surfaces each raw email).
"""

from datetime import date
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from daily_digest.layout import build_layout
from daily_digest.models import Digest

_ASSETS = Path(__file__).parent / "assets"

_env = Environment(
    loader=FileSystemLoader(str(_ASSETS)),
    autoescape=select_autoescape(["html", "j2"]),
)

def _distinct_accounts(digest: Digest) -> set[str]:
    """Every distinct source inbox present in the digest (empty accounts ignored)."""
    accounts = {de.raw.account for de in digest.emails if de.raw.account}
    for pr in digest.pull_requests:
        accounts.update(u.account for u in pr.updates if u.account)
    return accounts


def render_digest(digest: Digest, hidden_addresses: set[str] | None = None, today: date | None = None) -> str:
    """Render the digest page, sorted into sections (see ``layout``).

    Mail from a sender in ``hidden_addresses`` (lower-cased) is pulled out of the
    sections and rendered in the collapsed "Hidden senders" group at the bottom.
    """
    template = _env.get_template("digest.html.j2")
    # Only label each email's source inbox when more than one inbox is in play.
    show_account = len(_distinct_accounts(digest)) > 1
    return template.render(
        digest=digest,
        layout=build_layout(digest, hidden_addresses, today),
        show_account=show_account,
    )


def render_status(generating: bool, unread: int | None) -> str:
    template = _env.get_template("status.html.j2")
    return template.render(generating=generating, unread=unread)
