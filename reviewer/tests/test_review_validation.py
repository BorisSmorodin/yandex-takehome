from __future__ import annotations

import copy
import json
import logging
from typing import cast

import pytest
from app.diff_paths import changed_paths_from_diff
from app.review_schema import (
    MAX_FINDING_MESSAGE_CHARS,
    MAX_FINDING_TITLE_CHARS,
    MAX_FINDINGS,
    MAX_INLINE_FINDINGS,
    MAX_SUMMARY_CHARS,
    IncompleteReason,
    ReviewJson,
    Severity,
)
from app.review_validation import (
    MAX_REPAIR_ATTEMPTS,
    MAX_REPAIR_PROMPT_CHARS,
    IssueCode,
    RepairRequest,
    ReviewCaps,
    ReviewContext,
    ReviewErrorCode,
    ReviewJsonExtractionError,
    ReviewValidationResult,
    ValidationIssue,
    build_repair_request,
    extract_review_json,
    validate_review_response,
)

from tests.review_helpers import (
    CONTEXT,
    HEAD_SHA,
    PR_NUMBER,
    REPO,
    diff_text,
    finding,
    payload_with_findings,
    valid_payload,
    valid_response,
    wrap_json,
)

CHANGED_PATHS = changed_paths_from_diff(diff_text())
CANARY = "CANARY" + "_review_value_9f3a"


def _payload() -> dict[str, object]:
    return copy.deepcopy(valid_payload())


def _text(payload: dict[str, object]) -> str:
    return wrap_json(json.dumps(payload, ensure_ascii=False))


def _findings(payload: dict[str, object]) -> list[dict[str, object]]:
    return cast("list[dict[str, object]]", payload["findings"])


def _validate(
    text: str,
    *,
    context: ReviewContext = CONTEXT,
    changed_paths: frozenset[str] = CHANGED_PATHS,
    caps: ReviewCaps | None = None,
    allow_repair: bool = True,
    repair_attempts: int = 0,
) -> ReviewValidationResult:
    return validate_review_response(
        text,
        context=context,
        changed_paths=changed_paths,
        caps=caps,
        allow_repair=allow_repair,
        repair_attempts=repair_attempts,
    )


def test_valid_review_is_accepted() -> None:
    result = _validate(valid_response())

    assert result.ok is True
    assert result.error_code is None
    assert result.repair is None
    assert result.issues == ()
    assert result.review is not None
    assert result.review.repo == REPO
    assert result.review.pr_number == PR_NUMBER
    assert result.review.head_sha == HEAD_SHA
    assert result.normalized is not None
    assert result.normalized.received_findings == 1
    assert result.normalized.kept_findings == 1
    assert result.complete_blocks == 1
    assert result.begin_markers == 1


def test_text_outside_the_block_is_ignored() -> None:
    text = f"Thoughts before.\n\n{valid_response()}\n\nThoughts after."

    result = _validate(text)

    assert result.ok is True
    assert result.review is not None


def test_summary_and_message_are_not_rewritten() -> None:
    payload = _payload()
    summary = payload["summary"]
    message = _findings(payload)[0]["message"]

    result = _validate(_text(payload))

    assert result.review is not None
    assert result.review.summary == summary
    assert result.review.findings[0].message == message


def test_suspected_injection_passes_through() -> None:
    payload = _payload()
    payload["suspected_injection"] = True

    result = _validate(_text(payload))

    assert result.ok is True
    assert result.review is not None
    assert result.review.suspected_injection is True


def test_missing_block_is_a_typed_error_with_repair() -> None:
    result = _validate("I could not produce a review.")

    assert result.ok is False
    assert result.error_code is ReviewErrorCode.MISSING_BLOCK
    assert result.issues[0].code is IssueCode.MISSING_BLOCK
    assert result.issues[0].field is None
    assert result.repair is not None
    assert result.repair.attempt == 1
    assert result.repair.max_attempts == MAX_REPAIR_ATTEMPTS
    assert "BEGIN_REVIEW_JSON" in result.repair.prompt
    assert result.terminal is False


