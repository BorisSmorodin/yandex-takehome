from __future__ import annotations

import copy
from typing import cast

import pytest
from app.inputs import REVIEW_EVENT as TASK_REVIEW_EVENT
from app.review_schema import (
    INCOMPLETE_REASON_PRIORITY,
    MAX_FINDING_ID_CHARS,
    MAX_FINDING_MESSAGE_CHARS,
    MAX_FINDING_TITLE_CHARS,
    MAX_FINDINGS,
    MAX_SUMMARY_CHARS,
    REVIEW_EVENT,
    SEVERITY_ORDER,
    Finding,
    IncompleteReason,
    ReviewJson,
    Severity,
    Side,
    is_relative_posix_path,
)
from pydantic import ValidationError
from pydantic_core import ErrorDetails

from tests.review_helpers import finding, valid_payload


def _payload() -> dict[str, object]:
    return copy.deepcopy(valid_payload())


def _finding(payload: dict[str, object]) -> dict[str, object]:
    findings = cast("list[dict[str, object]]", payload["findings"])
    return findings[0]


def _errors(payload: dict[str, object]) -> list[ErrorDetails]:
    with pytest.raises(ValidationError) as caught:
        ReviewJson.model_validate(payload)
    return caught.value.errors(include_input=False, include_url=False)


def _error_locations(payload: dict[str, object]) -> set[str]:
    return {".".join(str(part) for part in error["loc"]) for error in _errors(payload)}


def test_valid_fixture_is_accepted() -> None:
    review = ReviewJson.model_validate(valid_payload())

    assert review.schema_version == "1.0"
    assert review.repo == "owner/repo"
    assert review.pr_number == 42
    assert review.review_complete is True
    assert review.incomplete_reason is None
    assert review.findings[0].side is Side.RIGHT
    assert review.findings[0].severity is Severity.MAJOR


def test_finding_model_is_strict_and_frozen() -> None:
    model = Finding.model_validate(finding())

    assert model.id == "F-1"
    with pytest.raises(ValidationError):
        Finding.model_validate({**finding(), "body": "not accepted"})


def test_unknown_top_level_field_is_rejected() -> None:
    payload = _payload()
    payload["automation"] = "reviewed by bot"

    assert _error_locations(payload) == {"automation"}


def test_unknown_finding_field_is_rejected() -> None:
    payload = _payload()
    _finding(payload)["body"] = "not accepted"

    assert "findings.0.body" in _error_locations(payload)


@pytest.mark.parametrize("field", ["schema_version", "purpose", "repo", "pr_number", "head_sha"])
def test_missing_top_level_fields_are_rejected(field: str) -> None:
    payload = _payload()
    payload.pop(field)

    assert field in _error_locations(payload)


@pytest.mark.parametrize("field", ["id", "severity", "path", "line", "side"])
def test_missing_finding_fields_are_rejected(field: str) -> None:
    payload = _payload()
    _finding(payload).pop(field)

    assert f"findings.0.{field}" in _error_locations(payload)


@pytest.mark.parametrize("field", ["start_line", "start_side"])
def test_missing_nullable_finding_fields_are_rejected(field: str) -> None:
    payload = _payload()
    _finding(payload).pop(field)

    assert f"findings.0.{field}" in _error_locations(payload)


@pytest.mark.parametrize("value", ["1.1", "2.0", 1.0, 1])
def test_wrong_schema_version_is_rejected(value: object) -> None:
    payload = _payload()
    payload["schema_version"] = value

    assert "schema_version" in _error_locations(payload)


@pytest.mark.parametrize(
    ("field", "value", "location"),
    [
        ("purpose", "reply", "purpose"),
        ("event", "APPROVE", "event"),
        ("event", "REQUEST_CHANGES", "event"),
        ("repo", "owner", "repo"),
        ("repo", "owner/repo/extra", "repo"),
        ("head_sha", "A" * 40, "head_sha"),
        ("head_sha", "a" * 39, "head_sha"),
        ("head_sha", "g" * 40, "head_sha"),
        ("pr_number", 0, "pr_number"),
        ("pr_number", -1, "pr_number"),
        ("pr_number", "42", "pr_number"),
        ("pr_number", 42.0, "pr_number"),
        ("pr_number", True, "pr_number"),
    ],
)
def test_invalid_top_level_values_are_rejected(field: str, value: object, location: str) -> None:
    payload = _payload()
    payload[field] = value

    assert location in _error_locations(payload)


@pytest.mark.parametrize("value", ["", "   ", "BEGIN_REVIEW_JSON", "END_REVIEW_JSON"])
def test_summary_must_be_non_blank_and_marker_free(value: str) -> None:
    payload = _payload()
    payload["summary"] = value

    assert "summary" in _error_locations(payload)


def test_unicode_review_text_is_accepted() -> None:
    payload = _payload()
    payload["summary"] = "Изменение небольшое: обработка ошибки провайдера не добавлена."

    review = ReviewJson.model_validate(payload)

    assert review.summary.startswith("Изменение")


def test_summary_is_capped() -> None:
    payload = _payload()
    payload["summary"] = "a" * (MAX_SUMMARY_CHARS + 1)

    assert "summary" in _error_locations(payload)


