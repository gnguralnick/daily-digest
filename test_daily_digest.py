"""Route-level tests for the daily-digest Flask app.

Driven entirely through ``app.test_client()`` in-process -- no real server, no
Gmail network, no LLM call. The Gmail transport and the LLM completion are
injected as fakes through ``app.config`` (the ``DAILY_DIGEST_CURL`` /
``DAILY_DIGEST_COMPLETE`` seams), so even the background generation thread runs
offline. Filesystem state (the reading list, the persisted digest) is isolated
by pointing cwd at a tmp dir, since ``DATA_DIR`` is relative.
"""

import json
import threading
from pathlib import Path

import pytest
from daily_digest.gmail import GmailError
from daily_digest import runner
from daily_digest.runner import _refresh_once, app, state
from daily_digest.testing import (
    FakeCurl,
    build_digest,
    build_digest_email,
    build_pr_card,
    build_pr_update,
    sent_messages,
)
from flask.testing import FlaskClient

# The per-email read the fake LLM returns for every email.
_EMAIL_JSON = '{"category": "reading", "summary": "s", "articles": [{"title": "A", "url": "https://x.co/a"}]}'


def _fake_llm(model: str, system: str, user: str, max_tokens: int) -> tuple[str, float]:
    return _EMAIL_JSON, 0.002


def _join_generation(timeout: float = 10.0) -> None:
    """Join the background generation thread so its status settles before asserting."""
    for thread in threading.enumerate():
        if thread.name == "digest-gen":
            thread.join(timeout=timeout)


def _join_finalize(timeout: float = 10.0) -> None:
    """Join the background finalize thread so the run settles before asserting.

    ``/api/act-all`` returns as soon as the run is kicked off, so a test that
    inspects the outcome must wait for the worker to finish first.
    """
    for thread in threading.enumerate():
        if thread.name == "digest-finalize":
            thread.join(timeout=timeout)


# --- static + health ---


def test_health_ok(client: FlaskClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}


def test_app_js_served(client: FlaskClient) -> None:
    resp = client.get("/app.js")
    assert resp.status_code == 200
    assert resp.mimetype == "application/javascript"


def test_app_css_served(client: FlaskClient) -> None:
    resp = client.get("/app.css")
    assert resp.status_code == 200
    assert resp.mimetype == "text/css"


# --- index ---


def test_index_renders_digest_when_present(client: FlaskClient) -> None:
    state.digest = build_digest([build_digest_email(subject="A signed contract")])
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.mimetype == "text/html"
    assert b"A signed contract" in resp.data
    # The rendered digest carries the triage/dismiss controls, not the landing CTA.
    assert b'class="dismiss"' in resp.data
    assert b"Generate today's digest" not in resp.data


def test_index_renders_landing_with_unread_count_when_no_digest(client: FlaskClient) -> None:
    app.config["DAILY_DIGEST_CURL"] = FakeCurl(
        {"/messages?": {"messages": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}}
    )
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Generate today's digest" in resp.data
    assert b"3 UNREAD" in resp.data


def test_index_landing_survives_gmail_failure(client: FlaskClient) -> None:
    def boom(args: list[str]) -> bytes:
        raise GmailError("no creds")

    app.config["DAILY_DIGEST_CURL"] = boom
    resp = client.get("/")
    # A Gmail count failure must not break the landing page; it just omits the count.
    assert resp.status_code == 200
    assert b"Generate today's digest" in resp.data


# --- generation lifecycle ---


def test_status_reports_idle_initially(client: FlaskClient) -> None:
    resp = client.get("/api/status")
    assert resp.status_code == 200
    assert resp.get_json()["state"] == "idle"


def test_generate_runs_to_ready_offline(client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl(
        {
            "/messages?": {"messages": [{"id": "id1"}, {"id": "id2"}]},
            "/messages/id1": {"id": "id1", "threadId": "t", "snippet": "one", "payload": {"headers": [{"name": "Subject", "value": "First"}]}},
            "/messages/id2": {"id": "id2", "threadId": "t", "snippet": "two", "payload": {"headers": [{"name": "Subject", "value": "Second"}]}},
        }
    )
    app.config["DAILY_DIGEST_COMPLETE"] = _fake_llm

    resp = client.post("/api/generate")
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True}

    # The invariant: the background thread must always resolve its status. With
    # fakes it resolves to "ready" and leaves a persisted, renderable digest.
    _join_generation()
    status = client.get("/api/status").get_json()
    assert status["state"] == "ready"
    assert state.digest is not None
    assert state.digest.processed_count == 2
    assert (tmp_path / "data" / ".apps" / "daily-digest" / "digest.json").exists()


