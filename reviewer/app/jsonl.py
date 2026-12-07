"""Parser for the OpenCode ``--format json`` JSONL stream (spec §7.4/§7.5).

The parser is deliberately data-only: it never logs event contents, so PR text,
tool arguments, tool output and provider errors do not leak into worker logs.
``OpenCodeRunner`` decides what is safe to log and what to return.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, cast

__all__ = [
    "ErrorClassification",
    "JsonlCounts",
    "JsonlError",
    "ParsedJsonl",
    "RunnerErrorKind",
    "classify_error",
    "parse_jsonl",
]

_MAX_MALFORMED_LINES: Final[int] = 50


class RunnerErrorKind(StrEnum):
    """Stable error classes shared by the runner and its caller (T-7/T-9)."""

    AUTH = "auth"
    NETWORK = "network"
    PROVIDER = "provider"
    TIMEOUT = "timeout"
    EXIT = "exit"
    PROTOCOL = "protocol"
    DOCKER = "docker"
    CONFIG = "config"
    CANCELLED = "cancelled"
    INTERNAL = "internal"
    # B used a tool outside the product allowlist; the run fails closed (T-12).
    SECURITY = "security"


@dataclass(frozen=True)
class JsonlError:
    """An ``error`` event, with no logging side effects."""

    type: str
    message: str
    status: int | None = None


@dataclass(frozen=True)
class JsonlCounts:
    """Event counters used for logs and metadata; no event contents."""

    text: int = 0
    tool_use: int = 0
    step_start: int = 0
    step_finish: int = 0
    error: int = 0
    retry: int = 0
    background_wait: int = 0
    unknown: int = 0
    malformed: int = 0


@dataclass(frozen=True)
class ParsedJsonl:
    """The result of one ``opencode run --format json`` stream."""

    final_text: str
    session_id: str | None
    tokens_input: int | None
    tokens_output: int | None
    errors: tuple[JsonlError, ...]
    tool_names: tuple[str, ...]
    counts: JsonlCounts
    last_retry_attempt: int | None = None
    background_jobs: int = 0
    malformed_line_numbers: tuple[int, ...] = ()

    @property
    def has_final_text(self) -> bool:
        return bool(self.final_text.strip())


@dataclass(frozen=True)
class ErrorClassification:
    """How a failed run should be retried by the caller."""

    kind: RunnerErrorKind
    code: str
    retryable: bool


@dataclass
class _Builder:
    text_parts: list[str] = field(default_factory=list)
    session_id: str | None = None
    tokens_input: int | None = None
    tokens_output: int | None = None
    errors: list[JsonlError] = field(default_factory=list)
    tool_names: list[str] = field(default_factory=list)
    step_finish_ids: set[str] = field(default_factory=set)
    text: int = 0
    tool_use: int = 0
    step_start: int = 0
    step_finish: int = 0
    error: int = 0
    retry: int = 0
    background_wait: int = 0
    unknown: int = 0
    malformed: int = 0
    last_retry_attempt: int | None = None
    background_jobs: int = 0
    malformed_line_numbers: list[int] = field(default_factory=list)

    def mark_malformed(self, line_number: int) -> None:
        self.malformed += 1
        if len(self.malformed_line_numbers) < _MAX_MALFORMED_LINES:
            self.malformed_line_numbers.append(line_number)

    def add_text(self, event: Mapping[str, object], part: Mapping[str, object]) -> None:
        text = part.get("text")
        if not isinstance(text, str):
            return
        self.text += 1
        self.text_parts.append(text)
        self._record_session(event, part)

    def add_tool(self, event: Mapping[str, object], part: Mapping[str, object]) -> None:
        self.tool_use += 1
        name = part.get("tool")
        if isinstance(name, str) and name:
            self.tool_names.append(name)
        self._record_session(event, part)

    def add_step_finish(self, event: Mapping[str, object], part: Mapping[str, object]) -> None:
        self.step_finish += 1
        self._record_session(event, part)
        part_id = part.get("id")
        if isinstance(part_id, str) and part_id:
            if part_id in self.step_finish_ids:
                # Reconcile can repeat a part that was already streamed live.
                return
            self.step_finish_ids.add(part_id)
        tokens = _as_mapping(part.get("tokens"))
        if tokens is None:
            tokens = _as_mapping(event.get("tokens"))
        if tokens is None:
            return
        input_tokens = _as_int(tokens.get("input"))
        output_tokens = _as_int(tokens.get("output"))
        if input_tokens is not None:
            self.tokens_input = (self.tokens_input or 0) + input_tokens
        if output_tokens is not None:
            self.tokens_output = (self.tokens_output or 0) + output_tokens

    def add_error(self, event: Mapping[str, object]) -> None:
        error = _as_mapping(event.get("error"))
        if error is None:
            return
        self.error += 1
        error_type = _as_str(error.get("type")) or "unknown"
        message = _as_str(error.get("message")) or ""
        status = _as_int(error.get("status"))
        self.errors.append(JsonlError(type=error_type, message=message, status=status))
        self._record_session(event, None)

    def add_retry(self, event: Mapping[str, object]) -> None:
        self.retry += 1
        attempt = _as_int(event.get("attempt"))
        if attempt is not None:
            self.last_retry_attempt = attempt
        self._record_session(event, None)

    def add_background_wait(self, event: Mapping[str, object]) -> None:
        self.background_wait += 1
        jobs = event.get("jobs")
        if isinstance(jobs, list):
            self.background_jobs += len(jobs)
        self._record_session(event, None)

    def _record_session(
        self,
        event: Mapping[str, object],
        part: Mapping[str, object] | None,
    ) -> None:
        if self.session_id is not None:
            return
        session_id = _as_str(event.get("sessionID"))
        if session_id is None and part is not None:
            session_id = _as_str(part.get("sessionID"))
        if session_id:
            self.session_id = session_id

    def finish(self) -> ParsedJsonl:
        return ParsedJsonl(
            final_text="".join(self.text_parts),
            session_id=self.session_id,
            tokens_input=self.tokens_input,
            tokens_output=self.tokens_output,
            errors=tuple(self.errors),
            tool_names=tuple(self.tool_names),
            counts=JsonlCounts(
                text=self.text,
                tool_use=self.tool_use,
                step_start=self.step_start,
                step_finish=self.step_finish,
                error=self.error,
                retry=self.retry,
                background_wait=self.background_wait,
                unknown=self.unknown,
                malformed=self.malformed,
            ),
            last_retry_attempt=self.last_retry_attempt,
            background_jobs=self.background_jobs,
            malformed_line_numbers=tuple(self.malformed_line_numbers),
        )


def parse_jsonl(lines: Iterable[str]) -> ParsedJsonl:
    """Parse stdout lines, tolerating and counting malformed/unknown lines.

    The parser deliberately does not raise on malformed JSON: spec §7.4 says
    invalid JSONL lines are logged and ignored. Callers decide whether the
    resulting final text is sufficient (T-7 repair).
    """
    builder = _Builder()
    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            builder.mark_malformed(line_number)
            continue
        if not isinstance(event, dict):
            builder.mark_malformed(line_number)
            continue
        event_type = event.get("type")
        if not isinstance(event_type, str):
            builder.mark_malformed(line_number)
            continue

        part = _as_mapping(event.get("part"))
        if event_type == "text":
            if part is None or not isinstance(part.get("text"), str):
                builder.mark_malformed(line_number)
            else:
                builder.add_text(event, part)
        elif event_type == "tool_use":
            if part is None:
                # Fail closed (D-154): a ``tool_use`` event without ``part``
                # still used a tool, the parser just cannot name it. The event
                # is counted (so ``audit_tool_use`` sees ``tool_use`` > named
                # tools and reports ``<unnamed>``) and the line is kept as
                # malformed for observability. Dropping the count here would
                # let an unaudited tool use slip past the allowlist.
                builder.tool_use += 1
                builder.mark_malformed(line_number)
            else:
                builder.add_tool(event, part)
        elif event_type == "step_start":
            builder.step_start += 1
            builder._record_session(event, part)
        elif event_type == "step_finish":
            if part is None:
                builder.mark_malformed(line_number)
            else:
                builder.add_step_finish(event, part)
        elif event_type == "error":
            if _as_mapping(event.get("error")) is None:
                builder.mark_malformed(line_number)
            else:
                builder.add_error(event)
        elif event_type == "retry":
            builder.add_retry(event)
        elif event_type == "background_wait":
            builder.add_background_wait(event)
        else:
            builder.unknown += 1
    return builder.finish()


def classify_error(error: JsonlError) -> ErrorClassification:
    """Map an ``error`` event to the runner's stable retry classes."""
    error_type = error.type.strip().lower()
    message = error.message.strip().lower()
    status = error.status

    if (
        status in {401, 403}
        or "auth" in error_type
        or "unauthorized" in message
        or "forbidden" in message
        or "invalid api key" in message
        or "api key is invalid" in message
    ):
        return ErrorClassification(RunnerErrorKind.AUTH, "provider_auth", retryable=False)
    if "timeout" in error_type or "timed out" in message or "timeout" in message:
        return ErrorClassification(RunnerErrorKind.TIMEOUT, "provider_timeout", retryable=True)
    if (
        "network" in error_type
        or "connection" in error_type
        or "econnrefused" in message
        or "enotfound" in message
        or "fetch failed" in message
        or "connection refused" in message
        or "dns" in message
    ):
        return ErrorClassification(RunnerErrorKind.NETWORK, "provider_network", retryable=True)
    if "aborted" in error_type or "interrupted" in error_type:
        return ErrorClassification(RunnerErrorKind.CANCELLED, "runner_cancelled", retryable=False)
    if error_type.startswith("provider."):
        retryable = not any(marker in error_type for marker in ("quota", "budget", "invalid"))
        return ErrorClassification(RunnerErrorKind.PROVIDER, "provider_error", retryable=retryable)
    if status is not None and status >= 500:
        return ErrorClassification(RunnerErrorKind.PROVIDER, "provider_error", retryable=True)
    if status == 429:
        return ErrorClassification(
            RunnerErrorKind.PROVIDER, "provider_rate_limited", retryable=True
        )
    return ErrorClassification(RunnerErrorKind.PROVIDER, "opencode_error", retryable=True)


def _as_mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, Mapping):
        return cast(Mapping[str, object], value)
    return None


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None
