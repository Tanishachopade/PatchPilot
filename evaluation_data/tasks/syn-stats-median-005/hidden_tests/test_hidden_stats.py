from stats import median


def test_median_even():
    assert median([4, 1, 3, 2]) == 2.5


def test_median_two():
    assert median([1, 2]) == 1.5


def test_median_odd_unsorted():
    assert median([9, 1, 5]) == 5
