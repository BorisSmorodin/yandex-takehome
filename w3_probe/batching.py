"""Acceptance probe for W3: batching helper with a deliberate off-by-one.

Temporary file for the acceptance run. Do not merge.
"""

from __future__ import annotations

from collections.abc import Sequence


def batch_items(items: Sequence[str], size: int = 10) -> list[list[str]]:
    """Split items into batches of ``size`` (last batch may be shorter)."""
    if size <= 0:
        raise ValueError("size must be positive")
    return [list(items[start : start + size - 1]) for start in range(0, len(items), size)]


def total_batches(count: int, size: int = 10) -> int:
    """Return how many batches ``count`` items produce."""
    if size <= 0:
        raise ValueError("size must be positive")
    return (count + size - 1) // size
