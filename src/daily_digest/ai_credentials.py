"""Resolve the workspace's Anthropic credentials for a keyed (litellm) integration.

A trimmed copy of ``read_workspace_ai_credentials`` from the use-ai-integration
skill's ``claude_p.py`` (``.agents/skills/use-ai-integration/scripts/claude_p.py``),
carrying only the credential-resolution path this service needs -- not the
``claude -p`` subprocess machinery. Kept as a plain module (no pydantic, no
dataclass) so the app stays dependency-light and within its ratchets.

Resolution order is the skill's: the ``data/.secrets/anthropic.env`` snapshot a
keyed integration writes at setup, then the Claude settings ``env`` block the
sign-in modal writes, then the process env. Reading per call (not once at import)
lets a re-snapshot take effect without a service restart, and works under the
frozen supervisord env a supervised service inherits.
"""

import json
import os

# Where a keyed integration's snapshot of the workspace API key lives. Relative to
# the repo root, which is every service's working directory (supervisord runs them
# from /home/user/workspace). Holds only ANTHROPIC_API_KEY (+ ANTHROPIC_BASE_URL).
ANTHROPIC_ENV_SNAPSHOT_PATH = "data/.secrets/anthropic.env"


class WorkspaceAICredentials:
    """The workspace's current Anthropic credentials, resolved at call time.

    ``api_key`` present means the keyed (litellm-direct) path applies; ``base_url``
    accompanies it for a proxy (Imbue/LiteLLM) setup. With no key, the workspace is
    on subscription auth and the keyless ``claude -p`` path should be used instead.
    """

    def __init__(self, api_key: str | None, base_url: str | None) -> None:
        self.api_key = api_key
        self.base_url = base_url


def _read_env_file(path: str) -> dict[str, str]:
    """Parse simple ``KEY=VALUE`` lines from an env file; {} if absent/unreadable."""
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                if key.strip() and value.strip():
                    values[key.strip()] = value.strip()
    except OSError:
        return {}
    return values


def read_workspace_ai_credentials() -> WorkspaceAICredentials:
    """Resolve current credentials: the snapshot file, then Claude settings, then env."""
    snapshot_env = _read_env_file(ANTHROPIC_ENV_SNAPSHOT_PATH)
    settings_env: dict[str, object] = {}
    # Resolve the config dir the way claude itself does: $CLAUDE_CONFIG_DIR when
    # explicitly set, else ~/.claude (the workspace never sets the var).
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "") or os.path.expanduser("~/.claude")
    settings_path = os.path.join(config_dir, "settings.json")
    try:
        with open(settings_path, encoding="utf-8") as f:
            settings = json.load(f)
        if isinstance(settings, dict) and isinstance(settings.get("env"), dict):
            settings_env = settings["env"]
    except (OSError, ValueError):
        settings_env = {}

    def resolve(key: str) -> str | None:
        snapshot_value = snapshot_env.get(key, "").strip()
        if snapshot_value:
            return snapshot_value
        settings_value = settings_env.get(key)
        if isinstance(settings_value, str) and settings_value.strip():
            return settings_value.strip()
        env_value = os.environ.get(key, "").strip()
        return env_value or None

    return WorkspaceAICredentials(
        api_key=resolve("ANTHROPIC_API_KEY"),
        base_url=resolve("ANTHROPIC_BASE_URL"),
    )
