from collections.abc import Iterator

import pytest
from daily_digest import gmail
from daily_digest.runner import _idle_finalize, app, state
from flask.testing import FlaskClient


def _no_fetch(url: str) -> tuple[str, str]:
    raise OSError(f"tests do not fetch real pages: {url}")


@pytest.fixture(autouse=True)
def _reset_service_state() -> Iterator[None]:
    """Reset the process-global service state around every test.

    ``runner`` keeps the generation status, the last digest, injected seams, and
    the Gmail label cache in module-level singletons; without a reset one test's
    state would leak into the next.
    """
    state.digest = None
    state.status = {"state": "idle", "stage": "", "done": 0, "total": 0, "error": ""}
    state.account_by_message = {}
    state.handled = set()
    app.config.pop("DAILY_DIGEST_ACCOUNTS", None)
    state.generation_active = False
    state.finalize = _idle_finalize()
    gmail._label_id_cache.clear()
    app.config.pop("DAILY_DIGEST_CURL", None)
    app.config.pop("DAILY_DIGEST_CURL_FOR_ACCOUNT", None)
    app.config.pop("DAILY_DIGEST_COMPLETE", None)
    app.config.pop("DAILY_DIGEST_GH_CURL", None)
    # Identity resolver by default so no test ever makes a real network call when
    # saving a link; tests that exercise resolution inject their own fake.
    app.config["DAILY_DIGEST_RESOLVE"] = lambda url: url
    # Likewise no real page fetch when confirming an emailed essay's web version.
    app.config["DAILY_DIGEST_FETCH_PAGE"] = _no_fetch
    yield
    app.config.pop("DAILY_DIGEST_CURL", None)
    app.config.pop("DAILY_DIGEST_CURL_FOR_ACCOUNT", None)
    app.config.pop("DAILY_DIGEST_COMPLETE", None)
    app.config.pop("DAILY_DIGEST_GH_CURL", None)
    app.config.pop("DAILY_DIGEST_RESOLVE", None)
    app.config.pop("DAILY_DIGEST_FETCH_PAGE", None)
    app.config.pop("DAILY_DIGEST_ACCOUNTS", None)


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every test from an empty directory, since ``DATA_DIR`` is cwd-relative.

    The page reads the hidden-senders list on every render, so a test run from
    the workspace root would otherwise render (and a write would edit) the
    reader's real stores. Tests that inspect what was written still ``chdir`` to
    their own ``tmp_path``.
    """
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))


@pytest.fixture
def client() -> FlaskClient:
    app.config.update(TESTING=True)
    return app.test_client()
