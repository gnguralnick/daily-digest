from pathlib import Path

from daily_digest import reading_list


def _item(url: str, title: str = "T") -> dict:
    return {"url": url, "title": title, "source": "src"}


def test_add_and_load(tmp_path: Path) -> None:
    reading_list.add(tmp_path, [_item("https://a.co", "Article A")])
    items = reading_list.load(tmp_path)
    assert len(items) == 1
    assert items[0].url == "https://a.co"
    assert items[0].title == "Article A"
    assert items[0].added_day  # populated


def test_add_dedups_by_url(tmp_path: Path) -> None:
    reading_list.add(tmp_path, [_item("https://a.co")])
    count = reading_list.add(tmp_path, [_item("https://a.co", "different title")])
    assert count == 1
    assert reading_list.load(tmp_path)[0].title == "T"  # first write wins


def test_add_skips_blank_urls(tmp_path: Path) -> None:
    count = reading_list.add(tmp_path, [{"url": "", "title": "x"}, {"url": "  ", "title": "y"}])
    assert count == 0


def test_remove(tmp_path: Path) -> None:
    reading_list.add(tmp_path, [_item("https://a.co"), _item("https://b.co")])
    count = reading_list.remove(tmp_path, "https://a.co")
    assert count == 1
    assert [i.url for i in reading_list.load(tmp_path)] == ["https://b.co"]


def test_add_event_kind_carries_subtitle(tmp_path: Path) -> None:
    reading_list.add(tmp_path, [
        {"url": "https://e.co", "title": "Launch party", "source": "Acme",
         "kind": "event", "subtitle": "Jul 22 · SF"},
    ])
    item = reading_list.load(tmp_path)[0]
    assert item.kind == "event"
    assert item.subtitle == "Jul 22 · SF"


def test_add_dedups_within_kind_but_keeps_kinds_distinct(tmp_path: Path) -> None:
    # Same URL under two kinds are two items; a repeat within a kind is one.
    reading_list.add(tmp_path, [{"url": "https://x.co", "title": "A", "kind": "article"}])
    reading_list.add(tmp_path, [{"url": "https://x.co", "title": "E", "kind": "event"}])
    count = reading_list.add(tmp_path, [{"url": "https://x.co", "title": "A2", "kind": "article"}])
    assert count == 2
    kinds = sorted(i.kind for i in reading_list.load(tmp_path))
    assert kinds == ["article", "event"]


def test_remove_by_kind_leaves_other_kind(tmp_path: Path) -> None:
    reading_list.add(tmp_path, [{"url": "https://x.co", "title": "A", "kind": "article"}])
    reading_list.add(tmp_path, [{"url": "https://x.co", "title": "E", "kind": "event"}])
    reading_list.remove(tmp_path, "https://x.co", "event")
    remaining = reading_list.load(tmp_path)
    assert len(remaining) == 1
    assert remaining[0].kind == "article"


def test_clear_by_kind_leaves_other_kind(tmp_path: Path) -> None:
    reading_list.add(tmp_path, [
        {"url": "https://a1.co", "title": "A1", "kind": "article"},
        {"url": "https://a2.co", "title": "A2", "kind": "article"},
        {"url": "https://e1.co", "title": "E1", "kind": "event"},
    ])
    remaining = reading_list.clear(tmp_path, "article")
    assert remaining == 1
    kept = reading_list.load(tmp_path)
    assert [i.kind for i in kept] == ["event"]


def test_add_carries_content_html_for_email_articles(tmp_path: Path) -> None:
    # An article whose text is the email body carries its own HTML; it round-trips.
    reading_list.add(tmp_path, [
        {"url": "https://mail.google.com/#m1", "title": "Essay", "source": "Noema",
         "content_html": "<h1>Essay</h1><p>Body</p>"},
    ])
    item = reading_list.load(tmp_path)[0]
    assert item.content_html == "<h1>Essay</h1><p>Body</p>"


def test_add_defaults_content_html_to_empty(tmp_path: Path) -> None:
    reading_list.add(tmp_path, [_item("https://a.co")])
    assert reading_list.load(tmp_path)[0].content_html == ""


def test_load_missing_returns_empty(tmp_path: Path) -> None:
    assert reading_list.load(tmp_path) == []


def test_load_corrupt_returns_empty(tmp_path: Path) -> None:
    (tmp_path / "reading_list.json").write_text("{not json")
    assert reading_list.load(tmp_path) == []


def test_add_keeps_the_email_sender(tmp_path: Path) -> None:
    sender = {"name": "Jack London", "email": "jack@x.co", "subject": "NYT piece",
              "gmail_url": "https://mail.google.com/#m1", "is_newsletter": False}
    reading_list.add(tmp_path, [{**_item("https://a.co"), "sender": sender}])
    reading_list.add(tmp_path, [_item("https://b.co")])
    by_url = {i.url: i for i in reading_list.load(tmp_path)}
    assert by_url["https://a.co"].sender is not None
    assert by_url["https://a.co"].sender.name == "Jack London"
    assert by_url["https://a.co"].sender.gmail_url == "https://mail.google.com/#m1"
    assert by_url["https://b.co"].sender is None