def test_unclosed_block_is_a_typed_error() -> None:
    result = _validate("BEGIN_REVIEW_JSON\n{}")

    assert result.error_code is ReviewErrorCode.INCOMPLETE_BLOCK
    assert result.issues[0].code is IssueCode.INCOMPLETE_BLOCK


def test_empty_block_is_a_typed_error() -> None:
    result = _validate("BEGIN_REVIEW_JSON\n \nEND_REVIEW_JSON")

    assert result.error_code is ReviewErrorCode.EMPTY_BLOCK
    assert result.issues[0].code is IssueCode.EMPTY_BLOCK


def test_invalid_json_is_a_typed_error() -> None:
    result = _validate("BEGIN_REVIEW_JSON\n{not json}\nEND_REVIEW_JSON")

    assert result.error_code is ReviewErrorCode.INVALID_JSON
    assert result.issues[0].code is IssueCode.INVALID_JSON
    assert result.issues[0].reason.startswith("invalid JSON at line 1 column ")
    assert "{not json}" not in result.issues[0].reason


def test_non_object_json_is_rejected() -> None:
    result = _validate("BEGIN_REVIEW_JSON\n[1, 2, 3]\nEND_REVIEW_JSON")

    assert result.error_code is ReviewErrorCode.NOT_OBJECT
    assert result.issues[0].code is IssueCode.NOT_OBJECT


def test_multiple_complete_blocks_last_one_wins() -> None:
    first_payload = _payload()
    first_payload["summary"] = "first summary"
    second_payload = _payload()
    second_payload["summary"] = "second summary"

    result = _validate(
        wrap_json(json.dumps(first_payload)) + "\n" + wrap_json(json.dumps(second_payload))
    )

    assert result.ok is True
    assert result.review is not None
    assert result.review.summary == "second summary"
    assert result.complete_blocks == 2
    assert result.begin_markers == 2


def test_multiple_blocks_counts_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.review_validation")
    text = valid_response() + "\n" + valid_response()

    result = _validate(text)

    assert result.ok is True
    assert result.complete_blocks == 2
    assert result.begin_markers == 2
    assert "complete_blocks=2" in caplog.text
    assert "begin_markers=2" in caplog.text


def test_multiple_blocks_with_invalid_last_block_repairs_the_last_block() -> None:
    first = wrap_json(json.dumps(_payload()))
    result = _validate(first + "\nBEGIN_REVIEW_JSON\n{bad}\nEND_REVIEW_JSON")

    assert result.error_code is ReviewErrorCode.INVALID_JSON
    assert result.complete_blocks == 2
    assert result.begin_markers == 2
    assert result.repair is not None


def test_trailing_begin_marker_without_end_is_ignored() -> None:
    result = _validate(valid_response() + "\nBEGIN_REVIEW_JSON")

    assert result.ok is True
    assert result.complete_blocks == 1
    assert result.begin_markers == 2
    assert result.review is not None


def test_marker_in_prose_before_a_valid_block_is_ignored() -> None:
    text = "Use BEGIN_REVIEW_JSON to open the block.\n" + valid_response()

    result = _validate(text)

    assert result.ok is True
    assert result.complete_blocks == 1
    assert result.begin_markers == 2
    assert result.review is not None


def test_unclosed_first_marker_before_a_valid_block_is_ignored() -> None:
    text = 'BEGIN_REVIEW_JSON\n{"broken": true}\n' + valid_response()

    result = _validate(text)

    assert result.ok is True
    assert result.complete_blocks == 1
    assert result.begin_markers == 2
    assert result.review is not None


def test_prose_marker_pair_does_not_hide_the_last_valid_block() -> None:
    text = 'BEGIN_REVIEW_JSON\n{"broken": true}\nEND_REVIEW_JSON\n' + valid_response()

    result = _validate(text)

    assert result.ok is True
    assert result.complete_blocks == 2
    assert result.begin_markers == 2
    assert result.review is not None


