from textkit.slug import slugify


def test_collapses_runs():
    assert slugify("Hello,  World") == "hello-world"


def test_strips_edges():
    assert slugify("  !Hi there!  ") == "hi-there"


def test_custom_separator_collapses():
    assert slugify("a -- b", "_") == "a_b"


def test_plain_word():
    assert slugify("Python") == "python"


def test_empty():
    assert slugify("") == ""
