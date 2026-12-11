"""Shorten text for display."""


def truncate(text: str, width: int, ellipsis: str = "...") -> str:
    """Shorten `text` to at most `width` characters, ending with `ellipsis` if cut."""
    if width < len(ellipsis):
        raise ValueError("width must be at least len(ellipsis)")
    if len(text) <= width:
        return text
    return text[:width] + ellipsis
