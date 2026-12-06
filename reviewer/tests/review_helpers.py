"""Shared fixtures and builders for review JSON tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from app.review_validation import ReviewContext

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "review"
REPO = "owner/repo"
PR_NUMBER = 42
HEAD_SHA = "a" * 40
CONTEXT = ReviewContext(repo=REPO, pr_number=PR_NUMBER, head_sha=HEAD_SHA)


def diff_text() -> str:
    return (FIXTURES / "diff.patch").read_text(encoding="utf-8")


def valid_payload() -> dict[str, object]:
    loaded = json.loads((FIXTURES / "valid_review.json").read_text(encoding="utf-8"))
    return cast("dict[str, object]", loaded)


def wrap_json(raw_json: str) -> str:
    return f"Here is the review.\n\nBEGIN_REVIEW_JSON\n{raw_json}\nEND_REVIEW_JSON\n"


def valid_response() -> str:
    return wrap_json((FIXTURES / "valid_review.json").read_text(encoding="utf-8"))


def finding(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "F-1",
        "severity": "major",
        "path": "src/app.py",
        "line": 3,
        "side": "RIGHT",
        "start_line": None,
        "start_side": None,
        "title": "Unhandled provider error",
        "message": "The provider call is not wrapped: a timeout returns a 500.",
    }
    payload.update(overrides)
    return payload


def payload_with_findings(findings: list[dict[str, object]]) -> dict[str, object]:
    payload = valid_payload()
    payload["findings"] = findings
    return payload