def test_extraction_uses_the_last_complete_block_per_spec() -> None:
    first = wrap_json('{"summary": "first"}')
    second = wrap_json('{"summary": "second"}')

    extracted = extract_review_json(first + "\n" + second)

    assert extracted.complete_blocks == 2
    assert '"second"' in extracted.raw_json
    assert '"first"' not in extracted.raw_json


@pytest.mark.parametrize(
    ("context", "field"),
    [
        (ReviewContext(repo="other/repo", pr_number=PR_NUMBER, head_sha=HEAD_SHA), "repo"),
        (ReviewContext(repo=REPO, pr_number=PR_NUMBER + 1, head_sha=HEAD_SHA), "pr_number"),
        (ReviewContext(repo=REPO, pr_number=PR_NUMBER, head_sha="b" * 40), "head_sha"),
        (
            ReviewContext(repo=REPO, pr_number=PR_NUMBER, head_sha=HEAD_SHA, event="APPROVE"),
            "event",
        ),
        (
            ReviewContext(repo=REPO, pr_number=PR_NUMBER, head_sha=HEAD_SHA, purpose="reply"),
            "purpose",
        ),
    ],
)
def test_job_identity_mismatch_is_rejected(context: ReviewContext, field: str) -> None:
    result = _validate(valid_response(), context=context)

    assert result.ok is False
    assert result.error_code is ReviewErrorCode.CONTEXT_MISMATCH
    issue = next(issue for issue in result.issues if issue.field == field)
    assert issue.code is IssueCode.CONTEXT_MISMATCH
    assert issue.reason == "does not match the job"


def test_all_identity_mismatches_are_reported_together() -> None:
    context = ReviewContext(
        repo="other/repo",
        pr_number=99,
        head_sha="c" * 40,
        event="APPROVE",
        purpose="reply",
    )

    result = _validate(valid_response(), context=context)

    fields = {issue.field for issue in result.issues if issue.code is IssueCode.CONTEXT_MISMATCH}
    assert fields == {"repo", "pr_number", "head_sha", "event", "purpose"}


def test_path_outside_the_diff_is_rejected() -> None:
    payload = _payload()
    _findings(payload)[0]["path"] = "src/missing.py"

    result = _validate(_text(payload))

    assert result.error_code is ReviewErrorCode.PATH_NOT_IN_DIFF
    assert result.repair is not None
    assert "findings[0].path" in result.repair.prompt
    assert "src/missing.py" not in result.repair.prompt


def test_multiple_paths_outside_the_diff_are_reported() -> None:
    payload = payload_with_findings(
        [
            finding(id="F-1", path="missing/one.py"),
            finding(id="F-2", path="missing/two.py"),
        ]
    )

    result = _validate(_text(payload))

    fields = {issue.field for issue in result.issues if issue.code is IssueCode.PATH_NOT_IN_DIFF}
    assert fields == {"findings[0].path", "findings[1].path"}


def test_deleted_and_quoted_diff_paths_are_valid_positions_for_t7() -> None:
    payload = payload_with_findings(
        [
            finding(id="F-1", path="docs/old.md", line=1, side="LEFT"),
            finding(id="F-2", path="docs/spaced name.md", line=1),
            finding(id="F-3", path="assets/logo.png", line=1),
        ]
    )

    result = _validate(_text(payload))

    assert result.ok is True


def test_empty_changed_paths_reject_any_finding() -> None:
    result = _validate(valid_response(), changed_paths=frozenset())

    assert result.error_code is ReviewErrorCode.PATH_NOT_IN_DIFF


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"start_line": 5, "start_side": "RIGHT", "line": 4}, "findings[0].start_line"),
        ({"start_line": 2, "start_side": None, "line": 4}, "findings[0].start_side"),
        ({"start_line": None, "start_side": "RIGHT", "line": 4}, "findings[0].start_side"),
        ({"start_line": 2, "start_side": "LEFT", "line": 4}, "findings[0].start_side"),
    ],
)
def test_finding_range_rules(overrides: dict[str, object], field: str) -> None:
    payload = _payload()
    _findings(payload)[0].update(overrides)

    result = _validate(_text(payload))

    assert result.error_code is ReviewErrorCode.SCHEMA_INVALID
    assert any(issue.field == field for issue in result.issues)


