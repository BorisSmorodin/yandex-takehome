from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.config import Settings, load_settings
from app.github import (
    GITHUB_DIFF_ACCEPT,
    GITHUB_JSON_ACCEPT,
    MAX_OPEN_PULL_REQUESTS,
    REVIEW_EVENT_COMMENT,
    REVIEWS_PER_PAGE,
    GitHubAuthError,
    GitHubClient,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubResponseError,
    GitHubTransientError,
    GitHubUnprocessableError,
    ReviewCommentInput,
    parse_github_timestamp,
    parse_pull_request,
    parse_pull_request_summary,
    parse_review,
)

from tests.webhook_fixtures import HEAD_SHA, OLD_HEAD_SHA, PR_NUMBER, REPO_FULL_NAME

TOKEN = "test-only-github-token-1234567890"
LIST_FIXTURE = Path(__file__).parent / "fixtures" / "github" / "list_pull_requests.json"
Handler = Callable[[httpx.Request], httpx.Response]


def _settings(**overrides: str) -> Settings:
    return load_settings(
        {
            "GITHUB_API_BASE_URL": "https://api.github.test",
            "GITHUB_PAT": TOKEN,
            "ALLOWLIST_REPOS": REPO_FULL_NAME,
            **overrides,
        }
    )


def _run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coroutine)


def _pr_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "number": PR_NUMBER,
        "state": "open",
        "draft": False,
        "merged": False,
        "title": "Add checkout",
        "body": "PR body",
        "html_url": "https://github.com/borissmorodin/yandex-takehome/pull/42",
        "user": {"login": "borissmorodin", "type": "User"},
        "head": {"sha": HEAD_SHA, "ref": "feature", "repo": {"full_name": REPO_FULL_NAME}},
        "base": {"sha": OLD_HEAD_SHA, "ref": "main", "repo": {"full_name": REPO_FULL_NAME}},
        "additions": 3,
        "deletions": 1,
        "changed_files": 2,
    }
    payload.update(overrides)
    return payload


def _client(handler: Handler) -> tuple[GitHubClient, httpx.AsyncClient]:
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return GitHubClient(_settings(), client=async_client), async_client


def _close(client: GitHubClient, async_client: httpx.AsyncClient) -> None:
    async def close() -> None:
        await client.aclose()
        await async_client.aclose()

    _run(close())


