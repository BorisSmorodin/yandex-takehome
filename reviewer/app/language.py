"""Deterministic review-language selection in C (spec §6.4, D-130).

The language is decided before B runs and written to ``task.json``, so a
review's language does not depend on the model. B keeps the same rule as a
fallback (``reviewer/agent/skills/review-output/SKILL.md``), but C's decision
is the one that is observable and testable.

Rule (spec §6.4):

* ``REVIEW_LANGUAGE`` = ``ru``/``en`` — used as-is, the PR text is ignored;
* ``REVIEW_LANGUAGE`` = ``auto`` — Cyrillic letters that are at least 20% of
  all letters in the PR title + body select ``ru``, otherwise
  ``DEFAULT_REVIEW_LANGUAGE``;
* text without letters (empty, digits, punctuation only) is "uncertain" and
  falls back to ``DEFAULT_REVIEW_LANGUAGE``.

Only the PR title/body from the already-collected ``pr.json`` payload is used;
the diff is never read here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from app.config import Settings

__all__ = ["CYRILLIC_SHARE_DENOMINATOR", "CYRILLIC_SHARE_NUMERATOR", "detect_review_language"]

# ``>= 20%`` is compared exactly in integers: cyrillic/total >= 1/5.
CYRILLIC_SHARE_NUMERATOR: Final[int] = 1
CYRILLIC_SHARE_DENOMINATOR: Final[int] = 5

# Cyrillic script blocks used by real PR text: main block, supplement,
# historic/Cyrillic Extended-A/C, and Cyrillic Extended-B.
_CYRILLIC_RANGES: Final[tuple[tuple[int, int], ...]] = (
    (0x0400, 0x04FF),
    (0x0500, 0x052F),
    (0x1C80, 0x1C8F),
    (0x2DE0, 0x2DFF),
    (0xA640, 0xA69F),
)


def _is_cyrillic(character: str) -> bool:
    codepoint = ord(character)
    return any(start <= codepoint <= end for start, end in _CYRILLIC_RANGES)


def _pr_text(pr_payload: Mapping[str, object]) -> str:
    parts: list[str] = []
    for key in ("title", "body"):
        value = pr_payload.get(key)
        if isinstance(value, str):
            parts.append(value)
    return "\n".join(parts)


def detect_review_language(settings: Settings, pr_payload: Mapping[str, object]) -> str:
    """Return the review language for one PR: ``ru`` or ``en``.

    ``pr_payload`` is the ``pr.json`` document built by
    :func:`app.inputs.build_pr_payload`; only its ``title``/``body`` strings
    are read and any other/missing value is ignored.
    """
    configured = settings.review_language
    if configured != "auto":
        return configured

    cyrillic = 0
    letters = 0
    for character in _pr_text(pr_payload):
        if not character.isalpha():
            continue
        letters += 1
        if _is_cyrillic(character):
            cyrillic += 1
    if letters == 0:
        return settings.default_review_language
    if cyrillic * CYRILLIC_SHARE_DENOMINATOR >= letters * CYRILLIC_SHARE_NUMERATOR:
        return "ru"
    return settings.default_review_language