def test_valid_multiline_range_is_accepted() -> None:
    payload = _payload()
    _findings(payload)[0].update({"start_line": 2, "start_side": "RIGHT", "line": 4})

    result = _validate(_text(payload))

    assert result.ok is True


def test_review_complete_true_requires_null_reason() -> None:
    payload = _payload()
    payload["incomplete_reason"] = "partial_analysis"

    result = _validate(_text(payload))

    assert result.error_code is ReviewErrorCode.SCHEMA_INVALID
    assert any(issue.field == "incomplete_reason" for issue in result.issues)


def test_review_complete_false_requires_a_reason() -> None:
    payload = _payload()
    payload["review_complete"] = False

    result = _validate(_text(payload))

    assert result.error_code is ReviewErrorCode.SCHEMA_INVALID
    issue = next(issue for issue in result.issues if issue.field == "incomplete_reason")
    assert issue.reason == "is required when review_complete is false"


def test_duplicate_ids_are_rejected() -> None:
    payload = payload_with_findings(
        [
            finding(id="F-1", line=1),
            finding(id="F-1", line=2),
        ]
    )

    result = _validate(_text(payload))

    assert result.error_code is ReviewErrorCode.SCHEMA_INVALID
    assert any(issue.field == "findings[1].id" for issue in result.issues)


def test_exact_duplicates_are_dropped_without_incomplete() -> None:
    payload = payload_with_findings(
        [
            finding(id="F-1"),
            finding(id="F-2"),
        ]
    )

    result = _validate(_text(payload))

    assert result.ok is True
    assert result.normalized is not None
    assert result.normalized.kept_findings == 1
    assert result.normalized.dropped_exact_duplicates == 1
    assert result.review is not None
    assert result.review.review_complete is True
    assert result.review.incomplete_reason is None


def test_conflicting_findings_at_one_position_keep_the_highest_severity() -> None:
    payload = payload_with_findings(
        [
            finding(id="F-1", severity="minor", title="Minor note"),
            finding(id="F-2", severity="major", title="Major note"),
        ]
    )

    result = _validate(_text(payload))

    assert result.ok is True
    assert result.normalized is not None
    assert result.normalized.dropped_conflicts == 1
    assert result.review is not None
    assert len(result.review.findings) == 1
    assert result.review.findings[0].severity is Severity.MAJOR
    assert result.review.findings[0].id == "F-2"
    assert result.review.review_complete is False
    assert result.review.incomplete_reason is IncompleteReason.DEDUP_CONFLICT


def test_conflicting_findings_at_equal_severity_keep_the_first() -> None:
    payload = payload_with_findings(
        [
            finding(id="F-1", title="First"),
            finding(id="F-2", title="Second"),
        ]
    )

    result = _validate(_text(payload))

    assert result.review is not None
    assert result.review.findings[0].id == "F-1"
    assert result.review.incomplete_reason is IncompleteReason.DEDUP_CONFLICT


def test_findings_are_sorted_by_severity_then_path_and_line() -> None:
    payload = payload_with_findings(
        [
            finding(id="F-n", severity="nit", path="docs/spaced name.md", line=1),
            finding(id="F-b", severity="major", path="src/new_module.py", line=2),
            finding(id="F-a", severity="major", path="src/app.py", line=10),
            finding(id="F-c", severity="critical", path="docs/old.md", line=2),
        ]
    )

    result = _validate(_text(payload))

    assert result.review is not None
    assert [item.id for item in result.review.findings] == ["F-c", "F-a", "F-b", "F-n"]


def _many_findings(count: int, *, severity: str = "minor") -> list[dict[str, object]]:
    return [finding(id=f"F-{index}", severity=severity, line=index + 1) for index in range(count)]