def test_get_pull_request_maps_fields_and_sends_auth() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_pr_payload())

    client, async_client = _client(handler)
    try:
        pr = _run(client.get_pull_request(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)

    assert pr.head_sha == HEAD_SHA
    assert pr.base_sha == OLD_HEAD_SHA
    assert pr.repo_full_name == REPO_FULL_NAME
    assert pr.author_login == "borissmorodin"
    assert pr.state == "open"
    assert pr.draft is False
    assert pr.merged is False
    assert pr.additions == 3
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert seen[0].headers["accept"] == GITHUB_JSON_ACCEPT
    assert seen[0].url.path == f"/repos/{REPO_FULL_NAME}/pulls/{PR_NUMBER}"
    assert TOKEN not in repr(pr)


def test_pull_request_payload_is_strict() -> None:
    payload = _pr_payload()
    del payload["head"]
    with pytest.raises(GitHubResponseError):
        parse_pull_request(payload, repo_full_name=REPO_FULL_NAME)

    payload = _pr_payload(head={"sha": "not-a-sha", "ref": "feature"})
    with pytest.raises(GitHubResponseError):
        parse_pull_request(payload, repo_full_name=REPO_FULL_NAME)

    payload = _pr_payload(draft="yes")
    with pytest.raises(GitHubResponseError):
        parse_pull_request(payload, repo_full_name=REPO_FULL_NAME)


def test_diff_uses_diff_media_type() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"diff --git a/app.py b/app.py\n")

    client, async_client = _client(handler)
    try:
        diff = _run(client.get_pull_request_diff(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)

    assert diff == b"diff --git a/app.py b/app.py\n"
    assert seen[0].headers["accept"] == GITHUB_DIFF_ACCEPT


def test_diff_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.github.MAX_PULL_REQUEST_DIFF_BYTES", 4)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"12345")

    client, async_client = _client(handler)
    try:
        with pytest.raises(GitHubResponseError) as error:
            _run(client.get_pull_request_diff(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)

    assert error.value.code == "diff_too_large"


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (401, {}, GitHubAuthError),
        (403, {"x-ratelimit-remaining": "0"}, GitHubRateLimitError),
        (403, {}, GitHubAuthError),
        (404, {}, GitHubNotFoundError),
        (429, {"retry-after": "17"}, GitHubRateLimitError),
        (500, {}, GitHubTransientError),
        (502, {}, GitHubTransientError),
        (418, {}, GitHubResponseError),
    ],
)
def test_status_classification(
    status: int,
    headers: dict[str, str],
    expected: type[Exception],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, json={"token": TOKEN})

    client, async_client = _client(handler)
    try:
        with pytest.raises(expected) as error:
            _run(client.get_pull_request(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)

    assert TOKEN not in str(error.value)
    if isinstance(error.value, GitHubRateLimitError) and status == 429:
        assert error.value.retry_after_seconds == 17.0


def test_network_error_is_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client, async_client = _client(handler)
    try:
        with pytest.raises(GitHubTransientError):
            _run(client.get_pull_request(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)


def test_malformed_json_is_response_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    client, async_client = _client(handler)
    try:
        with pytest.raises(GitHubResponseError):
            _run(client.get_pull_request(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)


def test_review_comments_are_narrowed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["per_page"] == "100"
        return httpx.Response(
            200,
            json=[
                {
                    "id": 11,
                    "body": "Please add a test.",
                    "path": "src/app.py",
                    "line": 4,
                    "side": "RIGHT",
                    "created_at": "2026-12-02T00:00:00Z",
                    "user": {"login": "reviewer", "type": "User"},
                    "extra": "ignored",
                }
            ],
        )

    client, async_client = _client(handler)
    try:
        comments = _run(client.list_review_comments(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)

    assert len(comments) == 1
    assert comments[0].id == 11
    assert comments[0].author_login == "reviewer"
    assert comments[0].path == "src/app.py"
    assert comments[0].line == 4


def test_invalid_repo_name_is_rejected_without_request() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_pr_payload())

    client, async_client = _client(handler)
    try:
        with pytest.raises(GitHubResponseError):
            _run(client.get_pull_request("../etc", PR_NUMBER))
    finally:
        _close(client, async_client)

    assert calls == []


def _review_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": 7,
        "commit_id": HEAD_SHA,
        "body": "Review body",
        "state": "COMMENTED",
        "html_url": "https://github.com/borissmorodin/yandex-takehome/pull/42#pullrequestreview-7",
        "submitted_at": "2026-12-02T10:00:00Z",
        "user": {"login": "borissmorodin", "type": "User"},
    }
    payload.update(overrides)
    return payload


def test_get_authenticated_user_returns_the_pat_owner_login() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"login": "borissmorodin", "id": 1})

    client, async_client = _client(handler)
    try:
        login = _run(client.get_authenticated_user())
    finally:
        _close(client, async_client)

    assert login == "borissmorodin"
    assert seen[0].url.path == "/user"
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"


def test_get_authenticated_user_rejects_missing_login() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": 1})

    client, async_client = _client(handler)
    try:
        with pytest.raises(GitHubResponseError):
            _run(client.get_authenticated_user())
    finally:
        _close(client, async_client)


def test_list_reviews_paginates_and_parses_fields() -> None:
    pages: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page")
        pages.append(page)
        assert request.url.params["per_page"] == str(REVIEWS_PER_PAGE)
        if page == "1":
            return httpx.Response(
                200,
                json=[
                    _review_payload(id=1000 + index, body=f"body-{index}")
                    for index in range(REVIEWS_PER_PAGE)
                ],
            )
        return httpx.Response(200, json=[_review_payload(id=2000, body="last")])

    client, async_client = _client(handler)
    try:
        reviews = _run(client.list_reviews(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)

    assert pages == ["1", "2"]
    assert len(reviews) == REVIEWS_PER_PAGE + 1
    assert reviews[0].id == 1000
    assert reviews[-1].id == 2000
    assert reviews[-1].body == "last"
    assert reviews[-1].commit_id == HEAD_SHA
    assert reviews[-1].user_login == "borissmorodin"
    assert reviews[-1].submitted_at == parse_github_timestamp("2026-12-02T10:00:00Z")


def test_list_reviews_stops_at_the_ten_page_cap() -> None:
    pages: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pages.append(request.url.params.get("page"))
        return httpx.Response(
            200,
            json=[_review_payload(id=index + 1) for index in range(REVIEWS_PER_PAGE)],
        )

    client, async_client = _client(handler)
    try:
        reviews = _run(client.list_reviews(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)

    assert pages == [str(page) for page in range(1, 11)]
    assert len(reviews) == REVIEWS_PER_PAGE * 10


def test_list_reviews_stops_on_a_short_page() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=[_review_payload()])

    client, async_client = _client(handler)
    try:
        reviews = _run(client.list_reviews(REPO_FULL_NAME, PR_NUMBER))
    finally:
        _close(client, async_client)

    assert calls == 1
    assert len(reviews) == 1


def test_get_review_by_id() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_review_payload(id=77))

    client, async_client = _client(handler)
    try:
        review = _run(client.get_review(REPO_FULL_NAME, PR_NUMBER, 77))
    finally:
        _close(client, async_client)

    assert review.id == 77
    assert seen[0].url.path == f"/repos/{REPO_FULL_NAME}/pulls/{PR_NUMBER}/reviews/77"
    assert TOKEN not in repr(review)


