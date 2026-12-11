import pytest

from stats import mean, median


def test_mean():
    assert mean([1, 2, 3]) == 2


def test_median_odd():
    assert median([3, 1, 2]) == 2


def test_median_empty_raises():
    with pytest.raises(ValueError):
        median([])