def test_forty_findings_are_truncated_to_the_inline_cap() -> None:
    payload = payload_with_findings(_many_findings(MAX_FINDINGS + 1))

    result = _validate(_text(payload))

    assert result.ok is True
    assert result.normalized is not None
    assert result.normalized.dropped_by_findings_cap == 1
    assert result.normalized.dropped_by_inline_cap == MAX_FINDINGS + 1 - MAX_INLINE_FINDINGS - 1
    assert result.review is not None
    assert len(result.review.findings) == MAX_INLINE_FINDINGS
    assert result.review.review_complete is False
    assert result.review.incomplete_reason is IncompleteReason.FINDINGS_TRUNCATED


def test_truncation_keeps_the_highest_severity() -> None:
    findings = _many_findings(MAX_INLINE_FINDINGS + 5)
    findings.append(finding(id="F-critical", severity="critical", path="docs/old.md", line=1))
    payload = payload_with_findings(findings)

    result = _validate(_text(payload))

    assert result.review is not None
    assert result.review.findings[0].id == "F-critical"
    assert len(result.review.findings) == MAX_INLINE_FINDINGS
    assert result.review.incomplete_reason is IncompleteReason.INLINE_LIMIT


def test_more_than_inline_cap_marks_inline_limit() -> None:
    payload = payload_with_findings(_many_findings(MAX_INLINE_FINDINGS + 5))

    result = _validate(_text(payload))

    assert result.normalized is not None
    assert result.normalized.dropped_by_findings_cap == 0
    assert result.normalized.dropped_by_inline_cap == 5
    assert result.review is not None
    assert result.review.incomplete_reason is IncompleteReason.INLINE_LIMIT


def test_exactly_inline_cap_is_complete() -> None:
    payload = payload_with_findings(_many_findings(MAX_INLINE_FINDINGS))

    result = _validate(_text(payload))

    assert result.ok is True
    assert result.review is not None
    assert result.review.review_complete is True
    assert result.review.incomplete_reason is None


def test_empty_findings_are_accepted() -> None:
    payload = payload_with_findings([])

    result = _validate(_text(payload))

    assert result.ok is True
    assert result.review is not None
    assert result.review.findings == ()
    assert result.review.review_complete is True


@pytest.mark.parametrize(
    ("context_kwargs", "message"),
    [
        ({"repo": "Owner/Repo"}, "lowercase owner/name"),
        ({"pr_number": 0}, "positive integer"),
        ({"head_sha": "A" * 40}, "40 lowercase hex"),
        ({"event": " "}, "must not be blank"),
    ],
)
def test_review_context_rejects_invalid_internal_job_values(
    context_kwargs: dict[str, object],
    message: str,
) -> None:
    values: dict[str, object] = {
        "repo": REPO,
        "pr_number": PR_NUMBER,
        "head_sha": HEAD_SHA,
        **context_kwargs,
    }

    with pytest.raises(ValueError, match=message):
        ReviewContext(**values)  # type: ignore[arg-type]


def test_negative_custom_caps_are_clamped_to_zero() -> None:
    caps = ReviewCaps(max_findings=-1, max_inline_findings=-5).normalized()

    assert caps.max_findings == 0
    assert caps.max_inline_findings == 0


def test_custom_caps_cannot_exceed_spec_maxima() -> None:
    caps = ReviewCaps(max_findings=100, max_inline_findings=100).normalized()

    assert caps.max_findings == MAX_FINDINGS
    assert caps.max_inline_findings == MAX_INLINE_FINDINGS


def test_custom_caps_are_applied_with_priority() -> None:
    payload = payload_with_findings(_many_findings(5))

    result = _validate(_text(payload), caps=ReviewCaps(max_findings=3, max_inline_findings=2))

    assert result.normalized is not None
    assert result.normalized.dropped_by_findings_cap == 2
    assert result.normalized.dropped_by_inline_cap == 1
    assert result.review is not None
    assert len(result.review.findings) == 2
    assert result.review.incomplete_reason is IncompleteReason.FINDINGS_TRUNCATED


def test_caps_from_settings_are_clamped() -> None:
    from app.config import load_settings

    settings = load_settings({"MAX_FINDINGS": "3", "MAX_INLINE_FINDINGS": "2"})

    caps = ReviewCaps.from_settings(settings)

    assert caps.max_findings == 3
    assert caps.max_inline_findings == 2


