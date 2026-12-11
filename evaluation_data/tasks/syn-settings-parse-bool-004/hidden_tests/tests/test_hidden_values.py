import pytest

from settings.values import parse_bool


def test_mixed_case():
    assert parse_bool("True") is True
    assert parse_bool("FALSE") is False
    assert parse_bool("Yes") is True


def test_whitespace():
    assert parse_bool(" on ") is True
    assert parse_bool("0\n") is False


def test_invalid_still_raises():
    for bad in ("maybe", "", "2"):
        with pytest.raises(ValueError):
            parse_bool(bad)
