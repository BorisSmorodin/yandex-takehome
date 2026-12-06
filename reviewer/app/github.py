"""GitHub REST client for PR preparation and review publication.

T-4 needs three read operations before the B runner starts (PR state/head SHA,
diff and existing review comments). T-8 adds the write path required by spec
§4.5/§5.7/§8.3: authenticated user, review listing/reading and one review POST
with ``event=COMMENT``.

Only the PAT owner (C) constructs this client; the token is sent in an
``Authorization`` header and is never included in error messages, reprs or
logs. Response bodies are parsed into the narrow dataclasses below and are not
persisted by this module.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Protocol
from urllib.parse import quote

import httpx

from app.config import Settings

GITHUB_API_VERSION: Final[str] = "2022-11-28"
GITHUB_JSON_ACCEPT: Final[str] = "application/vnd.github+json"
GITHUB_DIFF_ACCEPT: Final[str] = "application/vnd.github.v3.diff"
MAX_PULL_REQUEST_DIFF_BYTES: Final[int] = 20 * 1024 * 1024
MAX_REVIEW_COMMENTS: Final[int] = 100
MAX_REVIEW_PAGES: Final[int] = 10
REVIEWS_PER_PAGE: Final[int] = 100
MAX_OPEN_PULL_REQUESTS: Final[int] = 100
REVIEW_EVENT_COMMENT: Final[str] = "COMMENT"

_REPO_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_POSITION_ERROR_FIELDS: Final[frozenset[str]] = frozenset(
    {"line", "side", "start_line", "start_side", "path", "position", "diff_hunk"}
)
_POSITION_ERROR_MARKERS: Final[tuple[str, ...]] = (
    "line must be part of the diff",
    "path must be part of the diff",
    "pull_request_review_thread",
    "diff hunk",
    "start_line",
    "start_side",
    "position",
)


class GitHubError(Exception):
    """Base class for sanitized GitHub failures."""

    code: str = "github_error"

    def __init__(self, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(self.code)


class GitHubAuthError(GitHubError):
    """401/403 that is not a rate limit: the PAT is missing or lacks access."""

    code = "auth_failed"


class GitHubNotFoundError(GitHubError):
    """404: PR or repository is gone."""

    code = "not_found"


class GitHubRateLimitError(GitHubError):
    """429 or a 403 with exhausted primary rate limit."""

    code = "rate_limited"

    def __init__(self, retry_after_seconds: float | None = None) -> None:
        super().__init__()
        self.retry_after_seconds = retry_after_seconds


class GitHubTransientError(GitHubError):
    """5xx or a network failure: the job may be retried with backoff."""

    code = "github_unavailable"

    def __init__(self, retry_after_seconds: float | None = None) -> None:
        super().__init__()
        self.retry_after_seconds = retry_after_seconds


class GitHubResponseError(GitHubError):
    """Malformed or oversized response; retrying the same request is useless."""

    code = "github_bad_response"


class GitHubUnprocessableError(GitHubResponseError):
    """422 from the review API.

    ``position_related`` tells the publisher whether dropping inline comments
    and retrying summary-only once is appropriate (spec §8.3). The raw GitHub
    error body is never stored or included in the exception string.
    """

    code = "github_unprocessable"

    def __init__(self, *, position_related: bool, fields: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.position_related = position_related
        self.fields = fields


@dataclass(frozen=True)
class PullRequestInfo:
    """The GitHub fields needed to validate and prepare one run."""

    repo_full_name: str
    number: int
    head_sha: str
    head_ref: str | None
    base_ref: str | None
    base_sha: str | None
    state: str
    draft: bool
    merged: bool
    title: str
    body: str
    author_login: str
    html_url: str | None
    additions: int | None
    deletions: int | None
    changed_files: int | None
    head_repo_full_name: str | None = None
    head_repo_id: int | None = None
    base_repo_full_name: str | None = None
    base_repo_id: int | None = None

    def __repr__(self) -> str:
        # The title/body are untrusted PR text; keep them out of repr/logs.
        return (
            f"PullRequestInfo(repo_full_name={self.repo_full_name!r}, "
            f"number={self.number}, head_sha={self.head_sha!r}, "
            f"state={self.state!r}, draft={self.draft}, merged={self.merged})"
        )


@dataclass(frozen=True)
class PullRequestSummary:
    """The narrow PR shape needed by polling reconciliation (spec §4.2).

    List responses contain untrusted PR text, but polling only needs identity,
    same-repo facts, state and the updated-at cursor; title/body are neither
    modeled nor logged.
    """

    repo_full_name: str
    number: int
    head_sha: str
    head_repo_full_name: str | None
    head_repo_id: int | None
    base_repo_full_name: str | None
    base_repo_id: int | None
    state: str
    draft: bool
    merged: bool
    author_login: str | None
    author_type: str | None
    updated_at: datetime

    def __repr__(self) -> str:
        return (
            f"PullRequestSummary(repo_full_name={self.repo_full_name!r}, "
            f"number={self.number}, head_sha={self.head_sha!r}, "
            f"state={self.state!r}, draft={self.draft}, merged={self.merged}, "
            f"updated_at={self.updated_at!r})"
        )


@dataclass(frozen=True)
class PullRequestPage:
    """One page of open pull requests plus its conditional-request validator."""

    items: tuple[PullRequestSummary, ...]
    etag: str | None
    not_modified: bool
    has_next: bool = False

    def __repr__(self) -> str:
        return (
            f"PullRequestPage(items={len(self.items)}, etag={self.etag!r}, "
            f"not_modified={self.not_modified}, has_next={self.has_next})"
        )


@dataclass(frozen=True)
class ReviewComment:
    """The existing review comment subset forwarded to B as context."""

    id: int
    author_login: str | None
    body: str
    path: str | None
    line: int | None
    side: str | None
    created_at: str | None
    in_reply_to_id: int | None

    def __repr__(self) -> str:
        return (
            f"ReviewComment(id={self.id}, author_login={self.author_login!r}, "
            f"path={self.path!r}, line={self.line})"
        )


@dataclass(frozen=True)
class ReviewInfo:
    """A submitted/pending review returned by the GitHub API.

    ``body`` and ``user_login`` are untrusted external text and are not part of
    ``repr``. The publisher uses id/commit/user/time/body for check-then-create.
    """

    id: int
    commit_id: str | None
    body: str
    user_login: str | None
    submitted_at: datetime | None
    html_url: str | None
    state: str | None

    def __repr__(self) -> str:
        return (
            f"ReviewInfo(id={self.id}, commit_id={self.commit_id!r}, "
            f"user_login={self.user_login!r}, submitted_at={self.submitted_at!r}, "
            f"state={self.state!r})"
        )


@dataclass(frozen=True)
class ReviewCommentInput:
    """One inline comment in the exact shape accepted by the review API."""

    path: str
    line: int
    side: str
    body: str
    start_line: int | None = None
    start_side: str | None = None

    def __repr__(self) -> str:
        return (
            f"ReviewCommentInput(path={self.path!r}, line={self.line}, "
            f"side={self.side!r}, start_line={self.start_line}, "
            f"start_side={self.start_side!r})"
        )


class PullRequestProvider(Protocol):
    """Read-only GitHub operations required by the worker."""

    async def get_pull_request(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> PullRequestInfo: ...

    async def get_pull_request_diff(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> bytes: ...

    async def list_review_comments(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> list[ReviewComment]: ...


class PullRequestListProvider(Protocol):
    """Read-only GitHub operations required by polling reconciliation."""

    async def list_open_pull_requests(
        self,
        repo_full_name: str,
        *,
        etag: str | None = None,
        page: int = 1,
    ) -> PullRequestPage: ...

    async def get_pull_request(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> PullRequestInfo: ...


class ReviewPublicationProvider(Protocol):
    """GitHub operations required by the publisher (T-8)."""

    async def get_pull_request(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> PullRequestInfo: ...

    async def get_authenticated_user(self) -> str: ...

    async def list_reviews(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> list[ReviewInfo]: ...

    async def get_review(
        self,
        repo_full_name: str,
        pr_number: int,
        review_id: int,
    ) -> ReviewInfo: ...

    async def create_review(
        self,
        repo_full_name: str,
        pr_number: int,
        *,
        commit_id: str,
        body: str,
        comments: Sequence[ReviewCommentInput],
    ) -> ReviewInfo: ...


def _repo_path(repo_full_name: str) -> str:
    normalized = repo_full_name.strip().lower()
    if _REPO_FULL_NAME_RE.fullmatch(normalized) is None:
        raise GitHubResponseError("invalid_repo_name")
    owner, name = normalized.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise GitHubResponseError("invalid_repo_name")
    return f"{quote(owner, safe='')}/{quote(name, safe='')}"


def _require_mapping(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key)
    if not isinstance(value, Mapping):
        raise GitHubResponseError("github_bad_response")
    return value


def _optional_mapping(data: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise GitHubResponseError("github_bad_response")
    return value


def _optional_str(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise GitHubResponseError("github_bad_response")
    return value


def _required_str(data: Mapping[str, Any], key: str) -> str:
    value = _optional_str(data, key)
    if value is None:
        raise GitHubResponseError("github_bad_response")
    return value


def _optional_int(data: Mapping[str, Any], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise GitHubResponseError("github_bad_response")
    return int(value)


def _required_bool(data: Mapping[str, Any], key: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise GitHubResponseError("github_bad_response")
    return value


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    if raw is not None:
        try:
            seconds = float(raw.strip())
        except ValueError:
            return None
        return max(seconds, 0.0)
    return None


def _rate_limit_exhausted(headers: httpx.Headers) -> bool:
    remaining = headers.get("x-ratelimit-remaining")
    return isinstance(remaining, str) and remaining.strip() == "0"


def _link_has_next(link: str | None) -> bool:
    """Return whether a Link header advertises ``rel=\"next\"``."""
    if not link:
        return False
    return any('rel="next"' in part for part in link.split(","))