def test_generate_resolves_status_to_error_on_gmail_failure(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    def boom(args: list[str]) -> bytes:
        raise GmailError("list failed")

    app.config["DAILY_DIGEST_CURL"] = boom
    client.post("/api/generate")
    _join_generation()
    # A failure mid-generation must land on "error", never hang on "generating".
    status = client.get("/api/status").get_json()
    assert status["state"] == "error"
    assert status["error"]


def test_generate_merges_two_accounts_and_triage_routes_per_account(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    curl_a = FakeCurl({
        "/messages?": {"messages": [{"id": "id_a"}]},
        "/messages/id_a": {"id": "id_a", "threadId": "t", "snippet": "a",
                           "payload": {"headers": [{"name": "Subject", "value": "From A"}]}},
    })
    curl_b = FakeCurl({
        "/messages?": {"messages": [{"id": "id_b"}]},
        "/messages/id_b": {"id": "id_b", "threadId": "t", "snippet": "b",
                           "payload": {"headers": [{"name": "Subject", "value": "From B"}]}},
    })
    by_account = {"a@x.co": curl_a, "b@y.co": curl_b}
    app.config["DAILY_DIGEST_ACCOUNTS"] = ["a@x.co", "b@y.co"]
    app.config["DAILY_DIGEST_CURL_FOR_ACCOUNT"] = lambda email: by_account[email]
    app.config["DAILY_DIGEST_COMPLETE"] = _fake_llm

    client.post("/api/generate")
    _join_generation()

    # Both inboxes merged into one digest, each email tagged with its source.
    assert state.digest is not None
    assert {de.raw.subject for de in state.digest.emails} == {"From A", "From B"}
    assert state.account_by_message == {"id_a": "a@x.co", "id_b": "b@y.co"}

    # Triaging account B's email must apply to account B's transport only.
    resp = client.post("/api/act", json={"message_id": "id_b", "decision": "archive"})
    assert resp.status_code == 200
    assert curl_b.posts_to("/messages/id_b/modify"), "decision did not route to account B"
    assert not curl_a.posts_to("/messages/id_b/modify"), "decision leaked to account A"


def test_index_landing_sums_unread_across_accounts(client: FlaskClient) -> None:
    curl_a = FakeCurl({"/messages?": {"messages": [{"id": "a"}, {"id": "b"}]}})
    curl_b = FakeCurl({"/messages?": {"messages": [{"id": "c"}]}})
    by_account = {"a@x.co": curl_a, "b@y.co": curl_b}
    app.config["DAILY_DIGEST_ACCOUNTS"] = ["a@x.co", "b@y.co"]
    app.config["DAILY_DIGEST_CURL_FOR_ACCOUNT"] = lambda email: by_account[email]
    resp = client.get("/")
    assert b"3 UNREAD" in resp.data  # 2 + 1 across the two inboxes


def test_inboxes_come_from_the_settings_file_when_no_env_is_set(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    monkeypatch.setattr(runner, "_ACCOUNTS_ENV", [])
    curl_a = FakeCurl({"/messages?": {"messages": [{"id": "a"}, {"id": "b"}]}})
    curl_b = FakeCurl({"/messages?": {"messages": [{"id": "c"}]}})
    by_account = {"a@x.co": curl_a, "b@y.co": curl_b}
    app.config["DAILY_DIGEST_CURL_FOR_ACCOUNT"] = lambda email: by_account[email]
    (tmp_path / "settings.json").write_text(json.dumps({"accounts": ["a@x.co", " b@y.co ", ""]}))
    assert b"3 UNREAD" in client.get("/").data

    # The env var, when set, wins over the file.
    monkeypatch.setattr(runner, "_ACCOUNTS_ENV", ["b@y.co"])
    assert b"1 UNREAD" in client.get("/").data


@pytest.mark.parametrize("content", [None, "not json", '{"accounts": "a@x.co"}', "[]"])
def test_a_missing_or_malformed_settings_file_reads_the_default_inbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str | None
) -> None:
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    monkeypatch.setattr(runner, "_ACCOUNTS_ENV", [])
    if content is not None:
        (tmp_path / "settings.json").write_text(content)
    assert runner._account_emails() == [""]


def test_generate_is_noop_while_already_generating(client: FlaskClient) -> None:
    state.generation_active = True
    resp = client.post("/api/generate")
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "already": True}
    # No new worker was spawned to race the in-flight one.
    assert not any(t.name == "digest-gen" for t in threading.enumerate())


# --- triage (per-email dismiss applies to Gmail immediately) ---


def test_act_requires_message_id(client: FlaskClient) -> None:
    resp = client.post("/api/act", json={"decision": "archive"})
    assert resp.status_code == 400
    assert "message_id" in resp.get_json()["error"]


def test_act_keep_marks_read_immediately(client: FlaskClient) -> None:
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    resp = client.post("/api/act", json={"message_id": "m1", "decision": "keep"})
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True}
    # The decision is applied to Gmail on dismiss, not deferred.
    assert curl.posts_to("/messages/m1/modify") == [{"removeLabelIds": ["UNREAD"]}]


