"""GitHub ``pull_request`` webhook subset and PR filters.

Only the fields listed in ``docs/04-spec/spec.md`` §5.1 are modeled. The
payload is never persisted: the queue stores the normalized repository, PR
number and head SHA only.

Allowlist matching is fail closed (spec §1.3, §14): an entry is compared with
the exact lower-case ``owner/name``. A bare entry such as the spec default
``yandex-takehome`` can therefore never match a full repository name; there is
no fallback that compares only the repository name (closes Q-T1-1).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models import EventAction

SUPPORTED_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        EventAction.OPENED.value,
        EventAction.REOPENED.value,
        EventAction.READY_FOR_REVIEW.value,
        EventAction.SYNCHRONIZE.value,
    }
)
MAX_ACTION_CHARS: Final[int] = 50

_SHA_PATTERN = r"^[0-9a-fA-F]{40}$"
_REPO_FULL_NAME_PATTERN = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"


class IgnoreReason(StrEnum):
    """Stable machine-readable reasons for a 204 response."""

    ACTION_NOT_SUPPORTED = "action_not_supported"
    REPO_NOT_ALLOWLISTED = "repo_not_allowlisted"
    HEAD_REPO_MISSING = "head_repo_missing"
    BASE_REPO_MISSING = "base_repo_missing"
    REPO_ID_MISSING = "repo_id_missing"
    FORK = "fork"
    REPO_MISMATCH = "repo_mismatch"
    DRAFT = "draft"
    NOT_OPEN = "not_open"
    MERGED = "merged"
    STATE_UNKNOWN = "state_unknown"
    BOT_AUTHOR = "bot_author"
    AUTHOR_UNKNOWN = "author_unknown"


class GitHubUser(BaseModel):
    model_config = ConfigDict(extra="ignore")

    login: str = Field(min_length=1, max_length=100)
    type: str | None = Field(default=None, max_length=50)


class GitHubRepository(BaseModel):
    model_config = ConfigDict(extra="ignore")

    full_name: str = Field(min_length=3, max_length=255, pattern=_REPO_FULL_NAME_PATTERN)
    id: int | None = Field(default=None, ge=1)


class PullRequestHeadRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sha: str = Field(pattern=_SHA_PATTERN)
    ref: str | None = Field(default=None, max_length=255)
    repo: GitHubRepository | None = None


class PullRequestBaseRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # The spec subset does not use base.sha; keep it optional so a payload
    # containing only the listed fields is still accepted.
    sha: str | None = Field(default=None, pattern=_SHA_PATTERN)
    ref: str | None = Field(default=None, max_length=255)
    repo: GitHubRepository | None = None


class PullRequestPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    number: int | None = Field(default=None, ge=1)
    state: str | None = Field(default=None, max_length=20)
    draft: bool | None = None
    merged: bool | None = None
    user: GitHubUser | None = None
    title: str | None = None
    body: str | None = None
    html_url: str | None = None
    head: PullRequestHeadRef
    base: PullRequestBaseRef
    updated_at: datetime | None = None
    additions: int | None = Field(default=None, ge=0)
    deletions: int | None = Field(default=None, ge=0)
    changed_files: int | None = Field(default=None, ge=0)


class WebhookPayload(BaseModel):
    """The validated subset of a ``pull_request`` webhook payload."""

    model_config = ConfigDict(extra="ignore")

    action: str = Field(min_length=1, max_length=MAX_ACTION_CHARS)
    number: int | None = Field(default=None, ge=1)
    repository: GitHubRepository
    pull_request: PullRequestPayload

    @model_validator(mode="after")
    def _check_pr_number(self) -> WebhookPayload:
        top_level = self.number
        nested = self.pull_request.number
        if top_level is None and nested is None:
            raise ValueError("PR number is missing")
        if top_level is not None and nested is not None and top_level != nested:
            raise ValueError("top-level and pull_request numbers differ")
        return self

    @property
    def pr_number(self) -> int:
        if self.pull_request.number is not None:
            return self.pull_request.number
        if self.number is not None:
            return self.number
        # The model validator guarantees one of them is set.
        raise AssertionError("PR number was not validated")


@dataclass(frozen=True)
class AcceptedPullRequest:
    repo_full_name: str
    pr_number: int
    head_sha: str
    action: EventAction


@dataclass(frozen=True)
class FilterResult:
    accepted: AcceptedPullRequest | None
    reason: IgnoreReason | None = None

    @property
    def is_accepted(self) -> bool:
        return self.accepted is not None


def repo_in_allowlist(repo_full_name: str, allowlist: frozenset[str]) -> bool:
    """Return whether ``repo_full_name`` exactly matches an allowlist entry.

    Entries without ``/`` are bare repository names. They never match a full
    ``owner/name`` even when the short name is equal; fail closed.
    """
    normalized = repo_full_name.strip().lower()
    if not normalized or normalized.count("/") != 1:
        return False
    return any("/" in entry and entry.strip().lower() == normalized for entry in allowlist)


def evaluate_pull_request(
    payload: WebhookPayload,
    allowlist: frozenset[str],
) -> FilterResult:
    """Apply the spec §1.3 filters to a validated pull request payload."""
    repo_full_name = payload.repository.full_name.strip().lower()
    if not repo_in_allowlist(repo_full_name, allowlist):
        return FilterResult(accepted=None, reason=IgnoreReason.REPO_NOT_ALLOWLISTED)

    head_repo = payload.pull_request.head.repo
    if head_repo is None:
        return FilterResult(accepted=None, reason=IgnoreReason.HEAD_REPO_MISSING)
    base_repo = payload.pull_request.base.repo
    if base_repo is None:
        return FilterResult(accepted=None, reason=IgnoreReason.BASE_REPO_MISSING)

    head_name = head_repo.full_name.strip().lower()
    base_name = base_repo.full_name.strip().lower()
    if head_name != base_name:
        return FilterResult(accepted=None, reason=IgnoreReason.FORK)

    if payload.repository.id is None or head_repo.id is None or base_repo.id is None:
        return FilterResult(accepted=None, reason=IgnoreReason.REPO_ID_MISSING)
    if head_repo.id != base_repo.id or payload.repository.id != base_repo.id:
        return FilterResult(accepted=None, reason=IgnoreReason.FORK)

    if head_name != repo_full_name or base_name != repo_full_name:
        return FilterResult(accepted=None, reason=IgnoreReason.REPO_MISMATCH)

    try:
        action = EventAction(payload.action)
    except ValueError:
        # The route checks actions before calling this function; keep a
        # defensive fail-closed branch for direct callers.
        return FilterResult(accepted=None, reason=IgnoreReason.ACTION_NOT_SUPPORTED)

    if payload.pull_request.draft is None or payload.pull_request.merged is None:
        return FilterResult(accepted=None, reason=IgnoreReason.STATE_UNKNOWN)

    if bool(payload.pull_request.draft) and action != EventAction.READY_FOR_REVIEW:
        return FilterResult(accepted=None, reason=IgnoreReason.DRAFT)

    if (payload.pull_request.state or "").strip().lower() != "open":
        return FilterResult(accepted=None, reason=IgnoreReason.NOT_OPEN)

    if bool(payload.pull_request.merged):
        return FilterResult(accepted=None, reason=IgnoreReason.MERGED)

    author = payload.pull_request.user
    if author is None or not author.login.strip():
        return FilterResult(accepted=None, reason=IgnoreReason.AUTHOR_UNKNOWN)
    author_login = author.login.strip()
    author_type = (author.type or "").strip().lower()
    if author_type == "bot" or author_login.lower().endswith("[bot]"):
        return FilterResult(accepted=None, reason=IgnoreReason.BOT_AUTHOR)

    return FilterResult(
        accepted=AcceptedPullRequest(
            repo_full_name=repo_full_name,
            pr_number=payload.pr_number,
            head_sha=payload.pull_request.head.sha.strip().lower(),
            action=action,
        )
    )
