"""Factories for GitHub pull request webhook fixtures used by T-3 tests."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

REPO_FULL_NAME = "borissmorodin/yandex-takehome"
REPO_ID = 123456
PR_NUMBER = 42
HEAD_SHA = "a" * 40
OLD_HEAD_SHA = "b" * 40
NEW_HEAD_SHA = "c" * 40
WEBHOOK_SECRET = "test-webhook-secret"


def make_pull_request_payload(
    *,
    action: str = "opened",
    repo_full_name: str = REPO_FULL_NAME,
    repository_id: int | None = REPO_ID,
    pr_number: int = PR_NUMBER,
    head_sha: str = HEAD_SHA,
    state: str = "open",
    draft: bool = False,
    merged: bool = False,
    author_login: str = "borissmorodin",
    author_type: str = "User",
    head_repo_full_name: str | None = REPO_FULL_NAME,
    head_repo_id: int | None = REPO_ID,
    base_repo_full_name: str | None = REPO_FULL_NAME,
    base_repo_id: int | None = REPO_ID,
    include_head_repo: bool = True,
    include_base_repo: bool = True,
    include_user: bool = True,
    title: str = "Add webhook intake",
    body: str = "Please review the webhook intake.",
) -> dict[str, Any]:
    """Return a realistic ``pull_request`` webhook payload subset."""
    head_repo: dict[str, Any] | None = None
    if include_head_repo:
        head_repo = {"full_name": head_repo_full_name, "id": head_repo_id}
    base_repo: dict[str, Any] | None = None
    if include_base_repo:
        base_repo = {"full_name": base_repo_full_name, "id": base_repo_id}

    user: dict[str, Any] | None = None
    if include_user:
        user = {"login": author_login, "type": author_type}

    repository: dict[str, Any] = {"full_name": repo_full_name}
    if repository_id is not None:
        repository["id"] = repository_id

    return {
        "action": action,
        "number": pr_number,
        "repository": repository,
        "pull_request": {
            "number": pr_number,
            "state": state,
            "draft": draft,
            "merged": merged,
            "user": user,
            "title": title,
            "body": body,
            "html_url": f"https://github.com/{repo_full_name}/pull/{pr_number}",
            "head": {
                "sha": head_sha,
                "ref": "feature/webhook",
                "repo": head_repo,
            },
            "base": {
                "sha": "0" * 40,
                "ref": "main",
                "repo": base_repo,
            },
            "updated_at": "2026-12-02T12:00:00Z",
            "additions": 10,
            "deletions": 2,
            "changed_files": 2,
        },
    }


def sign_body(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def webhook_headers(
    *,
    delivery_id: str,
    body: bytes,
    event: str = "pull_request",
    secret: str = WEBHOOK_SECRET,
    signature: str | None = None,
) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery_id,
        "X-Hub-Signature-256": signature if signature is not None else sign_body(body, secret),
    }
