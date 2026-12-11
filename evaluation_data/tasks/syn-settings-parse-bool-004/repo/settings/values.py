"""Parse setting values from strings."""

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def parse_bool(value: str) -> bool:
    """Parse a boolean setting.

    Accepts 1/0, true/false, yes/no and on/off, in any case; surrounding
    whitespace is ignored. Raises ValueError for anything else.
    """
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(f"not a boolean: {value!r}")


def parse_int(value: str) -> int:
    """Parse an integer setting; surrounding whitespace is ignored."""
    return int(value.strip())
