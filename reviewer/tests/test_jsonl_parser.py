from __future__ import annotations

import json
from pathlib import Path

from app.jsonl import (
    JsonlError,
    ParsedJsonl,
    RunnerErrorKind,
    classify_error,
    parse_jsonl,
)
from app.tool_policy import UNNAMED_TOOL, audit_tool_use

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "jsonl"


def _lines(name: str) -> list[str]:
    return (FIXTURES / name).read_text(encoding="utf-8").splitlines()


def _parse(name: str) -> ParsedJsonl:
    return parse_jsonl(_lines(name))


def test_parses_real_opencode_event_shapes() -> None:
    parsed = _parse("success.jsonl")

    assert parsed.final_text == "Hello world"
    assert parsed.has_final_text is True
    assert parsed.session_id == "ses_test"
    assert parsed.tokens_input == 30
    assert parsed.tokens_output == 12
    assert parsed.tool_names == ("read",)
    assert parsed.background_jobs == 1
    assert parsed.last_retry_attempt is None
    assert parsed.counts.step_start == 1
    assert parsed.counts.text == 2
    assert parsed.counts.tool_use == 1
    assert parsed.counts.step_finish == 2
    assert parsed.counts.background_wait == 1
    assert parsed.counts.malformed == 0
    assert parsed.counts.unknown == 0
    # Tool arguments/output are not retained by the parser.
    assert "TOOL_OUTPUT_MARKER" not in repr(parsed)


def test_retry_events_are_counted_without_becoming_errors() -> None:
    parsed = _parse("retry_error.jsonl")

    assert parsed.counts.retry == 2
    assert parsed.last_retry_attempt == 3
    assert parsed.counts.error == 1
    assert parsed.errors[-1].type == "provider.internal"
    assert parsed.errors[-1].status == 500
    assert parsed.has_final_text is False
    classification = classify_error(parsed.errors[-1])
    assert classification.kind is RunnerErrorKind.PROVIDER
    assert classification.retryable is True


def test_classifies_auth_network_timeout_and_exit_like_errors() -> None:
    auth = _parse("auth_error.jsonl")
    network = _parse("network_error.jsonl")
    timeout = _parse("timeout_error.jsonl")

    auth_class = classify_error(auth.errors[-1])
    network_class = classify_error(network.errors[-1])
    timeout_class = classify_error(timeout.errors[-1])

    assert auth_class.kind is RunnerErrorKind.AUTH
    assert auth_class.code == "provider_auth"
    assert auth_class.retryable is False
    assert network_class.kind is RunnerErrorKind.NETWORK
    assert network_class.code == "provider_network"
    assert network_class.retryable is True
    assert timeout_class.kind is RunnerErrorKind.TIMEOUT
    assert timeout_class.code == "provider_timeout"
    assert timeout_class.retryable is True


def test_error_message_without_status_is_supported() -> None:
    parsed = parse_jsonl(
        [
            json.dumps(
                {
                    "type": "error",
                    "sessionID": "ses_x",
                    "error": {"type": "provider.auth", "message": "denied"},
                }
            )
        ]
    )

    assert parsed.errors[0].status is None
    assert parsed.errors[0].type == "provider.auth"


def test_missing_final_text_is_explicit() -> None:
    parsed = _parse("no_text.jsonl")

    assert parsed.has_final_text is False
    assert parsed.tokens_input == 1
    assert parsed.tokens_output == 2


def test_malformed_lines_are_ignored_and_counted() -> None:
    parsed = _parse("malformed.jsonl")

    assert parsed.final_text == "ok"
    assert parsed.counts.malformed == 3
    assert parsed.counts.unknown == 1
    assert parsed.malformed_line_numbers == (2, 3, 5)


def test_tool_use_without_part_is_counted_for_the_audit() -> None:
    """D-154/T-12 F-1: an unnamed use must reach the allowlist audit.

    A ``tool_use`` event without ``part`` used a tool the parser cannot name.
    The event is still counted as ``tool_use`` (and kept as malformed for
    observability), so ``audit_tool_use(named, count)`` reports ``<unnamed>``
    and the runner fails closed. Dropping the count here was a fail-open.
    """
    parsed = parse_jsonl(
        [
            json.dumps({"type": "tool_use"}),
            json.dumps({"type": "text", "part": {"text": "review"}}),
        ]
    )

    assert parsed.counts.tool_use == 1
    assert parsed.tool_names == ()
    assert parsed.counts.malformed == 1
    assert audit_tool_use(parsed.tool_names, parsed.counts.tool_use) == (UNNAMED_TOOL,)


def test_blank_lines_are_ignored() -> None:
    parsed = parse_jsonl(["", "  ", '{"type":"text","part":{"text":"x"}}', ""])

    assert parsed.final_text == "x"
    assert parsed.counts.text == 1
    assert parsed.counts.malformed == 0


def test_duplicate_step_finish_part_is_not_counted_twice() -> None:
    line = json.dumps(
        {
            "type": "step_finish",
            "part": {
                "id": "prt_same",
                "type": "step-finish",
                "tokens": {"input": 10, "output": 5},
            },
        }
    )
    parsed = parse_jsonl([line, line])

    assert parsed.counts.step_finish == 2
    assert parsed.tokens_input == 10
    assert parsed.tokens_output == 5


def test_step_finish_without_tokens_leaves_usage_null() -> None:
    parsed = parse_jsonl(
        [
            json.dumps(
                {
                    "type": "step_finish",
                    "part": {"id": "prt_1", "type": "step-finish", "reason": "stop"},
                }
            )
        ]
    )

    assert parsed.tokens_input is None
    assert parsed.tokens_output is None


def test_unknown_event_types_are_counted_not_errors() -> None:
    parsed = parse_jsonl([json.dumps({"type": "reasoning", "part": {"text": "hidden"}})])

    assert parsed.counts.unknown == 1
    assert parsed.counts.malformed == 0
    assert parsed.final_text == ""


def test_non_object_json_is_malformed() -> None:
    parsed = parse_jsonl(["[1,2,3]", '"text"', "null"])

    assert parsed.counts.malformed == 3
    assert parsed.final_text == ""


def test_error_classification_falls_back_to_provider_for_unknown_events() -> None:
    classification = classify_error(JsonlError(type="mystery", message="boom"))

    assert classification.kind is RunnerErrorKind.PROVIDER
    assert classification.code == "opencode_error"
    assert classification.retryable is True


def test_aborted_error_is_not_retried() -> None:
    classification = classify_error(JsonlError(type="aborted", message="run interrupted"))

    assert classification.kind is RunnerErrorKind.CANCELLED
    assert classification.retryable is False