def test_act_archive_removes_from_inbox(client: FlaskClient) -> None:
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    client.post("/api/act", json={"message_id": "m9", "decision": "archive"})
    assert curl.posts_to("/messages/m9/modify") == [{"removeLabelIds": ["INBOX", "UNREAD"]}]


def test_act_maps_gmail_failure_to_502(client: FlaskClient) -> None:
    def boom(args: list[str]) -> bytes:
        raise GmailError("modify failed")

    app.config["DAILY_DIGEST_CURL"] = boom
    resp = client.post("/api/act", json={"message_id": "m1", "decision": "keep"})
    assert resp.status_code == 502
    assert "error" in resp.get_json()


# --- finalize all (bulk apply) ---


def test_act_all_starts_a_run_and_applies_each_email_to_its_destination(client: FlaskClient) -> None:
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    # The POST kicks off a background run and returns immediately.
    resp = client.post(
        "/api/act-all",
        json={"items": [
            {"message_id": "m1", "decision": "archive"},
            {"message_id": "m2", "decision": "keep"},
        ]},
    )
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "state": "running", "total": 2}
    _join_finalize()
    # The status poll then reports the finished run and per-item outcomes.
    status = client.get("/api/act-all/status").get_json()
    assert status["state"] == "done"
    assert status["done"] == 2
    assert status["ok"] is True
    assert {r["message_id"]: r["ok"] for r in status["results"]} == {"m1": True, "m2": True}
    assert curl.posts_to("/messages/m1/modify") == [{"removeLabelIds": ["INBOX", "UNREAD"]}]
    assert curl.posts_to("/messages/m2/modify") == [{"removeLabelIds": ["UNREAD"]}]


def test_act_all_reports_per_item_failure_without_aborting(client: FlaskClient) -> None:
    def only_m2_fails(args: list[str]) -> bytes:
        url = next((a for a in args if a.startswith("http")), "")
        if "/messages/m2/" in url:
            raise GmailError("boom")
        return b"{}"

    app.config["DAILY_DIGEST_CURL"] = only_m2_fails
    client.post(
        "/api/act-all",
        json={"items": [
            {"message_id": "m1", "decision": "archive"},
            {"message_id": "m2", "decision": "archive"},
            {"message_id": "m3", "decision": "archive"},
        ]},
    )
    _join_finalize()
    # A single failure does not abort the others; the run still finishes.
    status = client.get("/api/act-all/status").get_json()
    assert status["state"] == "done"
    assert status["ok"] is False
    assert {r["message_id"]: r["ok"] for r in status["results"]} == {"m1": True, "m2": False, "m3": True}


def test_act_all_empty_batch_finishes_immediately(client: FlaskClient) -> None:
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    resp = client.post("/api/act-all", json={"items": []})
    assert resp.get_json() == {"ok": True, "state": "done", "total": 0}
    assert client.get("/api/act-all/status").get_json()["state"] == "done"


def test_act_all_defaults_missing_decision_to_archive(client: FlaskClient) -> None:
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    client.post("/api/act-all", json={"items": [{"message_id": "m1"}]})
    _join_finalize()
    assert curl.posts_to("/messages/m1/modify") == [{"removeLabelIds": ["INBOX", "UNREAD"]}]


