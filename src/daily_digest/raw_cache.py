"""A store of every fetched unread email, keyed by account and Gmail message id.

A Gmail message's content never changes once it arrives, so a refresh only needs
to fetch the messages it has not seen before. Without this store every hourly
refresh re-fetched every unread message in full across every inbox, which ran
past Gmail's per-user quota (the "Units per minute per user" limit) and dropped
whichever messages came back refused from that hour's digest. It is pruned on
each save to the ids the run listed as unread, so it can't grow without bound.

The file carries a version: a change to ``RawEmail``'s fields bumps it, so
entries saved under the old shape are fetched afresh rather than read back
with the new fields silently defaulted.
"""

import json
from pathlib import Path

from loguru import logger

from daily_digest.models import RawEmail

VERSION = 1


def _path(cache_dir: Path) -> Path:
    return cache_dir / "raw_cache.json"


def key(account: str, message_id: str) -> str:
    """The store key, namespaced by account so two inboxes' ids never collide."""
    return f"{account}\t{message_id}"


def load(cache_dir: Path) -> dict[str, RawEmail]:
    """Load the store (key -> RawEmail). Empty on missing, corrupt, or an old version."""
    path = _path(cache_dir)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Could not read raw email cache: {}", e)
        return {}
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("emails"), dict):
        return {}
    result: dict[str, RawEmail] = {}
    for k, entry in data["emails"].items():
        try:
            result[k] = RawEmail.model_validate(entry)
        except ValueError:
            continue  # an unreadable entry is simply fetched again
    return result


def save(cache_dir: Path, mapping: dict[str, RawEmail], keep_keys: set[str]) -> None:
    """Write the store, pruned to ``keep_keys`` (the current unread set)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": VERSION,
        "emails": {k: raw.model_dump(mode="json") for k, raw in mapping.items() if k in keep_keys},
    }
    path = _path(cache_dir)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload))
    tmp.replace(path)
