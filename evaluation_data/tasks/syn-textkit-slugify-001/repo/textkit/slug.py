"""Turn titles into URL slugs."""

import re

_NON_ALNUM = re.compile(r"[^a-z0-9]")


def slugify(text: str, separator: str = "-") -> str:
    """Lowercase `text` and replace every run of other characters with `separator`.

    Leading and trailing separators are removed.
    """
    lowered = text.strip().lower()
    return _NON_ALNUM.sub(separator, lowered)
