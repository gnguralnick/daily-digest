from daily_digest import pr_cache
from daily_digest.testing import build_pr_card


def test_signature_changes_with_member_set() -> None:
    a = pr_cache.signature_for("o/r#1", ["m1", "m2"])
    same = pr_cache.signature_for("o/r#1", ["m2", "m1"])  # order-independent
    more = pr_cache.signature_for("o/r#1", ["m1", "m2", "m3"])
    assert a == same
    assert a != more


def test_save_and_load_roundtrip(tmp_path) -> None:
    card = build_pr_card()
    sig = pr_cache.signature_for(card.key, card.message_ids)
    pr_cache.save(tmp_path, {card.key: (sig, card)}, keep_keys={card.key})
    loaded = pr_cache.load(tmp_path)
    assert card.key in loaded
    got_sig, got_card = loaded[card.key]
    assert got_sig == sig
    assert got_card.title == card.title
    assert got_card.message_ids == card.message_ids


def test_save_prunes_to_keep_keys(tmp_path) -> None:
    keep = build_pr_card(key="o/r#1", number=1)
    drop = build_pr_card(key="o/r#2", number=2)
    mapping = {
        keep.key: (pr_cache.signature_for(keep.key, keep.message_ids), keep),
        drop.key: (pr_cache.signature_for(drop.key, drop.message_ids), drop),
    }
    pr_cache.save(tmp_path, mapping, keep_keys={keep.key})
    loaded = pr_cache.load(tmp_path)
    assert set(loaded) == {keep.key}


def test_load_missing_is_empty(tmp_path) -> None:
    assert pr_cache.load(tmp_path) == {}
