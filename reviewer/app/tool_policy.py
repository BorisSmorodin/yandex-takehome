"""Runtime tool-allowlist audit for B (T-12, spec §7.3/§7.4, AC-26).

B is configured with a deny-all OpenCode permission set: only ``read``,
``grep``, ``glob``, the three product subagents and the ``review-output`` skill
are reachable. That configuration is the first line of defence; this module is
the second one. It compares the ``tool_names`` the runner parsed from the
OpenCode JSONL stream with the same allowlist and fails the run closed when B
used anything else (``edit``, ``shell``, ``webfetch``, an unknown tool, ...).

Fail closed means the run is reported with the stable code
:data:`FORBIDDEN_TOOL_ERROR_CODE` and ``retryable=False``, so the executor never
validates or publishes the review.

A tool name is not a secret, but it is model-controlled text: the value comes
from the assistant stream, not from this repository. Every name is therefore
matched exactly against the allowlist (no case folding, so ``READ`` is
forbidden) and sanitized/bounded before it reaches a log line or
``runs.error_message``.

Where the check runs: the runner captures the container log once, after
``wait()`` (T-6 architecture), so the earliest point where tools are visible is
the parsed stream in ``_build_result``. A per-event check would require
incremental log streaming, which is a T-6 change and not part of this task.
The run is still stopped before validation/publication, and a forbidden tool in
either the primary or any subagent session of the same stream is caught.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

__all__ = [
    "ALLOWED_TOOLS",
    "FORBIDDEN_TOOL_ERROR_CODE",
    "UNNAMED_TOOL",
    "audit_tool_use",
    "forbidden_tools",
    "safe_tool_name",
]

# One tool per allow rule in ``reviewer/agent/opencode.jsonc`` (permissions) and
# in the runtime tool set OpenCode exposes to the primary agent. ``skill`` is
# listed because the primary loads ``review-output``; subagents deny skills on
# their own permissions, so the union is the safe upper bound.
ALLOWED_TOOLS: Final[frozenset[str]] = frozenset({"read", "grep", "glob", "subagent", "skill"})

FORBIDDEN_TOOL_ERROR_CODE: Final[str] = "runner_forbidden_tool"
# Sentinel for a ``tool_use`` event that carried no tool name. The parser counts
# such an event but cannot name it, so it must be treated as a violation: an
# unaudited tool use is exactly the case the allowlist exists to catch.
UNNAMED_TOOL: Final[str] = "<unnamed>"

_MAX_TOOL_NAME_CHARS: Final[int] = 64
_UNSAFE_TOOL_CHARS: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9_.:-]")


def safe_tool_name(name: str) -> str:
    """Bound and neutralize a model-supplied tool name before logging it.

    Tool names live in the assistant stream and are untrusted text. Identifier
    characters are kept so the operator can act on the evidence; everything
    else becomes ``?`` and the value is truncated.
    """
    cleaned = _UNSAFE_TOOL_CHARS.sub("?", name)[:_MAX_TOOL_NAME_CHARS]
    return cleaned or "?"


def forbidden_tools(tool_names: Iterable[str]) -> tuple[str, ...]:
    """Return the distinct tools outside :data:`ALLOWED_TOOLS`, in stream order.

    Names are compared exactly: an unknown spelling is a policy violation, not
    a reason to guess what the model meant. The returned names are sanitized;
    callers use them for logs and for the failure message only.
    """
    seen: list[str] = []
    for name in tool_names:
        if name in ALLOWED_TOOLS:
            continue
        rendered = safe_tool_name(name)
        if rendered not in seen:
            seen.append(rendered)
    return tuple(seen)


def audit_tool_use(tool_names: Iterable[str], tool_use_events: int) -> tuple[str, ...]:
    """Return forbidden tools, including the case of an unnamed tool use.

    ``tool_use_events`` is the number of ``tool_use`` events the parser counted.
    When it exceeds the number of *named* tools, at least one tool use carried
    no name; that use cannot be checked and is therefore reported as
    :data:`UNNAMED_TOOL` (fail closed). Counts are non-negative integers from the
    parser, so the comparison cannot be fooled by model text.
    """
    names = tuple(tool_names)
    violations = list(forbidden_tools(names))
    if tool_use_events > len(names) and UNNAMED_TOOL not in violations:
        violations.append(UNNAMED_TOOL)
    return tuple(violations)