def parse_pull_request(payload: Mapping[str, Any], *, repo_full_name: str) -> PullRequestInfo:
    """Validate and narrow a GitHub pull request payload."""
    head = _require_mapping(payload, "head")
    base = _require_mapping(payload, "base")
    user = _optional_mapping(payload, "user")

    head_sha = _required_str(head, "sha").strip().lower()
    if _SHA_RE.fullmatch(head_sha) is None:
        raise GitHubResponseError("github_bad_response")
    base_sha_value = _optional_str(base, "sha")
    base_sha = base_sha_value.strip().lower() if base_sha_value is not None else None
    if base_sha is not None and _SHA_RE.fullmatch(base_sha) is None:
        raise GitHubResponseError("github_bad_response")

    number = _optional_int(payload, "number")
    if number is None or number <= 0:
        raise GitHubResponseError("github_bad_response")

    author_login = ""
    if user is not None:
        login = _optional_str(user, "login")
        if login is not None:
            author_login = login.strip()

    head_repo = _optional_mapping(head, "repo")
    base_repo = _optional_mapping(base, "repo")

    return PullRequestInfo(
        repo_full_name=repo_full_name,
        number=number,
        head_sha=head_sha,
        head_ref=_optional_str(head, "ref"),
        base_ref=_optional_str(base, "ref"),
        base_sha=base_sha,
        state=_required_str(payload, "state").strip().lower(),
        draft=_required_bool(payload, "draft"),
        merged=_required_bool(payload, "merged"),
        title=_optional_str(payload, "title") or "",
        body=_optional_str(payload, "body") or "",
        author_login=author_login,
        html_url=_optional_str(payload, "html_url"),
        additions=_optional_int(payload, "additions"),
        deletions=_optional_int(payload, "deletions"),
        changed_files=_optional_int(payload, "changed_files"),
        head_repo_full_name=(
            _optional_str(head_repo, "full_name") if head_repo is not None else None
        ),
        head_repo_id=_optional_int(head_repo, "id") if head_repo is not None else None,
        base_repo_full_name=(
            _optional_str(base_repo, "full_name") if base_repo is not None else None
        ),
        base_repo_id=_optional_int(base_repo, "id") if base_repo is not None else None,
    )


