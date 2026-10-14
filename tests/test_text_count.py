import pytest

from src.infra.text_count import count_input_units


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        (" ，。！？ \n\t", 0),
        ("Hello world!", 2),
        ("你好，Hello world!", 4),
        ("中文English混排", 5),
        ("I can't use a state-of-the-art model.", 6),
        ("こんにちは世界", 7),
        ("한국어", 3),
        ("한국어", 3),
        ("𠀀葛\U000e0100", 2),
        ("cafe\u0301 café", 2),
        ("ＡＢＣ　１２３ 中文", 4),
        ("Hello👨‍👩‍👧‍👦world", 2),
    ],
)
def test_count_input_units(text: str, expected: int) -> None:
    assert count_input_units(text) == expected