@pytest.mark.parametrize("value", ["true", 1, 0])
def test_review_complete_is_a_strict_boolean(value: object) -> None:
    payload = _payload()
    payload["review_complete"] = value

    assert "review_complete" in _error_locations(payload)


@pytest.mark.parametrize("value", ["true", "false", 1, 0])
def test_suspected_injection_is_a_strict_boolean(value: object) -> None:
    payload = _payload()
    payload["suspected_injection"] = value

    assert "suspected_injection" in _error_locations(payload)


@pytest.mark.parametrize("value", ["failure", "too_large", "", 1])
def test_incomplete_reason_enum_is_strict(value: object) -> None:
    payload = _payload()
    payload["review_complete"] = False
    payload["incomplete_reason"] = value

    assert "incomplete_reason" in _error_locations(payload)


def test_findings_must_be_a_list_of_objects() -> None:
    payload = _payload()
    payload["findings"] = "not a list"
    assert "findings" in _error_locations(payload)

    payload = _payload()
    payload["findings"] = ["not an object"]
    assert "findings.0" in _error_locations(payload)


def test_more_than_forty_findings_is_not_a_schema_error() -> None:
    payload = _payload()
    findings = []
    for index in range(MAX_FINDINGS + 1):
        findings.append(finding(id=f"F-{index}", line=index + 1))
    payload["findings"] = findings

    review = ReviewJson.model_validate(payload)

    assert len(review.findings) == MAX_FINDINGS + 1


@pytest.mark.parametrize(
    ("overrides", "location"),
    [
        ({"severity": "high"}, "findings.0.severity"),
        ({"severity": "NIT"}, "findings.0.severity"),
        ({"id": ""}, "findings.0.id"),
        ({"id": "x" * (MAX_FINDING_ID_CHARS + 1)}, "findings.0.id"),
        ({"title": ""}, "findings.0.title"),
        ({"title": "BEGIN_REVIEW_JSON"}, "findings.0.title"),
        ({"title": "x" * (MAX_FINDING_TITLE_CHARS + 1)}, "findings.0.title"),
        ({"message": ""}, "findings.0.message"),
        ({"message": "END_REVIEW_JSON"}, "findings.0.message"),
        ({"message": "x" * (MAX_FINDING_MESSAGE_CHARS + 1)}, "findings.0.message"),
        ({"path": "/etc/passwd"}, "findings.0.path"),
        ({"path": "../secrets.txt"}, "findings.0.path"),
        ({"path": "src/../secrets.txt"}, "findings.0.path"),
        ({"path": "src\\app.py"}, "findings.0.path"),
        ({"path": "./src/app.py"}, "findings.0.path"),
        ({"path": "src/app.py/"}, "findings.0.path"),
        ({"path": ""}, "findings.0.path"),
        ({"line": 0}, "findings.0.line"),
        ({"line": "3"}, "findings.0.line"),
        ({"line": 3.0}, "findings.0.line"),
        ({"line": True}, "findings.0.line"),
        ({"side": "right"}, "findings.0.side"),
        ({"side": "BOTH"}, "findings.0.side"),
        ({"start_line": 0}, "findings.0.start_line"),
    ],
)
def test_invalid_finding_values_are_rejected(
    overrides: dict[str, object],
    location: str,
) -> None:
    payload = _payload()
    _finding(payload).update(overrides)

    assert location in _error_locations(payload)


def test_nullable_range_fields_are_accepted() -> None:
    payload = _payload()
    _finding(payload).update({"start_line": 2, "start_side": "RIGHT", "line": 4})

    review = ReviewJson.model_validate(payload)

    assert review.findings[0].start_line == 2
    assert review.findings[0].start_side is Side.RIGHT


def test_task_input_and_config_caps_match_the_review_contract() -> None:
    from app.config import load_settings

    settings = load_settings({})

    assert TASK_REVIEW_EVENT == REVIEW_EVENT == "COMMENT"
    assert settings.max_findings == MAX_FINDINGS
    assert settings.max_inline_findings == 25
    assert settings.max_summary_chars == MAX_SUMMARY_CHARS
    assert settings.max_finding_message_chars == MAX_FINDING_MESSAGE_CHARS
    assert settings.max_finding_title_chars == MAX_FINDING_TITLE_CHARS


def test_severity_order_and_incomplete_priority_constants() -> None:
    assert list(SEVERITY_ORDER) == [
        Severity.CRITICAL,
        Severity.MAJOR,
        Severity.MINOR,
        Severity.NIT,
    ]
    assert INCOMPLETE_REASON_PRIORITY[0] is IncompleteReason.DIFF_TOO_LARGE
    assert INCOMPLETE_REASON_PRIORITY[-1] is IncompleteReason.UNKNOWN
    assert len(set(INCOMPLETE_REASON_PRIORITY)) == len(IncompleteReason)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("src/app.py", True),
        ("docs/spaced name.md", True),
        ("a/b/c.txt", True),
        ("", False),
        ("/absolute/path.py", False),
        ("../escape.py", False),
        ("a/../b.py", False),
        ("./a.py", False),
        ("a//b.py", False),
        ("a/b.py/", False),
        ("a\\b.py", False),
    ],
)
def test_relative_posix_path_rules(value: str, expected: bool) -> None:
    assert is_relative_posix_path(value) is expected
