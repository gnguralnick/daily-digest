from pathlib import Path

from daily_digest import hidden_senders


def test_hide_is_case_insensitive_and_deduped(tmp_path: Path) -> None:
    assert hidden_senders.hide(tmp_path, "News@Example.com", "News") == 1
    assert hidden_senders.hide(tmp_path, "news@example.com") == 1
    assert hidden_senders.addresses(tmp_path) == {"news@example.com"}
    assert hidden_senders.load(tmp_path)[0].name == "News"


def test_unhide_removes_only_that_sender(tmp_path: Path) -> None:
    hidden_senders.hide(tmp_path, "a@example.com")
    hidden_senders.hide(tmp_path, "b@example.com")
    assert hidden_senders.unhide(tmp_path, "A@example.com") == 1
    assert hidden_senders.addresses(tmp_path) == {"b@example.com"}


def test_load_empty_and_blank_email(tmp_path: Path) -> None:
    assert hidden_senders.load(tmp_path) == []
    assert hidden_senders.hide(tmp_path, "  ") == 0
    assert hidden_senders.addresses(tmp_path) == set()


def test_unreadable_or_malformed_file_reads_as_empty_and_is_replaced(tmp_path: Path) -> None:
    path = tmp_path / "hidden_senders.json"
    for content in ("{not json", "42", '{"email": "a@example.com"}', '[{"email": "a@example.com"}, "junk"]'):
        path.write_text(content)
        assert hidden_senders.load(tmp_path) == []
    # Hiding over a broken file starts a fresh, valid list.
    assert hidden_senders.hide(tmp_path, "b@example.com") == 1
    assert hidden_senders.addresses(tmp_path) == {"b@example.com"}


def test_load_returns_most_recently_hidden_first(tmp_path: Path) -> None:
    (tmp_path / "hidden_senders.json").write_text(
        '[{"email": "old@example.com", "hidden_at": "2026-01-01T00:00:00"},'
        ' {"email": "new@example.com", "hidden_at": "2026-09-01T00:00:00"}]'
    )
    assert [s.email for s in hidden_senders.load(tmp_path)] == ["new@example.com", "old@example.com"]


def test_unhide_of_unknown_sender_keeps_the_list(tmp_path: Path) -> None:
    hidden_senders.hide(tmp_path, "a@example.com")
    assert hidden_senders.unhide(tmp_path, "nobody@example.com") == 1
    assert hidden_senders.addresses(tmp_path) == {"a@example.com"}