def test_create_review_posts_comment_event_and_mapped_comments() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json=_review_payload(id=88))

    client, async_client = _client(handler)
    try:
        review = _run(
            client.create_review(
                REPO_FULL_NAME,
                PR_NUMBER,
                commit_id=HEAD_SHA,
                body="Published summary",
                comments=[
                    ReviewCommentInput(
                        path="src/app.py",
                        line=3,
                        side="RIGHT",
                        body="One-line body",
                    ),
                    ReviewCommentInput(
                        path="src/app.py",
                        line=5,
                        side="RIGHT",
                        body="Range body",
                        start_line=2,
                        start_side="RIGHT",
                    ),
                ],
            )
        )
    finally:
        _close(client, async_client)

    assert review.id == 88
    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == f"/repos/{REPO_FULL_NAME}/pulls/{PR_NUMBER}/reviews"
    payload = json.loads(request.content)
    assert payload == {
        "commit_id": HEAD_SHA,
        "body": "Published summary",
        "event": REVIEW_EVENT_COMMENT,
        "comments": [
            {
                "path": "src/app.py",
                "line": 3,
                "side": "RIGHT",
                "body": "One-line body",
            },
            {
                "path": "src/app.py",
                "line": 5,
                "side": "RIGHT",
                "body": "Range body",
                "start_line": 2,
                "start_side": "RIGHT",
            },
        ],
    }
    assert "APPROVE" not in request.content.decode()
    assert "REQUEST_CHANGES" not in request.content.decode()
    assert TOKEN not in request.content.decode()


def test_create_review_rejects_invalid_comment_without_request() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(201, json=_review_payload())

    client, async_client = _client(handler)
    try:
        with pytest.raises(GitHubResponseError):
            _run(
                client.create_review(
                    REPO_FULL_NAME,
                    PR_NUMBER,
                    commit_id=HEAD_SHA,
                    body="Summary",
                    comments=[
                        ReviewCommentInput(
                            path="src/app.py",
                            line=3,
                            side="RIGHT",
                            body="Body",
                            start_line=4,
                            start_side="RIGHT",
                        )
                    ],
                )
            )
    finally:
        _close(client, async_client)

    assert calls == []


@pytest.mark.parametrize(
    ("payload", "expected_position"),
    [
        (
            {
                "message": "Unprocessable Entity",
                "errors": [
                    {
                        "resource": "PullRequestReviewComment",
                        "field": "line",
                        "code": "invalid",
                    }
                ],
            },
            True,
        ),
        (
            {
                "message": "Unprocessable Entity",
                "errors": [
                    {
                        "resource": "PullRequestReviewComment",
                        "field": "path",
                        "code": "invalid",
                    }
                ],
            },
            True,
        ),
        (
            {
                "message": "Pull request review thread line must be part of the diff",
            },
            True,
        ),
        (
            {
                "message": "Unprocessable Entity",
                "errors": [{"resource": "PullRequestReview", "field": "body", "code": "custom"}],
            },
            False,
        ),
        (
            {
                "message": "Unprocessable Entity",
                "errors": [{"resource": "PullRequestReview", "field": "event", "code": "invalid"}],
            },
            False,
        ),
    ],
)
def test_unprocessable_position_classification(
    payload: dict[str, Any],
    expected_position: bool,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json=payload)

    client, async_client = _client(handler)
    try:
        with pytest.raises(GitHubUnprocessableError) as error:
            _run(
                client.create_review(
                    REPO_FULL_NAME,
                    PR_NUMBER,
                    commit_id=HEAD_SHA,
                    body="Summary",
                    comments=(),
                )
            )
    finally:
        _close(client, async_client)

    assert error.value.position_related is expected_position
    assert error.value.code == "github_unprocessable"
    assert str(error.value) == "github_unprocessable"
    assert TOKEN not in str(error.value)


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (401, {}, GitHubAuthError),
        (403, {}, GitHubAuthError),
        (403, {"x-ratelimit-remaining": "0"}, GitHubRateLimitError),
        (404, {}, GitHubNotFoundError),
        (429, {"retry-after": "9"}, GitHubRateLimitError),
        (500, {}, GitHubTransientError),
        (503, {}, GitHubTransientError),
    ],
)
def test_create_review_status_classification(
    status: int,
    headers: dict[str, str],
    expected: type[Exception],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, json={"token": TOKEN})

    client, async_client = _client(handler)
    try:
        with pytest.raises(expected) as error:
            _run(
                client.create_review(
                    REPO_FULL_NAME,
                    PR_NUMBER,
                    commit_id=HEAD_SHA,
                    body="Summary",
                    comments=(),
                )
            )
    finally:
        _close(client, async_client)

    assert TOKEN not in str(error.value)
    if isinstance(error.value, GitHubRateLimitError) and status == 429:
        assert error.value.retry_after_seconds == 9.0


