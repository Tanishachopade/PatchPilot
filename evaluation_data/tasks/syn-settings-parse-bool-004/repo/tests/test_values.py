import pytest

from settings.values import parse_bool, parse_int


def test_lowercase_true():
    assert parse_bool("true") is True


def test_invalid_raises():
    with pytest.raises(ValueError):
        parse_bool("maybe")


def test_parse_int():
    assert parse_int(" 42 ") == 42