def test_text_caps_from_settings_are_clamped_to_schema_maxima() -> None:
    from app.config import load_settings

    settings = load_settings(
        {
            "MAX_SUMMARY_CHARS": "999999",
            "MAX_FINDING_MESSAGE_CHARS": "999999",
            "MAX_FINDING_TITLE_CHARS": "999999",
        }
    )

    caps = ReviewCaps.from_settings(settings)

    assert caps.max_summary_chars == MAX_SUMMARY_CHARS
    assert caps.max_finding_message_chars == MAX_FINDING_MESSAGE_CHARS
    assert caps.max_finding_title_chars == MAX_FINDING_TITLE_CHARS


@pytest.mark.parametrize(
    ("env", "field"),
    [
        ({"MAX_SUMMARY_CHARS": "10"}, "summary"),
        ({"MAX_FINDING_TITLE_CHARS": "5"}, "findings[0].title"),
        ({"MAX_FINDING_MESSAGE_CHARS": "10"}, "findings[0].message"),
    ],
)
def test_configured_text_caps_reject_overlong_values(
    env: dict[str, str],
    field: str,
) -> None:
    from app.config import load_settings

    settings = load_settings(env)
    caps = ReviewCaps.from_settings(settings)

    result = _validate(valid_response(), caps=caps)

    assert result.ok is False
    assert result.error_code is ReviewErrorCode.SCHEMA_INVALID
    assert field in {issue.field for issue in result.issues}
    assert result.repair is not None


def test_default_text_caps_accept_the_fixture_review() -> None:
    from app.config import load_settings

    caps = ReviewCaps.from_settings(load_settings({}))

    result = _validate(valid_response(), caps=caps)

    assert result.ok is True
    assert result.review is not None


def test_existing_incomplete_reason_wins_by_priority() -> None:
    payload = _payload()
    payload["review_complete"] = False
    payload["incomplete_reason"] = "partial_analysis"
    payload["findings"] = _many_findings(MAX_INLINE_FINDINGS + 1)

    result = _validate(_text(payload))

    assert result.review is not None
    assert result.review.review_complete is False
    assert result.review.incomplete_reason is IncompleteReason.PARTIAL_ANALYSIS


def test_dedup_conflict_beats_unknown_reason() -> None:
    payload = _payload()
    payload["review_complete"] = False
    payload["incomplete_reason"] = "unknown"
    payload["findings"] = [
        finding(id="F-1", severity="minor", title="Minor"),
        finding(id="F-2", severity="major", title="Major"),
    ]

    result = _validate(_text(payload))

    assert result.review is not None
    assert result.review.incomplete_reason is IncompleteReason.DEDUP_CONFLICT


def test_diff_too_large_beats_inline_limit() -> None:
    payload = _payload()
    payload["review_complete"] = False
    payload["incomplete_reason"] = "diff_too_large"
    payload["findings"] = _many_findings(MAX_INLINE_FINDINGS + 1)

    result = _validate(_text(payload))

    assert result.review is not None
    assert result.review.incomplete_reason is IncompleteReason.DIFF_TOO_LARGE


def test_repair_attempt_is_not_repeated() -> None:
    result = _validate("missing", repair_attempts=1)

    assert result.ok is False
    assert result.repair is None
    assert result.terminal is True


def test_repair_can_be_disabled() -> None:
    result = _validate("missing", allow_repair=False)

    assert result.repair is None
    assert result.terminal is True


def test_repair_request_is_bounded_and_concise() -> None:
    payload = _payload()
    for index in range(MAX_FINDINGS):
        _findings(payload).append(finding(id=f"F-{index}", severity="bad", line=index + 1))

    result = _validate(_text(payload))

    assert result.repair is not None
    assert len(result.repair.prompt) <= MAX_REPAIR_PROMPT_CHARS
    assert result.repair.attempt == 1
    assert "more validation errors not shown" in result.repair.prompt


