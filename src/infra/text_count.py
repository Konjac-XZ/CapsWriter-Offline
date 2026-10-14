"""Count CJK characters individually and other text by word groups."""

import regex


_GRAPHEMES = regex.compile(r"\X")
_CJK = regex.compile(r"[\p{scx=Han}\p{scx=Hiragana}\p{scx=Katakana}\p{scx=Hangul}]")
_CONTENT = regex.compile(r"[\p{L}\p{N}]")
_WORDS = regex.compile(
    r"[\p{L}\p{N}][\p{L}\p{N}\p{M}]*(?:['’\-][\p{L}\p{N}][\p{L}\p{N}\p{M}]*)*"
)


def count_input_units(text: str) -> int:
    """Ignore punctuation/space; keep contractions and hyphenated words together.

    CJK grapheme clusters count once, including decomposed Hangul and ideographs
    with variation selectors. Numbers and non-CJK words count as word groups.
    """
    count = 0
    word_text: list[str] = []
    for match in _GRAPHEMES.finditer(text):
        character = match.group()
        if _CJK.search(character) and _CONTENT.search(character):
            count += sum(1 for _ in _WORDS.finditer("".join(word_text))) + 1
            word_text.clear()
        else:
            word_text.append(character)
    return count + sum(1 for _ in _WORDS.finditer("".join(word_text)))
