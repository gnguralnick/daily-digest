import json
from pathlib import Path

from daily_digest import raw_cache
from daily_digest.testing import build_digest_email


def test_roundtrip_prunes_to_keep_keys(tmp_path: Path) -> None:
    a = build_digest_email(message_id="a").raw
    b = build_digest_email(message_id="b").raw
    ka, kb = raw_cache.key("x@example.com", "a"), raw_cache.key("x@example.com", "b")
    raw_cache.save(tmp_path, {ka: a, kb: b}, keep_keys={ka})
    loaded = raw_cache.load(tmp_path)
    assert set(loaded) == {ka}
    assert loaded[ka].message_id == "a"


def test_missing_corrupt_and_old_version_read_as_empty(tmp_path: Path) -> None:
    assert raw_cache.load(tmp_path) == {}
    path = tmp_path / "raw_cache.json"
    path.write_text("{bad")
    assert raw_cache.load(tmp_path) == {}
    path.write_text(json.dumps({"version": raw_cache.VERSION - 1, "emails": {}}))
    assert raw_cache.load(tmp_path) == {}
    path.write_text(json.dumps({"version": raw_cache.VERSION, "emails": {"k": {"bogus": 1}}}))
    assert raw_cache.load(tmp_path) == {}
