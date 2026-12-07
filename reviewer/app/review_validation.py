"""Review JSON extraction, strict validation and one-repair contract (T-7).

Pipeline implemented here (spec §5.2-§5.5, §6.3, §7.5, §8.3):

1. ``extract_review_json`` takes the last complete
   ``BEGIN_REVIEW_JSON``/``END_REVIEW_JSON`` block from the final assistant
   text; text outside the block is ignored. A missing or unclosed block, an
   empty block, invalid JSON and a non-object root are typed validation errors.
   Multiple complete blocks are accepted: the last one wins and the counts are
   metadata for logs (spec §5.5, D-097).
2. ``ReviewJson`` enforces the strict v1 schema (no unknown fields, exact
   types, lengths and enums).
3. ``validate_review_response`` checks the job identity (repo, PR, head SHA,
   event, purpose), the finding paths against the PR diff and the cross-field
   rules; it then sorts, de-duplicates and truncates findings by the severity
   caps without rewriting ``summary`` or ``message``.
4. Any failure produces a concise ``RepairRequest`` with safe field/reason
   entries. This module never starts B: T-9 executes at most one repair run
   with the same read-only checkout/input, and calls back with
   ``repair_attempts=1`` so a second failure is terminal.

Security invariants:

* validation issues and the repair prompt never contain the raw assistant
  text, JSON values, diff content, secrets or PII — only sanitized field paths,
  short static/validator reasons and stable codes;
* unknown JSON keys are reported as ``<unexpected>``, so a secret-like key name
  cannot leak into errors or logs;
* logs contain only stable codes and counters.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from pydantic import ValidationError

from app.config import Settings
from app.review_schema import (
    INCOMPLETE_REASON_PRIORITY,
    MAX_FINDING_MESSAGE_CHARS,
    MAX_FINDING_TITLE_CHARS,
    MAX_FINDINGS,
    MAX_INLINE_FINDINGS,
    MAX_SUMMARY_CHARS,
    SEVERITY_ORDER,
    Finding,
    IncompleteReason,
    ReviewJson,
    Severity,
    Side,
)

logger = logging.getLogger(__name__)

BEGIN_MARKER: Final[str] = "BEGIN_REVIEW_JSON"
END_MARKER: Final[str] = "END_REVIEW_JSON"
MAX_REPAIR_ATTEMPTS: Final[int] = 1
MAX_REPAIR_ISSUES: Final[int] = 25
MAX_REPAIR_PROMPT_CHARS: Final[int] = 4000
_MAX_ISSUE_REASON_CHARS: Final[int] = 300

_CONTEXT_REPO_PATTERN: Final[str] = r"^[a-z0-9_.-]+/[a-z0-9_.-]+$"
_CONTEXT_SHA_PATTERN: Final[str] = r"^[0-9a-f]{40}$"

_TOP_LEVEL_FIELDS: Final[frozenset[str]] = frozenset(ReviewJson.model_fields)
_FINDING_FIELDS: Final[frozenset[str]] = frozenset(Finding.model_fields)

_REPAIR_INTRO: Final[str] = (
    "The previous assistant response did not satisfy the review JSON contract. "
    "Do not repeat the previous answer and do not explain the errors. "
    "Return one corrected response now."
)
_REPAIR_RULES: Final[str] = (
    "Required output:\n"
    "- exactly one complete block: BEGIN_REVIEW_JSON ... END_REVIEW_JSON;\n"
    "- one JSON object inside the block, no comments, no trailing commas and no code fence;\n"
    "- only documented fields; include start_line and start_side and use null when unused;\n"
    "- copy repo, pr_number, head_sha and event from /workspace/input/task.json; "
    'purpose is exactly "review";\n'
    "- use the same read-only files under /workspace/input and /workspace/repo;\n"
    "- every finding path must be a changed file in /workspace/input/diff.patch;\n"
    "- no second block and no partial copy of the object."
)
_REPAIR_TAIL: Final[str] = (
    "Fix every listed error and keep review content that is already valid. "
    "Do not put raw JSON, validation errors or internal field names in summary or message."
)


class ReviewErrorCode(StrEnum):
    """Stable top-level failure codes returned to the worker/T-9."""

    MISSING_BLOCK = "review_json_missing"
    INCOMPLETE_BLOCK = "review_json_incomplete"
    EMPTY_BLOCK = "review_json_empty"
    INVALID_JSON = "review_json_invalid"
    NOT_OBJECT = "review_json_not_object"
    SCHEMA_INVALID = "review_schema_invalid"
    CONTEXT_MISMATCH = "review_context_mismatch"
    PATH_NOT_IN_DIFF = "review_path_not_in_diff"


class IssueCode(StrEnum):
    """Stable per-issue codes used in evidence and the repair prompt."""

    MISSING_BLOCK = "block_missing"
    INCOMPLETE_BLOCK = "block_incomplete"
    EMPTY_BLOCK = "block_empty"
    INVALID_JSON = "json_invalid"
    NOT_OBJECT = "json_not_object"
    SCHEMA_INVALID = "schema_invalid"
    CONTEXT_MISMATCH = "context_mismatch"
    PATH_NOT_IN_DIFF = "path_not_in_diff"
    DUPLICATE_ID = "duplicate_id"
    RANGE_INVALID = "finding_range_invalid"
    INCOMPLETE_REASON_INVALID = "incomplete_reason_invalid"


@dataclass(frozen=True)
class ReviewContext:
    """The job values a review must match; contains no secrets."""

    repo: str
    pr_number: int
    head_sha: str
    event: str = "COMMENT"
    purpose: str = "review"

    def __post_init__(self) -> None:
        if re.fullmatch(_CONTEXT_REPO_PATTERN, self.repo) is None:
            raise ValueError("repo must be a lowercase owner/name")
        if (
            not isinstance(self.pr_number, int)
            or isinstance(self.pr_number, bool)
            or self.pr_number < 1
        ):
            raise ValueError("pr_number must be a positive integer")
        if re.fullmatch(_CONTEXT_SHA_PATTERN, self.head_sha) is None:
            raise ValueError("head_sha must be 40 lowercase hex characters")
        if not self.event.strip() or not self.purpose.strip():
            raise ValueError("event and purpose must not be blank")


@dataclass(frozen=True)
class ReviewCaps:
    """Finding and text caps; values are clamped to the spec §6.3 §5.4 maxima.

    The defaults are the schema constants; D-133 makes the same values
    configurable and applies them on the validation path. A configured value
    below the default tightens validation; a value above the default cannot
    raise the schema's hard maximum.
    """

    max_findings: int = MAX_FINDINGS
    max_inline_findings: int = MAX_INLINE_FINDINGS
    max_summary_chars: int = MAX_SUMMARY_CHARS
    max_finding_message_chars: int = MAX_FINDING_MESSAGE_CHARS
    max_finding_title_chars: int = MAX_FINDING_TITLE_CHARS

    def normalized(self) -> ReviewCaps:
        return ReviewCaps(
            max_findings=_clamp(self.max_findings, MAX_FINDINGS, minimum=0),
            max_inline_findings=_clamp(
                self.max_inline_findings,
                MAX_INLINE_FINDINGS,
                minimum=0,
            ),
            max_summary_chars=_clamp(self.max_summary_chars, MAX_SUMMARY_CHARS, minimum=1),
            max_finding_message_chars=_clamp(
                self.max_finding_message_chars,
                MAX_FINDING_MESSAGE_CHARS,
                minimum=1,
            ),
            max_finding_title_chars=_clamp(
                self.max_finding_title_chars,
                MAX_FINDING_TITLE_CHARS,
                minimum=1,
            ),
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> ReviewCaps:
        return cls(
            max_findings=settings.max_findings,
            max_inline_findings=settings.max_inline_findings,
            max_summary_chars=settings.max_summary_chars,
            max_finding_message_chars=settings.max_finding_message_chars,
            max_finding_title_chars=settings.max_finding_title_chars,
        ).normalized()


def _clamp(value: int, ceiling: int, *, minimum: int) -> int:
    return min(max(int(value), minimum), ceiling)


@dataclass(frozen=True)
class ValidationIssue:
    """One safe, structured validation error."""

    code: IssueCode
    field: str | None
    reason: str

    def describe(self) -> str:
        location = f"{self.field}: " if self.field else ""
        return f"{location}{self.reason} [{self.code.value}]"


@dataclass(frozen=True)
class ExtractedReview:
    """The last complete JSON block and marker statistics from one response."""

    raw_json: str
    complete_blocks: int
    begin_markers: int


class ReviewJsonExtractionError(Exception):
    """Typed extraction failure; the message is safe to log and repair."""

    def __init__(self, code: ReviewErrorCode, issue_code: IssueCode, message: str) -> None:
        self.code = code
        self.issue_code = issue_code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class RepairRequest:
    """A bounded repair instruction for one additional B run."""

    attempt: int
    max_attempts: int
    error_code: ReviewErrorCode
    prompt: str
    issues: tuple[ValidationIssue, ...]


@dataclass(frozen=True)
class NormalizedReview:
    """A valid review after sorting, de-duplication and cap truncation."""

    review: ReviewJson
    received_findings: int
    kept_findings: int
    dropped_exact_duplicates: int
    dropped_conflicts: int
    dropped_by_findings_cap: int
    dropped_by_inline_cap: int
    complete_blocks: int
    begin_markers: int


@dataclass(frozen=True)
class ReviewValidationResult:
    """Outcome of validating one final B response."""

    ok: bool
    error_code: ReviewErrorCode | None
    issues: tuple[ValidationIssue, ...]
    normalized: NormalizedReview | None
    repair: RepairRequest | None
    complete_blocks: int
    begin_markers: int

    @property
    def review(self) -> ReviewJson | None:
        return self.normalized.review if self.normalized is not None else None

    @property
    def terminal(self) -> bool:
        return not self.ok and self.repair is None


def extract_review_json(final_text: str) -> ExtractedReview:
    """Extract the last complete review block, per spec §5.5/D-097.

    A complete block starts at a ``BEGIN`` marker that has an ``END`` marker
    after it. The last such ``BEGIN`` wins: a marker in prose or an unclosed
    first attempt is ignored. Multiple complete blocks are accepted; the count
    is metadata for logs, while the last block is the one that is validated.
    """
    begins = _marker_positions(final_text, BEGIN_MARKER)
    if not begins:
        raise ReviewJsonExtractionError(
            ReviewErrorCode.MISSING_BLOCK,
            IssueCode.MISSING_BLOCK,
            "no BEGIN_REVIEW_JSON block was found",
        )
    ends = _marker_positions(final_text, END_MARKER)
    last_begin = next(
        (position for position in reversed(begins) if any(end > position for end in ends)),
        None,
    )
    if last_begin is None:
        raise ReviewJsonExtractionError(
            ReviewErrorCode.INCOMPLETE_BLOCK,
            IssueCode.INCOMPLETE_BLOCK,
            "BEGIN_REVIEW_JSON is not closed by END_REVIEW_JSON",
        )
    block_end = next(end for end in ends if end > last_begin)
    raw_json = final_text[last_begin + len(BEGIN_MARKER) : block_end].strip()
    if not raw_json:
        raise ReviewJsonExtractionError(
            ReviewErrorCode.EMPTY_BLOCK,
            IssueCode.EMPTY_BLOCK,
            "the review JSON block is empty",
        )
    return ExtractedReview(
        raw_json=raw_json,
        complete_blocks=_complete_block_count(begins, ends),
        begin_markers=len(begins),
    )


def _marker_positions(text: str, marker: str) -> list[int]:
    positions: list[int] = []
    start = 0
    while True:
        index = text.find(marker, start)
        if index < 0:
            return positions
        positions.append(index)
        start = index + len(marker)


def _complete_block_count(begins: Sequence[int], ends: Sequence[int]) -> int:
    """Count BEGIN markers whose next marker is an END (diagnostic metadata)."""
    events = sorted([(position, 0) for position in begins] + [(position, 1) for position in ends])
    count = 0
    index = 0
    while index + 1 < len(events):
        if events[index][1] == 0 and events[index + 1][1] == 1:
            count += 1
            index += 2
        else:
            index += 1
    return count


def _complete_blocks_in_text(text: str) -> int:
    return _complete_block_count(
        _marker_positions(text, BEGIN_MARKER),
        _marker_positions(text, END_MARKER),
    )


def validate_review_response(
    final_text: str,
    *,
    context: ReviewContext,
    changed_paths: Collection[str],
    caps: ReviewCaps | None = None,
    allow_repair: bool = True,
    repair_attempts: int = 0,
) -> ReviewValidationResult:
    """Validate one final B response and prepare at most one repair.

    ``repair_attempts`` is the number of repairs already performed for this
    run. With the default ``MAX_REPAIR_ATTEMPTS = 1`` a second failure returns
    ``repair=None`` and ``terminal=True`` for T-9 to fail the run closed.
    This function never calls B.
    """
    effective_caps = (caps if caps is not None else ReviewCaps()).normalized()
    expected_paths = frozenset(changed_paths)
    repair_budget = max(int(repair_attempts), 0)

    try:
        extracted = extract_review_json(final_text)
    except ReviewJsonExtractionError as exc:
        issue = ValidationIssue(code=exc.issue_code, field=None, reason=exc.message)
        return _failure(
            exc.code,
            [issue],
            complete_blocks=_complete_blocks_in_text(final_text),
            begin_markers=final_text.count(BEGIN_MARKER),
            allow_repair=allow_repair,
            repair_attempts=repair_budget,
        )

    issues: list[ValidationIssue] = []
    try:
        payload = json.loads(extracted.raw_json)
    except json.JSONDecodeError as exc:
        issues.append(
            ValidationIssue(
                code=IssueCode.INVALID_JSON,
                field=None,
                reason=f"invalid JSON at line {exc.lineno} column {exc.colno}",
            )
        )
        return _failure(
            ReviewErrorCode.INVALID_JSON,
            issues,
            complete_blocks=extracted.complete_blocks,
            begin_markers=extracted.begin_markers,
            allow_repair=allow_repair,
            repair_attempts=repair_budget,
        )

    if not isinstance(payload, dict):
        issues.append(
            ValidationIssue(
                code=IssueCode.NOT_OBJECT,
                field=None,
                reason="the JSON block must contain one object",
            )
        )
        return _failure(
            ReviewErrorCode.NOT_OBJECT,
            issues,
            complete_blocks=extracted.complete_blocks,
            begin_markers=extracted.begin_markers,
            allow_repair=allow_repair,
            repair_attempts=repair_budget,
        )

    try:
        review = ReviewJson.model_validate(payload)
    except ValidationError as exc:
        issues.extend(_schema_issues(exc))
        return _failure(
            ReviewErrorCode.SCHEMA_INVALID,
            issues,
            complete_blocks=extracted.complete_blocks,
            begin_markers=extracted.begin_markers,
            allow_repair=allow_repair,
            repair_attempts=repair_budget,
        )

    issues.extend(_finding_range_issues(review))
    issues.extend(_completeness_issues(review))
    issues.extend(_duplicate_id_issues(review))
    issues.extend(_context_issues(review, context))
    issues.extend(_path_issues(review, expected_paths))
    issues.extend(_configured_length_issues(review, effective_caps))
    if issues:
        return _failure(
            _primary_error(issues),
            issues,
            complete_blocks=extracted.complete_blocks,
            begin_markers=extracted.begin_markers,
            allow_repair=allow_repair,
            repair_attempts=repair_budget,
        )

    normalized = _normalize(review, effective_caps, extracted)
    logger.info(
        "review_validation_ok received=%s kept=%s exact_duplicates=%s conflicts=%s "
        "findings_cap_dropped=%s inline_cap_dropped=%s incomplete=%s "
        "complete_blocks=%s begin_markers=%s",
        normalized.received_findings,
        normalized.kept_findings,
        normalized.dropped_exact_duplicates,
        normalized.dropped_conflicts,
        normalized.dropped_by_findings_cap,
        normalized.dropped_by_inline_cap,
        normalized.review.incomplete_reason.value
        if normalized.review.incomplete_reason is not None
        else "none",
        normalized.complete_blocks,
        normalized.begin_markers,
    )
    return ReviewValidationResult(
        ok=True,
        error_code=None,
        issues=(),
        normalized=normalized,
        repair=None,
        complete_blocks=extracted.complete_blocks,
        begin_markers=extracted.begin_markers,
    )


def build_repair_request(
    issues: Sequence[ValidationIssue],
    *,
    error_code: ReviewErrorCode,
    attempt: int = 1,
) -> RepairRequest:
    """Build a bounded repair prompt from safe validation issues.

    The static rules are always present. Issue lines are added until the prompt
    budget is reached; the remaining issues stay in ``RepairRequest.issues``
    and are summarized by a count so the prompt cannot grow with B's output.
    """
    header = "\n".join([_REPAIR_INTRO, "", _REPAIR_RULES, "", "Validation errors:"])
    footer = "\n".join(["", _REPAIR_TAIL])
    issue_lines: list[str] = []
    shown = 0
    for issue in issues[:MAX_REPAIR_ISSUES]:
        line = f"{shown + 1}. {issue.describe()}"
        candidate = "\n".join([header, *issue_lines, line, footer])
        if len(candidate) > MAX_REPAIR_PROMPT_CHARS and shown > 0:
            break
        issue_lines.append(line)
        shown += 1
    remaining = len(issues) - shown
    if remaining > 0:
        issue_lines.append(f"... {remaining} more validation errors not shown.")
    prompt = "\n".join([header, *issue_lines, footer])
    if len(prompt) > MAX_REPAIR_PROMPT_CHARS:
        # Defensive bound for a pathologically long static header/issue reason.
        prompt = prompt[:MAX_REPAIR_PROMPT_CHARS].rstrip() + "\n..."
    return RepairRequest(
        attempt=attempt,
        max_attempts=MAX_REPAIR_ATTEMPTS,
        error_code=error_code,
        prompt=prompt,
        issues=tuple(issues),
    )


def _failure(
    error_code: ReviewErrorCode,
    issues: Sequence[ValidationIssue],
    *,
    complete_blocks: int,
    begin_markers: int,
    allow_repair: bool,
    repair_attempts: int,
) -> ReviewValidationResult:
    repair: RepairRequest | None = None
    if allow_repair and repair_attempts < MAX_REPAIR_ATTEMPTS:
        repair = build_repair_request(
            issues,
            error_code=error_code,
            attempt=repair_attempts + 1,
        )
    logger.info(
        "review_validation_failed code=%s issues=%s repair=%s complete_blocks=%s begin_markers=%s",
        error_code.value,
        len(issues),
        repair is not None,
        complete_blocks,
        begin_markers,
    )
    return ReviewValidationResult(
        ok=False,
        error_code=error_code,
        issues=tuple(issues),
        normalized=None,
        repair=repair,
        complete_blocks=complete_blocks,
        begin_markers=begin_markers,
    )


def _schema_issues(exc: ValidationError) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for error in exc.errors(include_input=False, include_url=False, include_context=False):
        loc = error.get("loc", ())
        field = _safe_field(loc)
        reason = _sanitize_reason(error.get("msg", "invalid value"))
        if error.get("type") == "extra_forbidden":
            reason = "extra field is not allowed"
        issues.append(ValidationIssue(code=IssueCode.SCHEMA_INVALID, field=field, reason=reason))
    return issues


def _safe_field(loc: Sequence[object]) -> str | None:
    """Render a Pydantic location without echoing unknown/user-controlled keys."""
    if not loc:
        return None
    parts: list[str] = []
    for index, raw in enumerate(loc):
        if index == 0:
            if isinstance(raw, str) and raw in _TOP_LEVEL_FIELDS:
                parts.append(raw)
            else:
                parts.append("<unexpected>")
        elif (
            index == 1
            and parts[0] == "findings"
            and isinstance(raw, int)
            and not isinstance(raw, bool)
        ):
            parts.append(f"[{raw}]")
        elif (
            index == 2
            and len(parts) == 2
            and parts[0] == "findings"
            and isinstance(raw, str)
            and raw in _FINDING_FIELDS
        ):
            parts.append(f".{raw}")
        else:
            parts.append("<unexpected>")
    return "".join(parts)


def _sanitize_reason(reason: object) -> str:
    text = " ".join(str(reason).split())
    if not text:
        return "invalid value"
    return text[:_MAX_ISSUE_REASON_CHARS]


def _finding_range_issues(review: ReviewJson) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for index, finding in enumerate(review.findings):
        prefix = f"findings[{index}]"
        if finding.start_line is None:
            if finding.start_side is not None:
                issues.append(
                    ValidationIssue(
                        code=IssueCode.RANGE_INVALID,
                        field=f"{prefix}.start_side",
                        reason="must be null when start_line is null",
                    )
                )
            continue
        if finding.start_side is None:
            issues.append(
                ValidationIssue(
                    code=IssueCode.RANGE_INVALID,
                    field=f"{prefix}.start_side",
                    reason="is required when start_line is set",
                )
            )
        elif finding.start_side != finding.side:
            issues.append(
                ValidationIssue(
                    code=IssueCode.RANGE_INVALID,
                    field=f"{prefix}.start_side",
                    reason="must equal side in review schema v1",
                )
            )
        if finding.start_line > finding.line:
            issues.append(
                ValidationIssue(
                    code=IssueCode.RANGE_INVALID,
                    field=f"{prefix}.start_line",
                    reason="must be less than or equal to line",
                )
            )
    return issues


def _completeness_issues(review: ReviewJson) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if review.review_complete and review.incomplete_reason is not None:
        issues.append(
            ValidationIssue(
                code=IssueCode.INCOMPLETE_REASON_INVALID,
                field="incomplete_reason",
                reason="must be null when review_complete is true",
            )
        )
    if not review.review_complete and review.incomplete_reason is None:
        issues.append(
            ValidationIssue(
                code=IssueCode.INCOMPLETE_REASON_INVALID,
                field="incomplete_reason",
                reason="is required when review_complete is false",
            )
        )
    return issues


def _duplicate_id_issues(review: ReviewJson) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    seen: set[str] = set()
    for index, finding in enumerate(review.findings):
        if finding.id in seen:
            issues.append(
                ValidationIssue(
                    code=IssueCode.DUPLICATE_ID,
                    field=f"findings[{index}].id",
                    reason="id is not unique within the review",
                )
            )
        else:
            seen.add(finding.id)
    return issues


def _context_issues(review: ReviewJson, context: ReviewContext) -> list[ValidationIssue]:
    checks: tuple[tuple[str, object, object], ...] = (
        ("repo", review.repo, context.repo),
        ("pr_number", review.pr_number, context.pr_number),
        ("head_sha", review.head_sha, context.head_sha),
        ("event", review.event, context.event),
        ("purpose", review.purpose, context.purpose),
    )
    return [
        ValidationIssue(
            code=IssueCode.CONTEXT_MISMATCH,
            field=field,
            reason="does not match the job",
        )
        for field, actual, expected in checks
        if actual != expected
    ]


def _path_issues(review: ReviewJson, changed_paths: frozenset[str]) -> list[ValidationIssue]:
    return [
        ValidationIssue(
            code=IssueCode.PATH_NOT_IN_DIFF,
            field=f"findings[{index}].path",
            reason="path is not a changed file in the pull request",
        )
        for index, finding in enumerate(review.findings)
        if finding.path not in changed_paths
    ]


def _configured_length_issues(review: ReviewJson, caps: ReviewCaps) -> list[ValidationIssue]:
    """Apply the configured text caps (D-133) after the schema's hard maxima.

    The schema constants remain absolute maximums; a smaller configured cap is
    a job-level tightening. A violation is reported as a schema error so the
    normal one-repair path applies.
    """
    issues: list[ValidationIssue] = []
    if len(review.summary) > caps.max_summary_chars:
        issues.append(
            ValidationIssue(
                code=IssueCode.SCHEMA_INVALID,
                field="summary",
                reason=f"must be at most {caps.max_summary_chars} characters",
            )
        )
    for index, finding in enumerate(review.findings):
        if len(finding.title) > caps.max_finding_title_chars:
            issues.append(
                ValidationIssue(
                    code=IssueCode.SCHEMA_INVALID,
                    field=f"findings[{index}].title",
                    reason=f"must be at most {caps.max_finding_title_chars} characters",
                )
            )
        if len(finding.message) > caps.max_finding_message_chars:
            issues.append(
                ValidationIssue(
                    code=IssueCode.SCHEMA_INVALID,
                    field=f"findings[{index}].message",
                    reason=f"must be at most {caps.max_finding_message_chars} characters",
                )
            )
    return issues


def _primary_error(issues: Sequence[ValidationIssue]) -> ReviewErrorCode:
    for issue in issues:
        if issue.code == IssueCode.CONTEXT_MISMATCH:
            return ReviewErrorCode.CONTEXT_MISMATCH
    for issue in issues:
        if issue.code == IssueCode.PATH_NOT_IN_DIFF:
            return ReviewErrorCode.PATH_NOT_IN_DIFF
    return ReviewErrorCode.SCHEMA_INVALID


def _normalize(
    review: ReviewJson,
    caps: ReviewCaps,
    extracted: ExtractedReview,
) -> NormalizedReview:
    received = len(review.findings)
    # Deterministic total order (spec §7.3: severity, path, line, id). ``id`` is
    # unique inside a review (duplicate ids are rejected earlier), so the sort
    # key is a total order: the same set of findings in any input order yields
    # the same output order, the same "keep the first" conflict tie-break and
    # the same cap truncation (T-12).
    ordered = sorted(
        review.findings,
        key=lambda finding: (
            SEVERITY_ORDER[finding.severity],
            finding.path,
            finding.line,
            finding.id,
        ),
    )

    exact_keys: set[tuple[str, int, Side, Severity, str, str]] = set()
    deduped: list[Finding] = []
    exact_duplicates = 0
    for finding in ordered:
        key = (
            finding.path,
            finding.line,
            finding.side,
            finding.severity,
            finding.title,
            finding.message,
        )
        if key in exact_keys:
            exact_duplicates += 1
            continue
        exact_keys.add(key)
        deduped.append(finding)

    by_position: dict[tuple[str, int, Side], list[Finding]] = {}
    for finding in deduped:
        by_position.setdefault((finding.path, finding.line, finding.side), []).append(finding)

    kept: list[Finding] = []
    conflicts = 0
    for group in by_position.values():
        kept.append(group[0])
        conflicts += len(group) - 1

    after_findings_cap = kept[: caps.max_findings]
    dropped_by_findings_cap = len(kept) - len(after_findings_cap)
    after_inline_cap = after_findings_cap[: caps.max_inline_findings]
    dropped_by_inline_cap = len(after_findings_cap) - len(after_inline_cap)

    reason = review.incomplete_reason
    if conflicts:
        reason = _choose_reason(reason, IncompleteReason.DEDUP_CONFLICT)
    if dropped_by_findings_cap:
        reason = _choose_reason(reason, IncompleteReason.FINDINGS_TRUNCATED)
    if dropped_by_inline_cap:
        reason = _choose_reason(reason, IncompleteReason.INLINE_LIMIT)

    normalized_review = review.model_copy(
        update={
            "findings": tuple(after_inline_cap),
            "review_complete": reason is None,
            "incomplete_reason": reason,
        }
    )
    return NormalizedReview(
        review=normalized_review,
        received_findings=received,
        kept_findings=len(after_inline_cap),
        dropped_exact_duplicates=exact_duplicates,
        dropped_conflicts=conflicts,
        dropped_by_findings_cap=dropped_by_findings_cap,
        dropped_by_inline_cap=dropped_by_inline_cap,
        complete_blocks=extracted.complete_blocks,
        begin_markers=extracted.begin_markers,
    )


def _choose_reason(
    existing: IncompleteReason | None,
    new: IncompleteReason | None,
) -> IncompleteReason | None:
    candidates = [reason for reason in (existing, new) if reason is not None]
    if not candidates:
        return None
    return min(candidates, key=INCOMPLETE_REASON_PRIORITY.index)


__all__ = [
    "BEGIN_MARKER",
    "END_MARKER",
    "MAX_REPAIR_ATTEMPTS",
    "MAX_REPAIR_ISSUES",
    "MAX_REPAIR_PROMPT_CHARS",
    "ExtractedReview",
    "IssueCode",
    "NormalizedReview",
    "RepairRequest",
    "ReviewCaps",
    "ReviewContext",
    "ReviewErrorCode",
    "ReviewJsonExtractionError",
    "ReviewValidationResult",
    "ValidationIssue",
    "build_repair_request",
    "extract_review_json",
    "validate_review_response",
]
