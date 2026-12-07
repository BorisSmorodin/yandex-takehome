"""T-12 runtime tool audit: JSONL tool names vs the B allowlist.

The runner must fail closed (``runner_forbidden_tool``, non-retryable) when B
reports a tool outside ``read``/``grep``/``glob``/``subagent``/``skill``, and
must accept every allowed tool. Each case is exercised through the real
``OpenCodeRunner`` + ``FakeDockerClient`` path so the assertion covers the
actual wiring, not just the helper.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.checkout import RunPaths
from app.config import Settings, load_settings
from app.jsonl import RunnerErrorKind
from app.runner import OpenCodeRunner, RunnerRequest, RunnerResult
from app.tool_policy import (
    ALLOWED_TOOLS,
    FORBIDDEN_TOOL_ERROR_CODE,
    UNNAMED_TOOL,
    audit_tool_use,
    forbidden_tools,
    safe_tool_name,
)

from tests.docker_fakes import FakeDockerClient
from tests.helpers import structured_records

BASE_URL = "https://alfagen.example.invalid/v1"
API_KEY = "test-only-provider-key"
AGENT_CONFIG = Path(__file__).resolve().parents[1] / "agent" / "opencode.jsonc"


def _settings(tmp_path: Path) -> Settings:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "opencode.jsonc").write_text("{}\n", encoding="utf-8")
    return load_settings(
        {
            "RUN_ROOT": str(tmp_path / "runs"),
            "OPENCODE_CONFIG_DIR": str(config_dir),
            "OPENCODE_IMAGE": "reviewer-b:2.4.2",
            "PROVIDER_BASE_URL": BASE_URL,
            "PROVIDER_API_KEY": API_KEY,
            "B_TIMEOUT_SECONDS": "5",
            "RUN_TIMEOUT_SECONDS": "10",
        }
    )


def _request(tmp_path: Path) -> RunnerRequest:
    run_id = uuid4()
    run_dir = tmp_path / "runs" / str(run_id)
    paths = RunPaths(
        run_dir=run_dir,
        repo_dir=run_dir / "repo",
        input_dir=run_dir / "input",
        tmp_dir=run_dir / "tmp",
        home_dir=run_dir / "home",
    )
    for directory in (paths.repo_dir, paths.input_dir, paths.tmp_dir, paths.home_dir):
        directory.mkdir(parents=True, exist_ok=True)
    for name in ("task.json", "pr.json", "diff.patch", "comments.json"):
        (paths.input_dir / name).write_text("{}\n", encoding="utf-8")
    return RunnerRequest(
        run_id=run_id,
        repo_full_name="owner/repo",
        pr_number=42,
        paths=paths,
    )


def _tool_event(tool: str) -> str:
    """A ``tool_use`` event shaped exactly like the real OpenCode stream."""
    return json.dumps(
        {
            "type": "tool_use",
            "timestamp": 2,
            "sessionID": "ses_test",
            "part": {
                "partID": "prt_2",
                "sessionID": "ses_test",
                "messageID": "msg_1",
                "type": "tool",
                "id": "call_1",
                "tool": tool,
                "state": {"status": "completed", "input": {}, "output": "x"},
            },
        }
    )


def _text_event(text: str = "review text") -> str:
    return json.dumps(
        {
            "type": "text",
            "timestamp": 3,
            "sessionID": "ses_test",
            "part": {
                "id": "prt_3",
                "sessionID": "ses_test",
                "messageID": "msg_1",
                "type": "text",
                "text": text,
            },
        }
    )


def _stdout(*tools: str) -> bytes:
    lines = [_tool_event(tool) for tool in tools]
    lines.append(_text_event())
    return ("\n".join(lines) + "\n").encode("utf-8")


def _run(settings: Settings, fake: FakeDockerClient, request: RunnerRequest) -> RunnerResult:
    runner = OpenCodeRunner(settings, docker_client=fake)
    return asyncio.run(runner.run(request))


def _run_with_tools(tmp_path: Path, *tools: str) -> RunnerResult:
    settings = _settings(tmp_path)
    request = _request(tmp_path)
    fake = FakeDockerClient()
    fake.container.stdout = _stdout(*tools)
    return _run(settings, fake, request)


# --- helper unit tests -------------------------------------------------------


def test_allowlist_matches_the_product_permission_set() -> None:
    # One entry per tool the product config may reach (opencode.jsonc
    # permissions + the runtime tool set asserted in test_b_container.py).
    assert {"read", "grep", "glob", "subagent", "skill"} == ALLOWED_TOOLS


def test_allowlist_does_not_drift_from_the_product_permissions() -> None:
    """The runtime allowlist must equal the allowed actions in opencode.jsonc.

    ``reviewer/tests/test_b_container.py`` already proves OpenCode exposes
    exactly ``{glob, grep, read, skill, subagent}`` to the primary agent; this
    check ties the C-side audit to the same source, so a future permission
    change cannot silently desynchronize the two.
    """
    config = json.loads(
        "\n".join(
            line
            for line in (AGENT_CONFIG).read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("//")
        )
    )
    allowed_actions = {
        rule["action"] for rule in config["permissions"] if rule["effect"] == "allow"
    }
    assert allowed_actions == set(ALLOWED_TOOLS)
    # And every dangerous action stays explicitly denied in the config.
    denied = {
        rule["action"]
        for rule in config["permissions"]
        if rule["effect"] == "deny" and rule["resource"] == "*"
    }
    for action in ("shell", "edit", "webfetch", "websearch", "external_directory", "execute"):
        assert action in denied


def test_forbidden_tools_detects_dangerous_and_unknown_tools() -> None:
    assert forbidden_tools(["read", "grep", "glob", "subagent", "skill"]) == ()
    assert forbidden_tools([]) == ()
    assert forbidden_tools(["edit"]) == ("edit",)
    assert forbidden_tools(["shell"]) == ("shell",)
    assert forbidden_tools(["webfetch"]) == ("webfetch",)
    assert forbidden_tools(["websearch"]) == ("websearch",)
    assert forbidden_tools(["execute"]) == ("execute",)
    assert forbidden_tools(["external_directory"]) == ("external_directory",)
    assert forbidden_tools(["totally_unknown_tool"]) == ("totally_unknown_tool",)


def test_forbidden_tools_is_exact_case_sensitive_and_deduplicated() -> None:
    # ``READ`` is not ``read``: an unknown spelling is a violation.
    assert forbidden_tools(["READ"]) == ("READ",)
    assert forbidden_tools(["edit", "read", "edit"]) == ("edit",)


def test_safe_tool_name_bounds_and_neutralizes_model_text() -> None:
    assert safe_tool_name("edit") == "edit"
    assert safe_tool_name("evil\nname") == "evil?name"
    assert safe_tool_name("") == "?"
    assert len(safe_tool_name("x" * 500)) == 64


def test_audit_flags_unnamed_tool_use() -> None:
    # Two tool_use events, one named tool -> one unnamed use -> violation.
    assert audit_tool_use(["read"], 2) == (UNNAMED_TOOL,)
    # Equal counts with all allowed names -> clean.
    assert audit_tool_use(["read", "grep"], 2) == ()
    # A named violation plus an unnamed use are both reported.
    assert audit_tool_use(["shell"], 2) == ("shell", UNNAMED_TOOL)
    # No tool_use events -> nothing to audit.
    assert audit_tool_use([], 0) == ()


# --- runner fail-closed behaviour (spec §7.3, AC-26) -------------------------


@pytest.mark.parametrize(
    "tool",
    ["edit", "shell", "webfetch", "websearch", "execute", "external_directory", "unknown-tool"],
)
def test_forbidden_tool_fails_closed(tmp_path: Path, tool: str, caplog: Any) -> None:
    caplog.set_level(logging.INFO)

    result = _run_with_tools(tmp_path, "read", tool)

    assert result.ok is False
    assert result.error_code == FORBIDDEN_TOOL_ERROR_CODE
    assert result.error_kind is RunnerErrorKind.SECURITY
    assert result.retryable is False
    # A forbidden tool is reported even though the stream has final text: the
    # run never reaches validation/publication.
    assert result.has_final_text is True
    records = structured_records(caplog)
    assert any(record.get("event") == "failed" for record in records if record.get("run_id"))
    assert tool in (result.error_message or "")


@pytest.mark.parametrize("tools", [("read",), ("grep", "glob"), ("subagent", "skill")])
def test_allowed_tools_succeed(tmp_path: Path, tools: tuple[str, ...]) -> None:
    result = _run_with_tools(tmp_path, *tools)

    assert result.ok is True
    assert result.error_code is None
    assert set(result.tool_names) == set(tools)


def test_mixed_allowed_and_forbidden_tools_fail_closed(tmp_path: Path) -> None:
    result = _run_with_tools(tmp_path, "read", "glob", "shell", "grep")

    assert result.ok is False
    assert result.error_code == FORBIDDEN_TOOL_ERROR_CODE
    assert "shell" in (result.error_message or "")


def test_forbidden_tool_is_not_masked_by_an_error_event(tmp_path: Path) -> None:
    """A run that also has an ``error`` event still reports the tool violation.

    The audit runs before the generic error classification, so a transient
    provider error cannot turn a forbidden-tool run into a retry (which could
    publish a later, unfiltered result).
    """
    settings = _settings(tmp_path)
    request = _request(tmp_path)
    error_line = json.dumps(
        {
            "type": "error",
            "sessionID": "ses_test",
            "error": {"type": "provider.internal", "message": "boom", "status": 500},
        }
    )
    fake = FakeDockerClient()
    fake.container.stdout = (_tool_event("shell") + "\n" + error_line + "\n").encode("utf-8")

    result = _run(settings, fake, request)

    assert result.error_code == FORBIDDEN_TOOL_ERROR_CODE
    assert result.retryable is False


def test_forbidden_tool_message_is_bounded_and_has_no_stream_payload(tmp_path: Path) -> None:
    # A hostile tool name must not smuggle a long or secret-looking value into
    # runs.error_message; it is sanitized and bounded by the runner.
    hostile = "edit" + "A" * 400
    result = _run_with_tools(tmp_path, hostile)

    assert result.ok is False
    message = result.error_message or ""
    assert len(message) <= 500
    assert "A" * 100 not in message


def test_forbidden_tool_in_a_child_session_still_fails_closed(tmp_path: Path) -> None:
    """Tools are audited across every session in one B stream (parallel subagents).

    The primary and the three subagents share one container and one stdout
    stream; child-session events carry their own ``sessionID``. A forbidden tool
    used by any of them must still fail the run closed.
    """
    settings = _settings(tmp_path)
    request = _request(tmp_path)

    def event(tool: str, session: str) -> str:
        return json.dumps(
            {
                "type": "tool_use",
                "timestamp": 2,
                "sessionID": session,
                "part": {
                    "partID": f"prt_{tool}",
                    "sessionID": session,
                    "messageID": "msg_1",
                    "type": "tool",
                    "id": f"call_{tool}",
                    "tool": tool,
                    "state": {"status": "completed", "input": {}, "output": "x"},
                },
            }
        )

    stdout = "\n".join(
        [
            event("read", "ses_primary"),
            event("subagent", "ses_primary"),
            event("glob", "ses_child_context"),
            event("edit", "ses_child_style"),
            _text_event(),
        ]
    )
    fake = FakeDockerClient()
    fake.container.stdout = (stdout + "\n").encode("utf-8")

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == FORBIDDEN_TOOL_ERROR_CODE
    assert "edit" in (result.error_message or "")


def test_many_forbidden_tools_cannot_exceed_the_error_message_bound(tmp_path: Path) -> None:
    # A stream with many distinct unknown tools must still fit the 500-char
    # runs.error_message column (models.py check constraint).
    tools = tuple(f"unknown_tool_{index:03d}" for index in range(40))
    result = _run_with_tools(tmp_path, *tools)

    assert result.ok is False
    assert result.error_code == FORBIDDEN_TOOL_ERROR_CODE
    assert len(result.error_message or "") <= 500


def test_unnamed_tool_use_fails_closed(tmp_path: Path) -> None:
    """A ``tool_use`` event without a ``tool`` name still fails the run closed.

    The parser counts such an event but cannot name it; an unaudited tool use is
    exactly what the allowlist must catch, so the runner reports ``<unnamed>``.
    """
    settings = _settings(tmp_path)
    request = _request(tmp_path)
    unnamed = json.dumps(
        {
            "type": "tool_use",
            "sessionID": "ses_test",
            "part": {
                "partID": "prt_9",
                "sessionID": "ses_test",
                "messageID": "msg_1",
                "type": "tool",
                "id": "call_9",
                "state": {"status": "completed", "input": {}, "output": "x"},
            },
        }
    )
    fake = FakeDockerClient()
    fake.container.stdout = (unnamed + "\n" + _text_event() + "\n").encode("utf-8")

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == FORBIDDEN_TOOL_ERROR_CODE
    assert UNNAMED_TOOL in (result.error_message or "")


def test_tool_use_event_without_part_fails_closed(tmp_path: Path) -> None:
    """D-154/T-12 F-1: a ``tool_use`` event with no ``part`` fails closed.

    ``{"type":"tool_use"}`` used a tool the parser cannot name. It must count as
    an unaudited use (``<unnamed>``) so the run is terminal and never reaches
    validation/publication. This is the exact fail-open the verifier found: the
    event used to be counted only as malformed and vanished from the audit.
    """
    settings = _settings(tmp_path)
    request = _request(tmp_path)
    bare_tool_use = json.dumps({"type": "tool_use"})
    fake = FakeDockerClient()
    fake.container.stdout = (bare_tool_use + "\n" + _text_event() + "\n").encode("utf-8")

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == FORBIDDEN_TOOL_ERROR_CODE
    assert result.error_kind is RunnerErrorKind.SECURITY
    assert result.retryable is False
    assert result.counts.tool_use == 1
    assert result.tool_names == ()
    assert UNNAMED_TOOL in (result.error_message or "")
    # The run has final text but must not be treated as success.
    assert result.has_final_text is True
