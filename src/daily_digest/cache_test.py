from pathlib import Path

from daily_digest import cache
from daily_digest.models import PROCESSED_VERSION, Category, ProcessedEmail


def _p(summary: str = "s") -> ProcessedEmail:
    return ProcessedEmail(category=Category.READING, summary=summary, version=PROCESSED_VERSION)


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    cache.save(tmp_path, {"m1": _p("one"), "m2": _p("two")}, keep_ids={"m1", "m2"})
    loaded = cache.load(tmp_path)
    assert set(loaded) == {"m1", "m2"}
    assert loaded["m1"].summary == "one"


def test_save_prunes_to_keep_ids(tmp_path: Path) -> None:
    # m2 is no longer unread -> it should be dropped from the persisted cache.
    cache.save(tmp_path, {"m1": _p(), "m2": _p()}, keep_ids={"m1"})
    assert set(cache.load(tmp_path)) == {"m1"}


def test_load_missing_returns_empty(tmp_path: Path) -> None:
    assert cache.load(tmp_path) == {}


def test_load_corrupt_returns_empty(tmp_path: Path) -> None:
    (tmp_path / "processed_cache.json").write_text("{bad json")
    assert cache.load(tmp_path) == {}


def test_load_drops_reads_made_by_an_older_prompt(tmp_path: Path) -> None:
    # A read from before the sectioned layout lacks its one-line gist and groups,
    # so it is re-processed instead of shown half-empty.
    old = ProcessedEmail(category=Category.READING, summary="old")
    cache.save(tmp_path, {"old": old, "new": _p()}, keep_ids={"old", "new"})
    assert set(cache.load(tmp_path)) == {"new"}