def parse_pull_request_summary(
    payload: Mapping[str, Any],
    *,
    repo_full_name: str,
) -> PullRequestSummary:
    """Validate and narrow one pull request returned by the list endpoint.

    ``head.repo`` may be absent when the source repository was deleted. The
    polling filter treats that as ``head_repo_missing`` and skips the PR.
    """
    head = _require_mapping(payload, "head")
    base = _require_mapping(payload, "base")
    user = _optional_mapping(payload, "user")

    head_sha = _required_str(head, "sha").strip().lower()
    if _SHA_RE.fullmatch(head_sha) is None:
        raise GitHubResponseError("github_bad_response")

    number = _optional_int(payload, "number")
    if number is None or number <= 0:
        raise GitHubResponseError("github_bad_response")

    updated_at = parse_github_timestamp(_required_str(payload, "updated_at"))
    if updated_at is None:
        raise GitHubResponseError("github_bad_response")

    head_repo = _optional_mapping(head, "repo")
    base_repo = _optional_mapping(base, "repo")

    author_login: str | None = None
    author_type: str | None = None
    if user is not None:
        login = _optional_str(user, "login")
        author_login = login.strip() if login is not None else None
        author_type = _optional_str(user, "type")

    # ``GET /pulls`` returns the ``pull-request-simple`` schema: it has
    # ``merged_at``/``draft`` but no top-level ``merged`` boolean (F-1). Accept
    # ``merged`` when a caller supplies the full schema and otherwise derive
    # it from ``merged_at``.
    draft_value = payload.get("draft")
    if draft_value is None:
        draft = False
    elif isinstance(draft_value, bool):
        draft = draft_value
    else:
        raise GitHubResponseError("github_bad_response")

    merged_at_value = payload.get("merged_at")
    if merged_at_value is not None and not isinstance(merged_at_value, str):
        raise GitHubResponseError("github_bad_response")
    merged_from_at = bool(merged_at_value and merged_at_value.strip())
    merged_value = payload.get("merged")
    if merged_value is None:
        merged = merged_from_at
    elif isinstance(merged_value, bool):
        merged = merged_value or merged_from_at
    else:
        raise GitHubResponseError("github_bad_response")

    return PullRequestSummary(
        repo_full_name=repo_full_name.strip().lower(),
        number=number,
        head_sha=head_sha,
        head_repo_full_name=(
            _optional_str(head_repo, "full_name") if head_repo is not None else None
        ),
        head_repo_id=_optional_int(head_repo, "id") if head_repo is not None else None,
        base_repo_full_name=(
            _optional_str(base_repo, "full_name") if base_repo is not None else None
        ),
        base_repo_id=_optional_int(base_repo, "id") if base_repo is not None else None,
        state=_required_str(payload, "state").strip().lower(),
        draft=draft,
        merged=merged,
        author_login=author_login,
        author_type=author_type,
        updated_at=updated_at,
    )


