from intervals import merge


def test_touching_intervals_merge():
    assert merge([(1, 2), (2, 3)]) == [(1, 3)]


def test_chain_of_touching():
    assert merge([(5, 6), (1, 2), (2, 5)]) == [(1, 6)]


def test_empty():
    assert merge([]) == []


def test_nested():
    assert merge([(1, 10), (2, 3)]) == [(1, 10)]
