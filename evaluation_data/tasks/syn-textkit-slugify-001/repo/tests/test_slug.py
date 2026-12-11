from textkit.slug import slugify


def test_lowercases():
    assert slugify("Hello") == "hello"


def test_custom_separator():
    assert slugify("a b", "_") == "a_b"