def test_create_review_network_error_is_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client, async_client = _client(handler)
    try:
        with pytest.raises(GitHubTransientError):
            _run(
                client.create_review(
                    REPO_FULL_NAME,
                    PR_NUMBER,
                    commit_id=HEAD_SHA,
                    body="Summary",
                    comments=(),
                )
            )
    finally:
        _close(client, async_client)


def test_review_parsing_is_strict() -> None:
    with pytest.raises(GitHubResponseError):
        parse_review({"id": 1, "commit_id": "not-a-sha"})
    with pytest.raises(GitHubResponseError):
        parse_review({"id": 1, "submitted_at": "not-a-date"})
    with pytest.raises(GitHubResponseError):
        parse_review({"commit_id": HEAD_SHA})
    with pytest.raises(GitHubResponseError):
        parse_github_timestamp("2026-12-02T10:00:00")


def test_review_repr_does_not_include_the_body() -> None:
    review = parse_review(_review_payload(body="untrusted review text"))

    assert "untrusted review text" not in repr(review)
    assert TOKEN not in repr(review)


def _list_pr_payload(
    *,
    number: int = PR_NUMBER,
    head_sha: str = HEAD_SHA,
    updated_at: str = "2026-12-02T11:55:00Z",
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "number": number,
        "state": "open",
        "draft": False,
        "merged_at": None,
        "user": {"login": "borissmorodin", "type": "User"},
        "head": {
            "sha": head_sha,
            "ref": "feature",
            "repo": {"full_name": REPO_FULL_NAME, "id": 123456},
        },
        "base": {
            "sha": OLD_HEAD_SHA,
            "ref": "main",
            "repo": {"full_name": REPO_FULL_NAME, "id": 123456},
        },
        "updated_at": updated_at,
    }
    payload.update(overrides)
    return payload


def test_list_open_pull_requests_uses_spec_query_and_conditional_etag() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            headers={"ETag": '"list-v1"'},
            json=[_list_pr_payload()],
        )

    client, async_client = _client(handler)
    try:
        first = _run(client.list_open_pull_requests(REPO_FULL_NAME))
        second = _run(client.list_open_pull_requests(REPO_FULL_NAME, etag='"list-v1"'))
    finally:
        _close(client, async_client)

    assert first.not_modified is False
    assert len(first.items) == 1
    assert first.items[0].head_sha == HEAD_SHA
    assert first.items[0].updated_at == parse_github_timestamp("2026-12-02T11:55:00Z")
    assert first.etag == '"list-v1"'
    assert second.etag == '"list-v1"'

    assert seen[0].method == "GET"
    assert seen[0].url.path == f"/repos/{REPO_FULL_NAME}/pulls"
    assert seen[0].url.params["state"] == "open"
    assert seen[0].url.params["sort"] == "updated"
    assert seen[0].url.params["direction"] == "desc"
    assert seen[0].url.params["per_page"] == str(MAX_OPEN_PULL_REQUESTS)
    assert seen[0].headers.get("if-none-match") is None
    assert seen[1].headers.get("if-none-match") == '"list-v1"'
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"


def test_list_open_pull_requests_304_is_not_modified() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("if-none-match") == '"list-v1"'
        return httpx.Response(304, headers={"ETag": '"list-v1"'})

    client, async_client = _client(handler)
    try:
        page = _run(client.list_open_pull_requests(REPO_FULL_NAME, etag='"list-v1"'))
    finally:
        _close(client, async_client)

    assert page.not_modified is True
    assert page.items == ()
    assert page.etag == '"list-v1"'


