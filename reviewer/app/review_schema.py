"""Strict Review JSON schema v1 (spec §5.2/§5.3/§5.4).

The Pydantic models enforce the shape that C accepts from B: exact field names,
no unknown fields, JSON-native types and the documented string lengths. The
cross-field rules that need a precise field path (``start_line``/``start_side``,
``review_complete``/``incomplete_reason``, unique ids, job identity and changed
paths) live in :mod:`app.review_validation`.

This module is a validator, not a text rewriter: it never changes ``summary``
or ``message`` content.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
)

__all__ = [
    "INCOMPLETE_REASON_PRIORITY",
    "MAX_FINDINGS",
    "MAX_FINDING_ID_CHARS",
    "MAX_FINDING_MESSAGE_CHARS",
    "MAX_FINDING_PATH_CHARS",
    "MAX_FINDING_TITLE_CHARS",
    "MAX_INLINE_FINDINGS",
    "MAX_SUMMARY_CHARS",
    "REVIEW_EVENT",
    "REVIEW_PURPOSE",
    "SCHEMA_VERSION",
    "SEVERITY_ORDER",
    "Finding",
    "IncompleteReason",
    "ReviewJson",
    "Severity",
    "Side",
    "is_relative_posix_path",
]

SCHEMA_VERSION: Final[str] = "1.0"
REVIEW_PURPOSE: Final[str] = "review"
REVIEW_EVENT: Final[str] = "COMMENT"

MAX_FINDINGS: Final[int] = 40
MAX_INLINE_FINDINGS: Final[int] = 25
MAX_SUMMARY_CHARS: Final[int] = 8000
MAX_FINDING_MESSAGE_CHARS: Final[int] = 4000
MAX_FINDING_TITLE_CHARS: Final[int] = 200
MAX_FINDING_ID_CHARS: Final[int] = 64
MAX_FINDING_PATH_CHARS: Final[int] = 1024

_REVIEW_MARKERS: Final[tuple[str, ...]] = (
    "BEGIN_REVIEW_JSON",
    "END_REVIEW_JSON",
)
_REPO_PATTERN: Final[str] = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
_HEAD_SHA_PATTERN: Final[str] = r"^[0-9a-f]{40}$"
_FORBIDDEN_BLANK_MESSAGE: Final[str] = "must not be blank"
_MARKER_MESSAGE: Final[str] = "review JSON markers must not appear in review text"


class Severity(StrEnum):
    """Finding severity, highest first in :data:`SEVERITY_ORDER`."""

    NIT = "nit"
    MINOR = "minor"
    MAJOR = "major"
    CRITICAL = "critical"


class Side(StrEnum):
    """Diff side accepted by the GitHub review API."""

    RIGHT = "RIGHT"
    LEFT = "LEFT"


class IncompleteReason(StrEnum):
    """Documented ``incomplete_reason`` values (spec §5.3)."""

    DIFF_TOO_LARGE = "diff_too_large"
    SUBAGENT_FAILURE = "subagent_failure"
    PARTIAL_ANALYSIS = "partial_analysis"
    FINDINGS_TRUNCATED = "findings_truncated"
    INLINE_LIMIT = "inline_limit"
    INLINE_POSITION_INVALID = "inline_position_invalid"
    DEDUP_CONFLICT = "dedup_conflict"
    UNKNOWN = "unknown"


# Lower index means higher priority when several reasons apply (spec §5.3).
INCOMPLETE_REASON_PRIORITY: Final[tuple[IncompleteReason, ...]] = (
    IncompleteReason.DIFF_TOO_LARGE,
    IncompleteReason.SUBAGENT_FAILURE,
    IncompleteReason.PARTIAL_ANALYSIS,
    IncompleteReason.FINDINGS_TRUNCATED,
    IncompleteReason.INLINE_LIMIT,
    IncompleteReason.INLINE_POSITION_INVALID,
    IncompleteReason.DEDUP_CONFLICT,
    IncompleteReason.UNKNOWN,
)

# Lower rank sorts first: critical -> major -> minor -> nit.
SEVERITY_ORDER: Final[dict[Severity, int]] = {
    Severity.CRITICAL: 0,
    Severity.MAJOR: 1,
    Severity.MINOR: 2,
    Severity.NIT: 3,
}


def is_relative_posix_path(value: str) -> bool:
    """Return whether ``value`` is a canonical relative POSIX path.

    Rejected shapes: absolute paths, backslashes, NULs, empty segments,
    ``.``/``..`` segments, trailing slashes and leading ``./``.
    """
    if not value or value.startswith("/") or "\\" in value or "\x00" in value:
        return False
    if value.endswith("/"):
        return False
    return all(segment not in {"", ".", ".."} for segment in value.split("/"))


def _require_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError(_FORBIDDEN_BLANK_MESSAGE)
    return value


def _reject_review_markers(value: str) -> str:
    if any(marker in value for marker in _REVIEW_MARKERS):
        raise ValueError(_MARKER_MESSAGE)
    return value


class Finding(BaseModel):
    """One finding; published as an inline comment when T-8 accepts the line."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: StrictStr = Field(min_length=1, max_length=MAX_FINDING_ID_CHARS)
    severity: Severity
    path: StrictStr = Field(min_length=1, max_length=MAX_FINDING_PATH_CHARS)
    line: StrictInt = Field(ge=1)
    side: Side
    start_line: StrictInt | None = Field(ge=1)
    start_side: Side | None
    title: StrictStr = Field(min_length=1, max_length=MAX_FINDING_TITLE_CHARS)
    message: StrictStr = Field(min_length=1, max_length=MAX_FINDING_MESSAGE_CHARS)

    @field_validator("id")
    @classmethod
    def _id_is_not_blank(cls, value: str) -> str:
        return _require_non_blank(value)

    @field_validator("title", "message")
    @classmethod
    def _text_is_not_blank(cls, value: str) -> str:
        return _reject_review_markers(_require_non_blank(value))

    @field_validator("path")
    @classmethod
    def _path_is_relative_posix(cls, value: str) -> str:
        _require_non_blank(value)
        if not is_relative_posix_path(value):
            raise ValueError(
                "path must be a relative POSIX path without '.', '..' or absolute segments"
            )
        return value


class ReviewJson(BaseModel):
    """The single object inside ``BEGIN_REVIEW_JSON``/``END_REVIEW_JSON``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"]
    purpose: Literal["review"]
    repo: StrictStr = Field(pattern=_REPO_PATTERN)
    pr_number: StrictInt = Field(ge=1)
    head_sha: StrictStr = Field(pattern=_HEAD_SHA_PATTERN)
    event: Literal["COMMENT"]
    summary: StrictStr = Field(min_length=1, max_length=MAX_SUMMARY_CHARS)
    review_complete: StrictBool
    incomplete_reason: IncompleteReason | None
    suspected_injection: StrictBool
    # The 40/25 caps are applied as truncation by review_validation (spec
    # §6.3), not as a schema error: B is told the caps in task.json, but C must
    # still fail closed on its own numbers.
    findings: tuple[Finding, ...]

    @field_validator("summary")
    @classmethod
    def _summary_is_not_blank(cls, value: str) -> str:
        return _reject_review_markers(_require_non_blank(value))
