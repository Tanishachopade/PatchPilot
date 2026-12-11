import pytest

from textkit.trunc import truncate


def test_short_text_unchanged():
    assert truncate("abc", 10) == "abc"


def test_width_too_small_raises():
    with pytest.raises(ValueError):
        truncate("abcdef", 2)
