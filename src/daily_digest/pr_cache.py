"""A cache of assembled PR cards, keyed by pull request.

Building a PR card costs a GitHub metadata call plus an LLM summary. The hourly
refresh must not re-pay that for a PR whose emails haven't changed, so each card
is stored under its PR key together with a *signature* of the exact set of member
emails it was built from. A refresh reuses the cached card when the signature
still matches; a new (or removed) email changes the signature and forces a
rebuild. Pruned to the current set of PRs on each save so it can't grow forever.
"""

import json
from pathlib import Path

from loguru import logger

from daily_digest.models import PullRequestCard


def signature_for(key: str, message_ids: list[str]) -> str:
    """A stable signature of a PR's member emails; changes iff the set changes."""
    return f"{key}|" + ",".join(sorted(message_ids))


def _path(cache_dir: Path) -> Path:
    return cache_dir / "pr_cache.json"


def load(cache_dir: Path) -> dict[str, tuple[str, PullRequestCard]]:
    """Load the cache: PR key -> (signature, card). Empty on missing/corrupt."""
    path = _path(cache_dir)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Could not read PR cache: {}", e)
        return {}
    result: dict[str, tuple[str, PullRequestCard]] = {}
    for key, entry in raw.items():
        try:
            result[key] = (entry["signature"], PullRequestCard.model_validate(entry["card"]))
        except (KeyError, TypeError, ValueError):
            continue  # a stale/incompatible entry is simply rebuilt
    return result


def save(
    cache_dir: Path, mapping: dict[str, tuple[str, PullRequestCard]], keep_keys: set[str]
) -> None:
    """Write the cache, pruned to ``keep_keys`` (the PRs present this run)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        key: {"signature": sig, "card": card.model_dump(mode="json")}
        for key, (sig, card) in mapping.items()
        if key in keep_keys
    }
    path = _path(cache_dir)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload))
    tmp.replace(path)