@pytest.mark.parametrize(
    ("status", "headers", "expected", "retry_after"),
    [
        (429, {"retry-after": "120"}, GitHubRateLimitError, 120.0),
        (503, {"retry-after": "45"}, GitHubTransientError, 45.0),
        (500, {}, GitHubTransientError, None),
    ],
)
def test_list_open_pull_requests_classifies_retryable_errors(
    status: int,
    headers: dict[str, str],
    expected: type[Exception],
    retry_after: float | None,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, json={"message": TOKEN})

    client, async_client = _client(handler)
    try:
        with pytest.raises(expected) as error:
            _run(client.list_open_pull_requests(REPO_FULL_NAME))
    finally:
        _close(client, async_client)

    value = getattr(error.value, "retry_after_seconds", None)
    assert value == retry_after
    assert TOKEN not in str(error.value)


def test_pull_request_summary_parsing_is_strict() -> None:
    payload = _list_pr_payload()
    del payload["updated_at"]
    with pytest.raises(GitHubResponseError):
        parse_pull_request_summary(payload, repo_full_name=REPO_FULL_NAME)

    payload = _list_pr_payload(updated_at="not-a-date")
    with pytest.raises(GitHubResponseError):
        parse_pull_request_summary(payload, repo_full_name=REPO_FULL_NAME)

    payload = _list_pr_payload(head={"sha": "not-a-sha", "repo": None})
    with pytest.raises(GitHubResponseError):
        parse_pull_request_summary(payload, repo_full_name=REPO_FULL_NAME)

    payload = _list_pr_payload(merged="yes")
    with pytest.raises(GitHubResponseError):
        parse_pull_request_summary(payload, repo_full_name=REPO_FULL_NAME)

    payload = _list_pr_payload(draft="yes")
    with pytest.raises(GitHubResponseError):
        parse_pull_request_summary(payload, repo_full_name=REPO_FULL_NAME)


def test_list_response_parsing_accepts_real_pull_request_simple_without_merged() -> None:
    payload = _list_pr_payload()
    assert "merged" not in payload
    assert "draft" in payload

    summary = parse_pull_request_summary(payload, repo_full_name=REPO_FULL_NAME)

    assert summary.merged is False
    assert summary.draft is False

    without_draft = _list_pr_payload()
    del without_draft["draft"]
    summary = parse_pull_request_summary(without_draft, repo_full_name=REPO_FULL_NAME)
    assert summary.draft is False

    merged_by_at = _list_pr_payload(merged_at="2026-12-02T11:00:00Z")
    summary = parse_pull_request_summary(merged_by_at, repo_full_name=REPO_FULL_NAME)
    assert summary.merged is True


def test_recorded_real_pull_request_simple_fixture_is_accepted() -> None:
    payloads = json.loads(LIST_FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(payloads, list)
    payload = payloads[0]
    assert isinstance(payload, dict)
    assert "merged" not in payload

    summary = parse_pull_request_summary(payload, repo_full_name=REPO_FULL_NAME)

    assert summary.number == PR_NUMBER
    assert summary.head_sha == HEAD_SHA
    assert summary.merged is False
    assert summary.draft is False


def test_list_open_pull_requests_follows_link_pagination() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.params["page"] == "2"
        assert request.headers.get("if-none-match") is None
        return httpx.Response(
            200,
            json=[_list_pr_payload(number=1)],
            headers={
                "Link": (
                    '<https://api.github.test/repos/x/y/pulls?page=1>; rel="prev", '
                    '<https://api.github.test/repos/x/y/pulls?page=3>; rel="next"'
                )
            },
        )

    client, async_client = _client(handler)
    try:
        page = _run(client.list_open_pull_requests(REPO_FULL_NAME, page=2))
    finally:
        _close(client, async_client)

    assert page.has_next is True
    assert page.etag is None
    assert seen[0].url.params["page"] == "2"


def test_list_open_pull_requests_page_one_has_next_from_link() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "page" not in request.url.params
        return httpx.Response(
            200,
            json=[_list_pr_payload()],
            headers={
                "ETag": '"list-v1"',
                "Link": '<https://api.github.test/repos/x/y/pulls?page=2>; rel="next"',
            },
        )

    client, async_client = _client(handler)
    try:
        page = _run(client.list_open_pull_requests(REPO_FULL_NAME))
    finally:
        _close(client, async_client)

    assert page.has_next is True
    assert page.etag == '"list-v1"'