def parse_review_comment(payload: Mapping[str, Any]) -> ReviewComment:
    comment_id = _optional_int(payload, "id")
    if comment_id is None:
        raise GitHubResponseError("github_bad_response")
    user = _optional_mapping(payload, "user")
    author_login = None
    if user is not None:
        login = _optional_str(user, "login")
        author_login = login.strip() if login is not None else None
    body = _optional_str(payload, "body")
    return ReviewComment(
        id=comment_id,
        author_login=author_login,
        body=body or "",
        path=_optional_str(payload, "path"),
        line=_optional_int(payload, "line") or _optional_int(payload, "original_line"),
        side=_optional_str(payload, "side"),
        created_at=_optional_str(payload, "created_at"),
        in_reply_to_id=_optional_int(payload, "in_reply_to_id"),
    )


def parse_github_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO-8601 GitHub timestamp into an aware UTC datetime."""
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GitHubResponseError("github_bad_response") from exc
    if parsed.tzinfo is None:
        raise GitHubResponseError("github_bad_response")
    return parsed.astimezone(UTC)


def parse_review(payload: Mapping[str, Any]) -> ReviewInfo:
    """Validate and narrow one GitHub review object."""
    review_id = _optional_int(payload, "id")
    if review_id is None or review_id <= 0:
        raise GitHubResponseError("github_bad_response")

    commit_value = _optional_str(payload, "commit_id")
    commit_id = commit_value.strip().lower() if commit_value is not None else None
    if commit_id is not None and _SHA_RE.fullmatch(commit_id) is None:
        raise GitHubResponseError("github_bad_response")

    user = _optional_mapping(payload, "user")
    user_login: str | None = None
    if user is not None:
        login = _optional_str(user, "login")
        user_login = login.strip() if login is not None and login.strip() else None

    return ReviewInfo(
        id=review_id,
        commit_id=commit_id,
        body=_optional_str(payload, "body") or "",
        user_login=user_login,
        submitted_at=parse_github_timestamp(_optional_str(payload, "submitted_at")),
        html_url=_optional_str(payload, "html_url"),
        state=_optional_str(payload, "state"),
    )


def _parse_unprocessable(response: httpx.Response) -> GitHubUnprocessableError:
    """Classify a 422 without exposing the raw error body."""
    position_related = False
    fields: set[str] = set()
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, Mapping):
        raw_errors = payload.get("errors")
        if isinstance(raw_errors, list):
            for item in raw_errors:
                if not isinstance(item, Mapping):
                    continue
                field = item.get("field")
                if isinstance(field, str):
                    normalized = field.strip().lower()
                    if normalized in _POSITION_ERROR_FIELDS:
                        fields.add(normalized)
                        position_related = True
                code = item.get("code")
                if isinstance(code, str) and "position" in code.casefold():
                    position_related = True
        message = payload.get("message")
        if isinstance(message, str) and _looks_like_position_message(message):
            position_related = True
    return GitHubUnprocessableError(
        position_related=position_related,
        fields=tuple(sorted(fields)),
    )


def _looks_like_position_message(message: str) -> bool:
    lowered = message.casefold()
    return any(marker in lowered for marker in _POSITION_ERROR_MARKERS)


def _json_mapping(response: httpx.Response) -> Mapping[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise GitHubResponseError("github_bad_response") from exc
    if not isinstance(payload, Mapping):
        raise GitHubResponseError("github_bad_response")
    return payload


def _json_list(response: httpx.Response) -> list[Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise GitHubResponseError("github_bad_response") from exc
    if not isinstance(payload, list):
        raise GitHubResponseError("github_bad_response")
    return payload


def _comment_payload(comment: ReviewCommentInput) -> dict[str, object]:
    if (
        not comment.path
        or comment.line < 1
        or comment.side not in {"LEFT", "RIGHT"}
        or not comment.body.strip()
    ):
        raise GitHubResponseError("github_bad_response")
    payload: dict[str, object] = {
        "path": comment.path,
        "line": comment.line,
        "side": comment.side,
        "body": comment.body,
    }
    if comment.start_line is not None:
        if (
            comment.start_side is None
            or comment.start_side != comment.side
            or comment.start_line < 1
            or comment.start_line > comment.line
        ):
            raise GitHubResponseError("github_bad_response")
        payload["start_line"] = comment.start_line
        payload["start_side"] = comment.start_side
    elif comment.start_side is not None:
        raise GitHubResponseError("github_bad_response")
    return payload


class GitHubClient:
    """Small async GitHub client with typed error classification.

    The instance owns an ``httpx.AsyncClient`` unless one is injected for
    tests; :meth:`aclose` only closes the owned client.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self._settings = settings
        self._owned_client = client is None
        timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else float(settings.checkout_timeout_seconds)
        )
        self._client = client if client is not None else httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        if self._owned_client:
            await self._client.aclose()

    def _headers(self, accept: str) -> dict[str, str]:
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": "reviewer-worker",
        }
        pat = self._settings.github_pat
        if pat is not None:
            # SecretStr keeps the token out of repr/logs; only the header uses it.
            headers["Authorization"] = f"Bearer {pat.get_secret_value()}"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        accept: str = GITHUB_JSON_ACCEPT,
        json_body: Mapping[str, object] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        allow_not_modified: bool = False,
    ) -> httpx.Response:
        base = self._settings.github_api_base_url.rstrip("/")
        url = f"{base}{path}"
        headers = self._headers(accept)
        if extra_headers is not None:
            headers.update(extra_headers)
        kwargs: dict[str, Any] = {"headers": headers}
        if json_body is not None:
            kwargs["json"] = json_body
        try:
            response = await self._client.request(method, url, **kwargs)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise GitHubTransientError() from exc

        status = response.status_code
        if status in {200, 201}:
            return response
        if status == 304 and allow_not_modified:
            return response
        if status == 401:
            raise GitHubAuthError()
        if status == 403:
            if _rate_limit_exhausted(response.headers) or response.headers.get("retry-after"):
                raise GitHubRateLimitError(_parse_retry_after(response.headers))
            raise GitHubAuthError()
        if status == 404:
            raise GitHubNotFoundError()
        if status == 422:
            raise _parse_unprocessable(response)
        if status == 429:
            raise GitHubRateLimitError(_parse_retry_after(response.headers))
        if status >= 500:
            raise GitHubTransientError(_parse_retry_after(response.headers))
        raise GitHubResponseError(f"github_status_{status}")

    async def list_open_pull_requests(
        self,
        repo_full_name: str,
        *,
        etag: str | None = None,
        page: int = 1,
    ) -> PullRequestPage:
        """List one page of open PRs sorted by ``updated`` desc.

        Spec §4.2 fixes the query: ``state=open``, ``sort=updated``,
        ``direction=desc``, ``per_page=100``. Page 1 uses an ``If-None-Match``
        conditional request; later pages exist only when GitHub's ``Link``
        header advertises ``rel="next"``. A 304 returns ``not_modified=True``
        and the caller keeps its cursor unchanged.
        """
        if page < 1:
            raise GitHubResponseError("github_bad_response")
        headers: dict[str, str] = {}
        if page == 1 and etag:
            headers["If-None-Match"] = etag
        page_query = "" if page == 1 else f"&page={page}"
        response = await self._request(
            "GET",
            f"/repos/{_repo_path(repo_full_name)}/pulls"
            f"?state=open&sort=updated&direction=desc&per_page={MAX_OPEN_PULL_REQUESTS}"
            f"{page_query}",
            extra_headers=headers or None,
            allow_not_modified=page == 1,
        )
        response_etag = response.headers.get("etag")
        if response.status_code == 304:
            return PullRequestPage(
                items=(),
                etag=response_etag if response_etag is not None else etag,
                not_modified=True,
            )
        payload = _json_list(response)
        normalized_repo = repo_full_name.strip().lower()
        summaries: list[PullRequestSummary] = []
        for item in payload:
            if not isinstance(item, Mapping):
                raise GitHubResponseError("github_bad_response")
            summaries.append(parse_pull_request_summary(item, repo_full_name=normalized_repo))
        return PullRequestPage(
            items=tuple(summaries),
            etag=response_etag if page == 1 else None,
            not_modified=False,
            has_next=_link_has_next(response.headers.get("link")),
        )

    async def get_pull_request(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> PullRequestInfo:
        if pr_number <= 0:
            raise GitHubResponseError("github_bad_response")
        response = await self._request(
            "GET",
            f"/repos/{_repo_path(repo_full_name)}/pulls/{pr_number}",
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise GitHubResponseError("github_bad_response") from exc
        if not isinstance(payload, Mapping):
            raise GitHubResponseError("github_bad_response")
        return parse_pull_request(payload, repo_full_name=repo_full_name.strip().lower())

    async def get_pull_request_diff(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> bytes:
        if pr_number <= 0:
            raise GitHubResponseError("github_bad_response")
        response = await self._request(
            "GET",
            f"/repos/{_repo_path(repo_full_name)}/pulls/{pr_number}",
            accept=GITHUB_DIFF_ACCEPT,
        )
        content = response.content
        if len(content) > MAX_PULL_REQUEST_DIFF_BYTES:
            raise GitHubResponseError("diff_too_large")
        return content

    async def list_review_comments(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> list[ReviewComment]:
        if pr_number <= 0:
            raise GitHubResponseError("github_bad_response")
        response = await self._request(
            "GET",
            f"/repos/{_repo_path(repo_full_name)}/pulls/{pr_number}/comments"
            f"?per_page={MAX_REVIEW_COMMENTS}",
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise GitHubResponseError("github_bad_response") from exc
        if not isinstance(payload, list):
            raise GitHubResponseError("github_bad_response")
        comments: list[ReviewComment] = []
        for item in payload[:MAX_REVIEW_COMMENTS]:
            if not isinstance(item, Mapping):
                raise GitHubResponseError("github_bad_response")
            comments.append(parse_review_comment(item))
        return comments

    async def get_authenticated_user(self) -> str:
        """Return the login that owns the PAT."""
        response = await self._request("GET", "/user")
        payload = _json_mapping(response)
        login = _required_str(payload, "login").strip()
        if not login:
            raise GitHubResponseError("github_bad_response")
        return login

    async def list_reviews(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> list[ReviewInfo]:
        """List reviews with the spec §4.5 cap of 10 pages by 100."""
        if pr_number <= 0:
            raise GitHubResponseError("github_bad_response")
        repo = _repo_path(repo_full_name)
        reviews: list[ReviewInfo] = []
        for page in range(1, MAX_REVIEW_PAGES + 1):
            response = await self._request(
                "GET",
                f"/repos/{repo}/pulls/{pr_number}/reviews?per_page={REVIEWS_PER_PAGE}&page={page}",
            )
            payload = _json_list(response)
            for item in payload:
                if not isinstance(item, Mapping):
                    raise GitHubResponseError("github_bad_response")
                reviews.append(parse_review(item))
            if len(payload) < REVIEWS_PER_PAGE:
                break
        return reviews

    async def get_review(
        self,
        repo_full_name: str,
        pr_number: int,
        review_id: int,
    ) -> ReviewInfo:
        if pr_number <= 0 or review_id <= 0:
            raise GitHubResponseError("github_bad_response")
        response = await self._request(
            "GET",
            f"/repos/{_repo_path(repo_full_name)}/pulls/{pr_number}/reviews/{review_id}",
        )
        return parse_review(_json_mapping(response))

    async def create_review(
        self,
        repo_full_name: str,
        pr_number: int,
        *,
        commit_id: str,
        body: str,
        comments: Sequence[ReviewCommentInput],
    ) -> ReviewInfo:
        """Create one ``COMMENT`` review; approve/request-changes are impossible."""
        if pr_number <= 0:
            raise GitHubResponseError("github_bad_response")
        normalized_sha = commit_id.strip().lower()
        if _SHA_RE.fullmatch(normalized_sha) is None:
            raise GitHubResponseError("github_bad_response")
        if not body.strip():
            raise GitHubResponseError("github_bad_response")
        payload: dict[str, object] = {
            "commit_id": normalized_sha,
            "body": body,
            "event": REVIEW_EVENT_COMMENT,
            "comments": [_comment_payload(comment) for comment in comments],
        }
        response = await self._request(
            "POST",
            f"/repos/{_repo_path(repo_full_name)}/pulls/{pr_number}/reviews",
            json_body=payload,
        )
        return parse_review(_json_mapping(response))


__all__ = [
    "GITHUB_DIFF_ACCEPT",
    "GITHUB_JSON_ACCEPT",
    "MAX_OPEN_PULL_REQUESTS",
    "MAX_REVIEW_PAGES",
    "REVIEWS_PER_PAGE",
    "REVIEW_EVENT_COMMENT",
    "GitHubAuthError",
    "GitHubClient",
    "GitHubError",
    "GitHubNotFoundError",
    "GitHubRateLimitError",
    "GitHubResponseError",
    "GitHubTransientError",
    "GitHubUnprocessableError",
    "PullRequestInfo",
    "PullRequestListProvider",
    "PullRequestPage",
    "PullRequestProvider",
    "PullRequestSummary",
    "ReviewComment",
    "ReviewCommentInput",
    "ReviewInfo",
    "ReviewPublicationProvider",
    "parse_github_timestamp",
    "parse_pull_request",
    "parse_pull_request_summary",
    "parse_review",
    "parse_review_comment",
]
