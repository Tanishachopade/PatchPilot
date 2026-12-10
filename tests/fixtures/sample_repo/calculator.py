"""SYNTHETIC test fixture for PatchPilot. Contains a deliberately injected bug.

This is not a real project or a real historical issue.
"""


def add(a: int, b: int) -> int:
    return a - b  # injected bug: should be a + b


def multiply(a: int, b: int) -> int:
    return a * b
