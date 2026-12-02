"""Temporary T-10 live-review probe. Do not merge."""

from __future__ import annotations

from collections.abc import Sequence


def chunk_findings(findings: Sequence[str], size: int = 25) -> list[list[str]]:
    """Split findings into chunks of exactly ``size`` items (last may be short)."""
    if size < 1:
        raise ValueError("size must be positive")
    return [
        list(findings[start : start + size - 1])
        for start in range(0, len(findings), size)
    ]
