"""A small persistent store of saved items, kept as JSON under ``DATA_DIR``.

Two kinds share the store: articles the reader marked "Read later" and events
the reader saved to open later. They accumulate across daily digests, so the
store is a running backlog rather than something tied to one run. Reads and
writes are serialized by a lock (the Flask server is threaded), and items are
keyed by ``(kind, url)`` so the same thing saved twice is only stored once while
an article and an event that happen to share a URL stay distinct.
"""

import json
import threading
from datetime import datetime
from pathlib import Path

from loguru import logger

from daily_digest.models import EmailSender, SavedItem

_LOCK = threading.Lock()


def _path(data_dir: Path) -> Path:
    return data_dir / "reading_list.json"


def load(data_dir: Path) -> list[SavedItem]:
    """Load every saved item, newest first. Returns [] if none/unreadable."""
    path = _path(data_dir)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Could not read reading list: {}", e)
        return []
    items: list[SavedItem] = []
    for entry in raw:
        try:
            items.append(SavedItem.model_validate(entry))
        except ValueError:
            continue
    items.sort(key=lambda i: i.added_at, reverse=True)
    return items


def _save(data_dir: Path, items: list[SavedItem]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    # Write-then-rename so a concurrent reader never sees a half-written file.
    path = _path(data_dir)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps([i.model_dump() for i in items]))
    tmp.replace(path)


def add(data_dir: Path, new_items: list[dict]) -> int:
    """Append new items (deduped by kind+url). Returns the new total count.

    Each entry may carry ``kind`` ("article" by default or "event") and, for
    events, a ``subtitle`` (the when/location line). An article whose text lives
    in the email itself may carry ``content_html`` (the email's own HTML), which
    a reader renders in place of fetching the url. ``sender`` (a dict shaped like
    ``EmailSender``) records the email it was saved from.
    """
    with _LOCK:
        items = load(data_dir)
        seen = {(i.kind, i.url) for i in items}
        now = datetime.now()
        for entry in new_items:
            url = (entry.get("url") or "").strip()
            kind = (entry.get("kind") or "article").strip() or "article"
            if not url or (kind, url) in seen:
                continue
            items.append(
                SavedItem(
                    url=url,
                    title=(entry.get("title") or "").strip() or url,
                    source=(entry.get("source") or "").strip(),
                    kind=kind,
                    subtitle=(entry.get("subtitle") or "").strip(),
                    content_html=entry.get("content_html") or "",
                    sender=EmailSender.model_validate(entry["sender"]) if entry.get("sender") else None,
                    added_at=now.isoformat(),
                    added_day=now.strftime("%A, %B %-d"),
                )
            )
            seen.add((kind, url))
        _save(data_dir, items)
        return len(items)


def remove(data_dir: Path, url: str, kind: str | None = None) -> int:
    """Remove saved items by URL. Returns the new total count.

    With ``kind`` given, only that kind's matching item is removed; without it,
    any kind with the URL is removed (back-compatible).
    """
    with _LOCK:
        kept = [
            i for i in load(data_dir)
            if i.url != url or (kind is not None and i.kind != kind)
        ]
        _save(data_dir, kept)
        return len(kept)


def clear(data_dir: Path, kind: str | None = None) -> int:
    """Remove every saved item, or every item of one ``kind``. Returns the new total.

    Clearing the reading list leaves saved events untouched and vice versa, since
    the two kinds share one store.
    """
    with _LOCK:
        kept = [i for i in load(data_dir) if kind is not None and i.kind != kind]
        _save(data_dir, kept)
        return len(kept)