def test_handled_endpoint_reports_applied_ids(client: FlaskClient) -> None:
    # A plain page refresh reconciles against this durable set, so it must reflect
    # exactly what the server has applied.
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    assert client.get("/api/handled").get_json() == {"handled": []}
    client.post("/api/act-all", json={"items": [
        {"message_id": "m2", "decision": "archive"},
        {"message_id": "m1", "decision": "keep"},
    ]})
    _join_finalize()
    # Sorted so the client sees a stable set regardless of apply order.
    assert client.get("/api/handled").get_json() == {"handled": ["m1", "m2"]}


def test_handled_endpoint_excludes_failed_ids(client: FlaskClient) -> None:
    def only_m1_ok(args: list[str]) -> bytes:
        url = next((a for a in args if a.startswith("http")), "")
        if "/messages/m2/" in url:
            raise GmailError("boom")
        return b"{}"

    app.config["DAILY_DIGEST_CURL"] = only_m1_ok
    client.post("/api/act-all", json={"items": [
        {"message_id": "m1", "decision": "archive"},
        {"message_id": "m2", "decision": "archive"},
    ]})
    _join_finalize()
    # m2 failed, so it must not appear as handled -- the client keeps its card.
    assert client.get("/api/handled").get_json() == {"handled": ["m1"]}


# --- undo (reverse a just-applied decision) ---


def test_undo_requires_message_id(client: FlaskClient) -> None:
    resp = client.post("/api/undo", json={"decision": "archive"})
    assert resp.status_code == 400
    assert "message_id" in resp.get_json()["error"]


def test_undo_archive_restores_inbox_and_unread(client: FlaskClient) -> None:
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    resp = client.post("/api/undo", json={"message_id": "m1", "decision": "archive"})
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True}
    assert curl.posts_to("/messages/m1/modify") == [{"addLabelIds": ["INBOX", "UNREAD"]}]


def test_undo_trash_untrashes(client: FlaskClient) -> None:
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    client.post("/api/undo", json={"message_id": "m1", "decision": "trash"})
    assert curl.posts_to("/messages/m1/untrash") == [{}]


def test_undo_maps_gmail_failure_to_502(client: FlaskClient) -> None:
    def boom(args: list[str]) -> bytes:
        raise GmailError("modify failed")

    app.config["DAILY_DIGEST_CURL"] = boom
    resp = client.post("/api/undo", json={"message_id": "m1", "decision": "archive"})
    assert resp.status_code == 502
    assert "error" in resp.get_json()


# --- dismissals persist across a refresh (the handled set) ---


