from __future__ import annotations

from pathlib import Path

from src.infra import user_lexicon


def test_get_lexicon_user_message_returns_none_for_empty_lexicon(monkeypatch):
    monkeypatch.setattr(user_lexicon, "load_words", lambda: [])

    assert user_lexicon.get_lexicon_user_message() is None


def test_malformed_reload_preserves_last_known_good(monkeypatch, tmp_path: Path):
    lexicon_path = tmp_path / "user_lexicon.yaml"
    lexicon_path.write_text("words:\n  - CapsWriter\n", encoding="utf-8")
    monkeypatch.setattr(user_lexicon, "_lexicon_path", lambda: lexicon_path)
    monkeypatch.setattr(user_lexicon, "_lexicon_cache", None)
    monkeypatch.setattr(user_lexicon, "_lexicon_degraded", False)

    assert user_lexicon.load_words() == ["CapsWriter"]
    lexicon_path.write_text("words: [", encoding="utf-8")
    assert user_lexicon.load_words() == ["CapsWriter"]

    lexicon_path.write_text("words:\n  - TSF\n", encoding="utf-8")
    assert user_lexicon.load_words() == ["TSF"]
    assert user_lexicon._lexicon_degraded is False
