"""A per-email cache of the LLM's structured read, keyed by Gmail message id.

Processing every unread email on each run would re-pay the LLM cost for mail the
user hasn't acted on yet. This cache stores each email's ``ProcessedEmail`` under
its stable Gmail message id, so a re-run only calls the model for emails it
hasn't seen. It's pruned to the current unread set on each save so it can't grow
without bound.
"""

import json
from pathlib import Path

from loguru import logger

from daily_digest.models import PROCESSED_VERSION, ProcessedEmail


def _path(cache_dir: Path) -> Path:
    return cache_dir / "processed_cache.json"


def load(cache_dir: Path) -> dict[str, ProcessedEmail]:
    """Load the cache (message_id -> ProcessedEmail). Empty on missing/corrupt."""
    path = _path(cache_dir)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Could not read processed cache: {}", e)
        return {}
    result: dict[str, ProcessedEmail] = {}
    for message_id, entry in raw.items():
        try:
            processed = ProcessedEmail.model_validate(entry)
        except ValueError:
            continue  # a stale/incompatible entry is simply re-processed
        if processed.version < PROCESSED_VERSION:
            continue  # read by an older prompt: missing fields the layout needs
        result[message_id] = processed
    return result


def save(cache_dir: Path, mapping: dict[str, ProcessedEmail], keep_ids: set[str]) -> None:
    """Write the cache, pruned to ``keep_ids`` (the current unread set)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    pruned = {mid: p for mid, p in mapping.items() if mid in keep_ids}
    payload = {mid: p.model_dump(mode="json") for mid, p in pruned.items()}
    path = _path(cache_dir)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload))
    tmp.replace(path)
