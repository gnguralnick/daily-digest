"""The persistent list of senders the reader chose to hide, kept as JSON under ``DATA_DIR``.

Hiding a sender doesn't touch Gmail: their mail still lands in the digest, but
every card from them -- this digest's and every future one's -- collapses into a
"Hidden senders" group at the bottom of the page instead of the main list. The
list outlives any single digest, until the reader unhides the sender. Entries
are keyed by the lower-cased address; reads and writes are serialized by a lock
(the Flask server is threaded).
"""

import json
import threading
from datetime import datetime
from pathlib import Path

from loguru import logger

from daily_digest.models import HiddenSender

_LOCK = threading.Lock()


def _path(data_dir: Path) -> Path:
    return data_dir / "hidden_senders.json"


def _key(email: str) -> str:
    return email.strip().lower()


def load(data_dir: Path) -> list[HiddenSender]:
    """Every hidden sender, most recently hidden first. Returns [] if none/unreadable."""
    path = _path(data_dir)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Could not read hidden senders: {}", e)
        return []
    if not isinstance(raw, list):
        logger.warning("Hidden senders file is not a list; ignoring it")
        return []
    senders: list[HiddenSender] = []
    for entry in raw:
        try:
            senders.append(HiddenSender.model_validate(entry))
        except ValueError:
            continue
    senders.sort(key=lambda s: s.hidden_at, reverse=True)
    return senders


def addresses(data_dir: Path) -> set[str]:
    """The lower-cased addresses of every hidden sender."""
    return {_key(s.email) for s in load(data_dir)}


def _save(data_dir: Path, senders: list[HiddenSender]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    # Write-then-rename so a concurrent reader never sees a half-written file.
    path = _path(data_dir)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps([s.model_dump() for s in senders]))
    tmp.replace(path)


def hide(data_dir: Path, email: str, name: str = "") -> int:
    """Hide a sender (a no-op if already hidden). Returns the new count."""
    key = _key(email)
    if not key:
        return len(load(data_dir))
    with _LOCK:
        senders = load(data_dir)
        if all(_key(s.email) != key for s in senders):
            senders.append(HiddenSender(email=key, name=name, hidden_at=datetime.now().isoformat()))
            _save(data_dir, senders)
        return len(senders)


def unhide(data_dir: Path, email: str) -> int:
    """Stop hiding a sender. Returns the new count."""
    key = _key(email)
    with _LOCK:
        senders = [s for s in load(data_dir) if _key(s.email) != key]
        _save(data_dir, senders)
        return len(senders)
