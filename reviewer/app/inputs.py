"""Builders for the read-only B input files (spec §5.8).

The payloads contain only the documented fields. Secrets, the database URL,
the webhook secret and the raw webhook payload are never part of them; the
checkout manager additionally rejects forbidden key names before writing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final
from uuid import UUID

from app.config import Settings
from app.github import PullRequestInfo, ReviewComment

REVIEW_EVENT: Final[str] = "COMMENT"


def build_task_payload(
    settings: Settings,
    *,
    run_id: UUID,
    repo_full_name: str,
    pr_number: int,
    head_sha: str,
    dry_run: bool,
) -> dict[str, object]:
    """Build ``task.json``: identifiers, caps and output policy for B."""
    return {
        "run_id": str(run_id),
        "repo": repo_full_name.strip().lower(),
        "pr_number": pr_number,
        "head_sha": head_sha.strip().lower(),
        "review_language": settings.review_language,
        "caps": {
            "findings": settings.max_findings,
            "inline_findings": settings.max_inline_findings,
            "summary_chars": settings.max_summary_chars,
            "finding_message_chars": settings.max_finding_message_chars,
            "finding_title_chars": settings.max_finding_title_chars,
        },
        "event": REVIEW_EVENT,
        "dry_run": dry_run,
    }


def build_pr_payload(pr: PullRequestInfo) -> dict[str, object]:
    """Build ``pr.json``: the allowed PR subset for B."""
    return {
        "title": pr.title,
        "body": pr.body,
        "author": pr.author_login,
        "base": {
            "ref": pr.base_ref,
        },
        "head": {
            "ref": pr.head_ref,
        },
        "additions": pr.additions,
        "deletions": pr.deletions,
        "changed_files": pr.changed_files,
    }


def build_comments_payload(
    comments: Sequence[ReviewComment],
) -> list[dict[str, object]]:
    """Build ``comments.json``: existing review comments as untrusted context."""
    return [
        {
            "id": comment.id,
            "author": comment.author_login,
            "body": comment.body,
            "path": comment.path,
            "line": comment.line,
            "side": comment.side,
            "created_at": comment.created_at,
            "in_reply_to_id": comment.in_reply_to_id,
        }
        for comment in comments
    ]


def assert_payload_keys(payload: Mapping[str, object], allowed: frozenset[str]) -> None:
    """Validate the top-level key set of a generated document."""
    unexpected = set(payload) - allowed
    if unexpected:
        raise ValueError(f"unexpected input keys: {sorted(unexpected)}")


__all__ = [
    "REVIEW_EVENT",
    "build_comments_payload",
    "build_pr_payload",
    "build_task_payload",
]