def test_build_repair_request_keeps_all_issues_but_limits_the_prompt() -> None:
    issues = tuple(
        ValidationIssue(
            code=IssueCode.SCHEMA_INVALID,
            field=f"findings[{index}].severity",
            reason="Input should be 'nit', 'minor', 'major' or 'critical'",
        )
        for index in range(40)
    )

    repair = build_repair_request(issues, error_code=ReviewErrorCode.SCHEMA_INVALID)

    assert isinstance(repair, RepairRequest)
    assert len(repair.issues) == 40
    assert len(repair.prompt) <= MAX_REPAIR_PROMPT_CHARS
    assert "more validation errors not shown" in repair.prompt
    assert "BEGIN_REVIEW_JSON" in repair.prompt
    assert "/workspace/input/task.json" in repair.prompt
    assert "Required output:" in repair.prompt
    assert "no second block" in repair.prompt


def test_repair_prompt_contains_safe_fields_and_no_raw_text() -> None:
    payload = _payload()
    _findings(payload)[0]["severity"] = "high"
    summary = cast("str", payload["summary"])

    result = _validate(_text(payload))

    assert result.repair is not None
    prompt = result.repair.prompt
    assert "findings[0].severity" in prompt
    assert "schema_invalid" in prompt
    assert summary not in prompt
    assert "diff --git" not in prompt
    assert "```" not in prompt


def test_secret_like_text_is_never_echoed_in_errors_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.review_validation")
    pat_like = "gh" + "p_" + "CANARY1234567890abcdef"
    payload = _payload()
    payload["summary"] = f"{pat_like} found in the change"
    _findings(payload)[0]["severity"] = "high"

    result = _validate(_text(payload))

    assert "gh" + "p_" not in repr(result)
    assert "gh" + "p_" not in caplog.text
    assert result.repair is not None
    assert "gh" + "p_" not in result.repair.prompt


def test_unknown_key_name_is_redacted_in_issues() -> None:
    payload = _payload()
    payload[CANARY] = "value"

    result = _validate(_text(payload))

    assert result.error_code is ReviewErrorCode.SCHEMA_INVALID
    assert any(issue.field == "<unexpected>" for issue in result.issues)
    assert CANARY not in repr(result)
    assert result.repair is not None
    assert CANARY not in result.repair.prompt


def test_invalid_json_canary_is_not_echoed(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.review_validation")
    raw = '{"summary": "' + CANARY + '",}'

    result = _validate("BEGIN_REVIEW_JSON\n" + raw + "\nEND_REVIEW_JSON")

    assert result.error_code is ReviewErrorCode.INVALID_JSON
    assert CANARY not in repr(result)
    assert CANARY not in caplog.text
    assert result.repair is not None
    assert CANARY not in result.repair.prompt


def test_canary_between_blocks_is_ignored(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.review_validation")
    text = f"{valid_response()}\n{CANARY}\n{valid_response()}"

    result = _validate(text)

    assert result.ok is True
    assert result.repair is None
    assert CANARY not in repr(result)
    assert CANARY not in caplog.text


def test_issues_have_stable_codes() -> None:
    assert ReviewErrorCode.MISSING_BLOCK.value == "review_json_missing"
    assert ReviewErrorCode.SCHEMA_INVALID.value == "review_schema_invalid"
    assert ReviewErrorCode.CONTEXT_MISMATCH.value == "review_context_mismatch"
    assert IssueCode.PATH_NOT_IN_DIFF.value == "path_not_in_diff"


def test_extraction_errors_are_typed_and_safe() -> None:
    with pytest.raises(ReviewJsonExtractionError) as caught:
        extract_review_json("no markers")

    assert caught.value.code is ReviewErrorCode.MISSING_BLOCK
    assert caught.value.issue_code is IssueCode.MISSING_BLOCK
    assert "no markers" not in str(caught.value)


def test_review_property_is_none_on_failure() -> None:
    result = _validate("no markers")

    assert result.review is None


def test_review_json_is_returned_on_success() -> None:
    result = _validate(valid_response())

    assert isinstance(result.review, ReviewJson)