def test_dismissed_email_is_hidden_on_next_render(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    state.digest = build_digest(
        [build_digest_email(message_id="m1"), build_digest_email(message_id="m2")]
    )
    # Both cards show before any dismissal.
    assert b'data-id="m1"' in client.get("/").data
    # Dismiss m1, then re-render (a plain refresh): its card must not come back.
    client.post("/api/act", json={"message_id": "m1", "decision": "archive"})
    page = client.get("/").data
    assert b'data-id="m1"' not in page
    assert b'data-id="m2"' in page


def test_act_all_hides_every_dismissed_email_on_render(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    state.digest = build_digest(
        [build_digest_email(message_id="m1"), build_digest_email(message_id="m2")]
    )
    client.post("/api/act-all", json={"items": [
        {"message_id": "m1", "decision": "archive"},
        {"message_id": "m2", "decision": "keep"},
    ]})
    _join_finalize()
    page = client.get("/").data
    assert b'data-id="m1"' not in page
    assert b'data-id="m2"' not in page


def test_undo_brings_a_dismissed_email_back_on_render(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    state.digest = build_digest([build_digest_email(message_id="m1")])
    client.post("/api/act", json={"message_id": "m1", "decision": "archive"})
    assert b'data-id="m1"' not in client.get("/").data
    client.post("/api/undo", json={"message_id": "m1", "decision": "archive"})
    assert b'data-id="m1"' in client.get("/").data


def test_generation_prunes_handled_to_the_current_unread_set(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl(
        {"/messages?": {"messages": [{"id": "x"}]}, "/messages/x": {"id": "x", "payload": {}}}
    )
    app.config["DAILY_DIGEST_COMPLETE"] = _fake_llm
    # "x" is still unread (dismissed as keep-in-inbox); "stale-id" has left the inbox.
    state.handled = {"x", "stale-id"}
    client.post("/api/generate")
    _join_generation()
    # A refresh keeps dismissals for mail still in the inbox and drops the rest, so
    # a kept email stays hidden while mail that has left the inbox falls away.
    assert state.handled == {"x"}


def test_auto_refresh_swaps_in_fresh_digest_without_touching_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    app.config["DAILY_DIGEST_CURL"] = FakeCurl(
        {"/messages?": {"messages": [{"id": "x"}]}, "/messages/x": {"id": "x", "payload": {}}}
    )
    app.config["DAILY_DIGEST_COMPLETE"] = _fake_llm
    # A refresh only runs once a digest exists; the background loop keeps it fresh.
    state.digest = build_digest([build_digest_email(message_id="old")])
    _refresh_once()
    # The digest was rebuilt from the current inbox (old email gone, "x" now in),
    # and the silent refresh left the user-facing status untouched.
    assert {de.raw.message_id for de in state.digest.emails} == {"x"}
    assert state.status["state"] == "idle"
    assert state.generation_active is False


def test_auto_refresh_is_a_noop_before_the_first_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    def boom(args: list[str]) -> bytes:
        raise AssertionError("no Gmail call should happen before a digest exists")

    app.config["DAILY_DIGEST_CURL"] = boom
    state.digest = None
    _refresh_once()  # must not fetch or generate anything
    assert state.digest is None


# --- view original (sandboxed raw email) ---


def test_original_serves_raw_html_with_locked_down_csp(client: FlaskClient) -> None:
    state.digest = build_digest(
        [build_digest_email(message_id="mid", body_html="<h1>Hello there</h1>")]
    )
    resp = client.get("/api/original/mid")
    assert resp.status_code == 200
    assert resp.mimetype == "text/html"
    assert b"<h1>Hello there</h1>" in resp.data
    # No scripts run and no remote resources (tracking pixels) load.
    csp = resp.headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp
    assert "script-src" not in csp  # scripts fall under the denied default-src
    assert "img-src data:" in csp


def test_original_unknown_id_returns_placeholder(client: FlaskClient) -> None:
    state.digest = build_digest([build_digest_email(message_id="known")])
    resp = client.get("/api/original/unknown")
    assert resp.status_code == 200
    assert b"not available" in resp.data
    assert "default-src 'none'" in resp.headers["Content-Security-Policy"]


# --- reading list ---


def test_reading_list_add_list_remove_roundtrip(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    empty = client.get("/api/reading-list").get_json()
    assert empty == {"items": [], "count": 0}

    added = client.post(
        "/api/reading-list/add",
        json={"items": [{"url": "https://a.co", "title": "Article A", "source": "Weekly"}]},
    )
    assert added.get_json() == {"count": 1, "urls": ["https://a.co"]}

    listed = client.get("/api/reading-list").get_json()
    assert listed["count"] == 1
    assert listed["items"][0]["url"] == "https://a.co"
    assert listed["items"][0]["title"] == "Article A"

    removed = client.post("/api/reading-list/remove", json={"url": "https://a.co"})
    assert removed.get_json() == {"count": 0}
    assert client.get("/api/reading-list").get_json()["count"] == 0


def test_reading_list_add_stores_resolved_destination_not_tracking_url(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    tracking = "https://noemamagazine.cmail20.com/t/j-l-x-y-h/"
    final = "https://www.noemamag.com/why-we-demand-perfect-machines/"
    app.config["DAILY_DIGEST_RESOLVE"] = lambda url: final if url == tracking else url

    client.post("/api/reading-list/add", json={"items": [{"url": tracking, "title": "Essay"}]})
    items = client.get("/api/reading-list").get_json()["items"]
    # The saved link is the real article, not the click-tracking wrapper.
    assert [i["url"] for i in items] == [final]


def test_reading_list_holds_articles_and_events_distinctly(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client.post("/api/reading-list/add", json={"items": [
        {"url": "https://a.co", "title": "Essay", "kind": "article"},
    ]})
    client.post("/api/reading-list/add", json={"items": [
        {"url": "https://e.co", "title": "Launch", "kind": "event", "subtitle": "Jul 22 · SF"},
    ]})
    items = {i["url"]: i for i in client.get("/api/reading-list").get_json()["items"]}
    assert items["https://a.co"]["kind"] == "article"
    assert items["https://e.co"]["kind"] == "event"
    assert items["https://e.co"]["subtitle"] == "Jul 22 · SF"

    # Removing the event by kind leaves the article untouched.
    client.post("/api/reading-list/remove", json={"url": "https://e.co", "kind": "event"})
    remaining = client.get("/api/reading-list").get_json()["items"]
    assert [i["url"] for i in remaining] == ["https://a.co"]


def test_reading_list_clear_removes_only_that_kind(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client.post("/api/reading-list/add", json={"items": [
        {"url": "https://a1.co", "title": "A1", "kind": "article"},
        {"url": "https://a2.co", "title": "A2", "kind": "article"},
        {"url": "https://e1.co", "title": "E1", "kind": "event"},
    ]})
    # "Remove all" on the reading list clears articles but leaves saved events.
    resp = client.post("/api/reading-list/clear", json={"kind": "article"})
    assert resp.get_json()["count"] == 1
    remaining = client.get("/api/reading-list").get_json()["items"]
    assert [i["url"] for i in remaining] == ["https://e1.co"]


def test_reading_list_clear_requires_a_kind(
    client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client.post("/api/reading-list/add", json={"items": [
        {"url": "https://a.co", "title": "A", "kind": "article"},
        {"url": "https://e.co", "title": "E", "kind": "event"},
    ]})
    # A clear with no kind must be rejected, not silently wipe every list.
    resp = client.post("/api/reading-list/clear", json={})
    assert resp.status_code == 400
    assert client.get("/api/reading-list").get_json()["count"] == 2


# --- GitHub PR cards: triage over every folded email --------------------------


def test_act_applies_a_pr_decision_to_every_folded_email(client: FlaskClient) -> None:
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    resp = client.post("/api/act", json={"message_ids": ["a", "b"], "decision": "archive"})
    assert resp.get_json()["ok"] is True
    assert state.handled == {"a", "b"}
    # Each folded email was archived in Gmail via its own modify call.
    assert len(curl.posts_to("/messages/a/modify")) == 1
    assert len(curl.posts_to("/messages/b/modify")) == 1


def test_act_records_successes_even_if_one_email_fails(client: FlaskClient) -> None:
    def only_b_fails(args: list[str]) -> bytes:
        url = next((a for a in args if a.startswith("http")), "")
        if "/messages/b/" in url:
            raise GmailError("nope")
        return b"{}"

    app.config["DAILY_DIGEST_CURL"] = only_b_fails
    resp = client.post("/api/act", json={"message_ids": ["a", "b"], "decision": "archive"})
    assert resp.status_code == 502
    assert state.handled == {"a"}  # the one that landed is still recorded


def test_pr_card_hidden_only_after_all_its_emails_handled(client: FlaskClient) -> None:
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    card = build_pr_card(
        key="octo/repo#7", owner="octo", repo="repo", number=7,
        updates=[build_pr_update(message_id="u1"), build_pr_update(message_id="u2", when_sort=2.0)],
    )
    state.digest = build_digest(emails=[], pull_requests=[card])

    state.handled = {"u1"}  # only one folded email handled
    assert "octo/repo#7" in client.get("/").get_data(as_text=True)

    state.handled = {"u1", "u2"}  # both handled -> card falls away
    assert "octo/repo#7" not in client.get("/").get_data(as_text=True)


def test_undo_reverses_a_pr_decision_for_every_email(client: FlaskClient) -> None:
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    state.handled = {"a", "b"}
    resp = client.post("/api/undo", json={"message_ids": ["a", "b"], "decision": "archive"})
    assert resp.get_json()["ok"] is True
    assert state.handled == set()


def test_original_serves_a_pr_member_email(client: FlaskClient) -> None:
    card = build_pr_card(updates=[build_pr_update(message_id="uX", body_html="<h1>PR comment</h1>")])
    state.digest = build_digest(emails=[], pull_requests=[card])
    resp = client.get("/api/original/uX")
    assert resp.status_code == 200
    assert "PR comment" in resp.get_data(as_text=True)


# --- reply / forward / hide sender ---


def _compose_digest() -> None:
    state.digest = build_digest([
        build_digest_email(message_id="m1", subject="Lunch?", sender_email="jane@example.com",
                           rfc_message_id="<x@example.com>", account="work@example.com"),
    ])
    state.account_by_message = {"m1": "work@example.com"}


def test_send_reply_goes_out_from_the_emails_own_inbox(client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    work, personal = FakeCurl(), FakeCurl()
    app.config["DAILY_DIGEST_CURL_FOR_ACCOUNT"] = lambda email: work if email == "work@example.com" else personal
    _compose_digest()
    resp = client.post("/api/send", json={"message_id": "m1", "mode": "reply", "to": "jane@example.com", "subject": "", "body": "Sure"})
    assert resp.get_json() == {"ok": True}
    [(body, sent)] = sent_messages(work)
    assert sent_messages(personal) == []
    assert body["threadId"] == "t1"
    assert sent["Subject"] == "Re: Lunch?" and sent["In-Reply-To"] == "<x@example.com>"
    # Sending never triages: the email isn't marked handled.
    assert state.handled == set()


def test_send_forward_has_no_thread(client: FlaskClient) -> None:
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    _compose_digest()
    resp = client.post("/api/send", json={"message_id": "m1", "mode": "forward", "to": "bob@example.com", "subject": "Fwd: Lunch?", "body": "FYI"})
    assert resp.status_code == 200
    [(body, sent)] = sent_messages(curl)
    assert "threadId" not in body and sent["To"] == "bob@example.com"


def test_send_rejects_bad_requests(client: FlaskClient) -> None:
    app.config["DAILY_DIGEST_CURL"] = FakeCurl()
    _compose_digest()
    assert client.post("/api/send", json={"message_id": "nope", "mode": "reply", "to": "a@b.c"}).status_code == 404
    assert client.post("/api/send", json={"message_id": "m1", "mode": "reply", "to": " "}).status_code == 400
    assert client.post("/api/send", json={"message_id": "m1", "mode": "bogus", "to": "a@b.c"}).status_code == 400


def test_send_reports_gmail_failure(client: FlaskClient) -> None:
    app.config["DAILY_DIGEST_CURL"] = FakeCurl({"/messages/send": {"error": {"message": "Request not permitted"}}})
    _compose_digest()
    resp = client.post("/api/send", json={"message_id": "m1", "mode": "reply", "to": "jane@example.com"})
    assert resp.status_code == 502
    assert "not permitted" in resp.get_json()["error"]


def test_hide_sender_collapses_their_mail_until_unhidden(client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    state.digest = build_digest([
        build_digest_email(message_id="news", sender_email="news@example.com"),
        build_digest_email(message_id="friend", sender_email="friend@example.com"),
    ])
    assert client.post("/api/senders/hide", json={"email": "News@example.com", "name": "News"}).get_json() == {"ok": True, "count": 1}
    main, group = client.get("/").get_data(as_text=True).split('id="hidden-group"', 1)
    assert 'data-id="news"' in group and 'data-id="news"' not in main
    assert 'data-id="friend"' in main
    assert client.post("/api/senders/unhide", json={"email": "news@example.com"}).get_json() == {"ok": True, "count": 0}
    main, group = client.get("/").get_data(as_text=True).split('id="hidden-group"', 1)
    assert 'data-id="news"' in main
    assert client.post("/api/senders/hide", json={}).status_code == 400
    assert client.post("/api/senders/unhide", json={}).status_code == 400


def test_send_with_blank_subject_defaults_and_flattens_a_multiline_original(client: FlaskClient) -> None:
    curl = FakeCurl()
    app.config["DAILY_DIGEST_CURL"] = curl
    state.digest = build_digest([
        build_digest_email(message_id="nl", subject="Win a trip!\n\n\nDonate to win", sender_email="org@example.com"),
    ])
    resp = client.post("/api/send", json={"message_id": "nl", "mode": "forward", "to": "bob@example.com", "subject": "  ", "body": "look"})
    assert resp.get_json() == {"ok": True}
    [(_body, sent)] = sent_messages(curl)
    assert sent["Subject"] == "Fwd: Win a trip! Donate to win"


def test_hidden_senders_survive_a_new_digest(client: FlaskClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    client.post("/api/senders/hide", json={"email": "news@example.com"})
    # A later digest, with different message ids, still files that sender away.
    state.digest = build_digest([build_digest_email(message_id="tomorrow", sender_email="NEWS@example.com")])
    html = client.get("/").get_data(as_text=True)
    main, group = html.split('id="hidden-group"', 1)
    assert 'data-id="tomorrow"' in group and 'data-id="tomorrow"' not in main
    assert json.loads((tmp_path / "data/.apps/daily-digest/hidden_senders.json").read_text())[0]["email"] == "news@example.com"
