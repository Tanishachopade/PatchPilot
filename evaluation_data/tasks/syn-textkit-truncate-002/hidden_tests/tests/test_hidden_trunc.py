from textkit.trunc import truncate


def test_result_fits_width():
    assert truncate("abcdefghij", 8) == "abcde..."


def test_custom_ellipsis():
    assert truncate("abcdef", 4, "~") == "abc~"


def test_exact_width_unchanged():
    assert truncate("abcd", 4) == "abcd"
