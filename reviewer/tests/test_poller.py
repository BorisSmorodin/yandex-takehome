"""Polling reconciliation tests (T-11).

GitHub is mocked with ``httpx.MockTransport``; queue/cursor state lives in a
throwaway PostgreSQL database created by the shared fixtures. The scenarios
mirror spec §4.2 and the T-11 DoD: bootstrap, ETag/304, new PR, updated head
SHA, dedup, filters, error backoff, cap, webhook-off recovery and kill
switches.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.config import Settings, load_settings
from app.db import create_engine, create_session_factory
from app.github import GitHubClient, parse_pull_request_summary
from app.models import EventAction, Purpose, Trigger
from app.poller import (
    PollingService,
    PollOutcome,
    RepoPollResult,
    next_poll_delay_seconds,
    poll_ignore_reason,
)
from app.queue import EnqueueOutcome, EnqueueResult, QueueService
from app.webhook_payload import IgnoreReason
from app.worker import Worker, WorkerOutcome
from sqlalchemy.exc import OperationalError

from tests.db_helpers import DatabaseFactory, execute, fetch_all
from tests.test_worker import FakeCheckout, FakeGitHub, SuccessExecutor, _pr
from tests.webhook_fixtures import (
    HEAD_SHA,
    NEW_HEAD_SHA,
    OLD_HEAD_SHA,
    PR_NUMBER,
    REPO_FULL_NAME,
    REPO_ID,
    make_pull_request_payload,
)

TOKEN = "test-only-polling-token-1234567890"
FIXED_NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
Handler = Callable[[httpx.Request], httpx.Response]


def _settings(database_url: str, **overrides: str) -> Settings:
    return load_settings(
        {
            "DATABASE_URL": database_url,
            "GITHUB_API_BASE_URL": "https://api.github.test",
            "GITHUB_PAT": TOKEN,
            "ALLOWLIST_REPOS": REPO_FULL_NAME,
            "POLL_INTERVAL_SECONDS": "1",
            "POLL_JITTER_SECONDS": "0",
            **overrides,
        }
    )


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _pr_payload(
    *,
    number: int = PR_NUMBER,
    head_sha: str = HEAD_SHA,
    updated_at: datetime | None = None,
    state: str = "open",
    draft: bool = False,
    merged_at: str | None = None,
    author_login: str = "borissmorodin",
    author_type: str = "User",
    include_user: bool = True,
    head_repo_full_name: str | None = REPO_FULL_NAME,
    head_repo_id: int | None = REPO_ID,
    base_repo_full_name: str | None = REPO_FULL_NAME,
    base_repo_id: int | None = REPO_ID,
    include_head_repo: bool = True,
) -> dict[str, Any]:
    head_repo = (
        {"full_name": head_repo_full_name, "id": head_repo_id} if include_head_repo else None
    )
    return {
        "number": number,
        "state": state,
        "draft": draft,
        "merged_at": merged_at,
        "user": ({"login": author_login, "type": author_type} if include_user else None),
        "head": {"sha": head_sha, "ref": "feature", "repo": head_repo},
        "base": {
            "sha": "0" * 40,
            "ref": "main",
            "repo": {"full_name": base_repo_full_name, "id": base_repo_id},
        },
        "updated_at": _iso(
            updated_at if updated_at is not None else FIXED_NOW - timedelta(minutes=5)
        ),
    }


def _pull_request_object(
    *,
    pr_number: int = PR_NUMBER,
    head_sha: str = NEW_HEAD_SHA,
    **overrides: Any,
) -> dict[str, Any]:
    payload = make_pull_request_payload(
        pr_number=pr_number,
        head_sha=head_sha,
        **overrides,
    )
    pull_request = payload["pull_request"]
    assert isinstance(pull_request, dict)
    return pull_request


def _run_poll(
    database_url: str,
    handler: Handler,
    *,
    settings: Settings | None = None,
    clock: datetime = FIXED_NOW,
) -> list[RepoPollResult]:
    resolved = settings if settings is not None else _settings(database_url)

    async def scenario() -> list[RepoPollResult]:
        engine = create_engine(resolved)
        async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        github = GitHubClient(resolved, client=async_client)
        try:
            factory = create_session_factory(engine)
            queue = QueueService(factory, resolved, clock=lambda: clock)
            poller = PollingService(
                factory,
                resolved,
                github,
                queue=queue,
                clock=lambda: clock,
            )
            return await poller.poll_once()
        finally:
            await github.aclose()
            await async_client.aclose()
            await engine.dispose()

    return asyncio.run(scenario())


def _enqueue_webhook(
    database_url: str,
    *,
    head_sha: str,
    now: datetime,
    pr_number: int = PR_NUMBER,
    delivery_id: str | None = None,
    settings: Settings | None = None,
) -> EnqueueResult:
    resolved = settings if settings is not None else _settings(database_url)

    async def scenario() -> EnqueueResult:
        engine = create_engine(resolved)
        try:
            factory = create_session_factory(engine)
            service = QueueService(factory, resolved, clock=lambda: now)
            return await service.enqueue(
                repo_full_name=REPO_FULL_NAME,
                pr_number=pr_number,
                head_sha=head_sha,
                trigger=Trigger.WEBHOOK,
                event_action=EventAction.OPENED,
                delivery_id=delivery_id,
            )
        finally:
            await engine.dispose()

    return asyncio.run(scenario())


def _seed_cursor(
    database_url: str,
    *,
    last_seen_updated_at: datetime | None,
    etag: str | None,
    last_error: str | None = None,
    last_polled_at: datetime | None = None,
) -> None:
    execute(
        database_url,
        """
        INSERT INTO poll_cursors (
            repo_full_name, last_seen_updated_at, etag, last_polled_at, last_error
        )
        VALUES (:repo, :last_seen, :etag, :last_polled_at, :last_error)
        """,
        {
            "repo": REPO_FULL_NAME,
            "last_seen": last_seen_updated_at,
            "etag": etag,
            "last_polled_at": last_polled_at,
            "last_error": last_error,
        },
    )


def _jobs(database_url: str) -> list[dict[str, Any]]:
    return fetch_all(
        database_url,
        """
        SELECT id, dedup_key, repo_full_name, pr_number, head_sha, purpose, trigger,
               status, available_at, last_error_code, event_action, delivery_id
        FROM jobs
        ORDER BY pr_number, dedup_key
        """,
    )


def _cursors(database_url: str) -> list[dict[str, Any]]:
    return fetch_all(
        database_url,
        """
        SELECT repo_full_name, last_seen_updated_at, etag, last_polled_at, last_error
        FROM poll_cursors
        ORDER BY repo_full_name
        """,
    )


_COUNT_QUERIES: dict[str, str] = {
    "jobs": "SELECT count(*) AS total FROM jobs",
    "runs": "SELECT count(*) AS total FROM runs",
    "webhook_deliveries": "SELECT count(*) AS total FROM webhook_deliveries",
    "poll_cursors": "SELECT count(*) AS total FROM poll_cursors",
}


def _count(database_url: str, table: str) -> int:
    rows = fetch_all(database_url, _COUNT_QUERIES[table])
    return int(rows[0]["total"])


def _insert_started_run(database_url: str, *, index: int) -> None:
    head_sha = f"{index:040x}"
    execute(
        database_url,
        """
        WITH new_job AS (
            INSERT INTO jobs (
                dedup_key, repo_full_name, pr_number, head_sha, purpose, trigger,
                status, available_at, finished_at
            )
            VALUES (
                :dedup_key, :repo, :pr_number, :head_sha, 'review', 'webhook',
                'done', :now, :now
            )
            RETURNING id
        )
        INSERT INTO runs (
            job_id, repo_full_name, pr_number, head_sha, status, started_at,
            finished_at, created_at
        )
        SELECT id, :repo, :pr_number, :head_sha, 'published', :started_at, :now, :now
        FROM new_job
        """,
        {
            "dedup_key": f"seed#{PR_NUMBER}#{head_sha}#review",
            "repo": REPO_FULL_NAME,
            "pr_number": PR_NUMBER,
            "head_sha": head_sha,
            "now": FIXED_NOW,
            "started_at": FIXED_NOW - timedelta(hours=1),
        },
    )


def _insert_run_for_job(
    database_url: str,
    *,
    job_id: Any,
    head_sha: str,
    status: str,
    review_id: int | None,
) -> None:
    execute(
        database_url,
        """
        INSERT INTO runs (
            job_id, repo_full_name, pr_number, head_sha, status, review_id,
            started_at, finished_at, created_at, updated_at
        )
        VALUES (
            :job_id, :repo, :pr_number, :head_sha, :status, :review_id,
            :now, :finished_at, :now, :now
        )
        """,
        {
            "job_id": job_id,
            "repo": REPO_FULL_NAME,
            "pr_number": PR_NUMBER,
            "head_sha": head_sha,
            "status": status,
            "review_id": review_id,
            "now": FIXED_NOW,
            "finished_at": FIXED_NOW if status == "published" else None,
        },
    )


def test_poll_bootstrap_window_creates_job_only_for_recent_pr(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    boundary = FIXED_NOW - timedelta(minutes=15)
    stale = boundary - timedelta(seconds=1)
    payloads = [
        _pr_payload(number=1, updated_at=boundary),
        _pr_payload(number=2, updated_at=stale),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": '"list-v1"'}, json=payloads)

    results = _run_poll(database_url, handler)

    assert len(results) == 1
    result = results[0]
    assert result.outcome is PollOutcome.PROCESSED
    assert result.prs_returned == 2
    assert result.prs_processed == 2
    assert result.prs_skipped == 1
    assert result.jobs_queued == 1

    jobs = _jobs(database_url)
    assert len(jobs) == 1
    assert jobs[0]["pr_number"] == 1
    assert jobs[0]["head_sha"] == HEAD_SHA
    assert jobs[0]["purpose"] == "review"
    assert jobs[0]["trigger"] == "polling"
    assert jobs[0]["status"] == "queued"
    # Polling has no debounce: available_at must be "now", not now+45s.
    assert jobs[0]["available_at"] == FIXED_NOW
    assert _count(database_url, "runs") == 0

    cursor = _cursors(database_url)[0]
    assert cursor["last_seen_updated_at"] == boundary
    assert cursor["etag"] == '"list-v1"'
    assert cursor["last_polled_at"] == FIXED_NOW
    assert cursor["last_error"] is None


def test_poll_304_does_not_create_jobs_or_move_cursor(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    seen_cursor = FIXED_NOW - timedelta(minutes=5)
    _seed_cursor(
        database_url,
        last_seen_updated_at=seen_cursor,
        etag='"etag-1"',
        last_error="rate_limited",
        last_polled_at=seen_cursor,
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers.get("if-none-match") == '"etag-1"'
        return httpx.Response(304, headers={"ETag": '"etag-1"'})

    results = _run_poll(database_url, handler)

    assert seen[0].method == "GET"
    assert results[0].outcome is PollOutcome.NOT_MODIFIED
    assert results[0].jobs_queued == 0
    assert _jobs(database_url) == []

    cursor = _cursors(database_url)[0]
    assert cursor["last_seen_updated_at"] == seen_cursor
    assert cursor["etag"] == '"etag-1"'
    assert cursor["last_polled_at"] == FIXED_NOW
    assert cursor["last_error"] is None


def test_poll_new_pr_is_enqueued_and_the_next_cycle_deduplicates(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    payloads = [_pr_payload(number=PR_NUMBER, updated_at=FIXED_NOW - timedelta(minutes=5))]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=payloads)

    first = _run_poll(database_url, handler)
    second = _run_poll(database_url, handler)

    assert first[0].jobs_queued == 1
    assert second[0].jobs_queued == 0
    assert second[0].jobs_deduplicated == 1
    assert len(_jobs(database_url)) == 1
    assert [request.method for request in seen] == ["GET", "GET"]


def test_poll_new_head_sha_creates_a_new_job_and_supersedes_the_old(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    responses: Iterator[httpx.Response] = iter(
        [
            httpx.Response(
                200,
                json=[_pr_payload(head_sha=HEAD_SHA, updated_at=FIXED_NOW - timedelta(minutes=5))],
            ),
            httpx.Response(
                200,
                json=[
                    _pr_payload(
                        head_sha=NEW_HEAD_SHA,
                        updated_at=FIXED_NOW - timedelta(minutes=1),
                    )
                ],
            ),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return next(responses)

    first = _run_poll(database_url, handler)
    second = _run_poll(database_url, handler)

    assert first[0].jobs_queued == 1
    assert second[0].jobs_queued == 1

    jobs = _jobs(database_url)
    assert [(job["head_sha"], job["status"]) for job in jobs] == [
        (HEAD_SHA, "superseded"),
        (NEW_HEAD_SHA, "queued"),
    ]


def test_poll_reopens_current_sha_after_out_of_order_webhook(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    now = datetime.now(UTC)
    settings = _settings(
        database_url,
        RUN_ROOT=str(tmp_path / "runs"),
        HEARTBEAT_SECONDS="1",
    )
    payloads = [
        _pr_payload(
            head_sha=NEW_HEAD_SHA,
            updated_at=now - timedelta(minutes=1),
        )
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payloads)

    first = _run_poll(database_url, handler, settings=settings, clock=now)
    assert first[0].jobs_queued == 1

    async def enqueue_old_webhook() -> EnqueueResult:
        engine = create_engine(settings)
        try:
            factory = create_session_factory(engine)
            service = QueueService(factory, settings, clock=lambda: now)
            return await service.enqueue(
                repo_full_name=REPO_FULL_NAME,
                pr_number=PR_NUMBER,
                head_sha=OLD_HEAD_SHA,
                trigger=Trigger.WEBHOOK,
                event_action=EventAction.OPENED,
                delivery_id="out-of-order-delivery",
            )
        finally:
            await engine.dispose()

    old = asyncio.run(enqueue_old_webhook())
    assert old.outcome is EnqueueOutcome.QUEUED
    jobs = _jobs(database_url)
    assert [(job["head_sha"], job["status"]) for job in jobs] == [
        (OLD_HEAD_SHA, "queued"),
        (NEW_HEAD_SHA, "superseded"),
    ]

    second = _run_poll(database_url, handler, settings=settings, clock=now)
    assert second[0].jobs_reopened == 1
    assert second[0].jobs_queued == 1
    queued_current = [
        job
        for job in _jobs(database_url)
        if job["head_sha"] == NEW_HEAD_SHA and job["status"] == "queued"
    ]
    assert len(queued_current) == 1

    async def run_worker_once() -> tuple[Any, SuccessExecutor]:
        engine = create_engine(settings)
        try:
            factory = create_session_factory(engine)
            executor = SuccessExecutor()
            worker = Worker(
                factory,
                settings,
                github=FakeGitHub(pr=_pr(head_sha=NEW_HEAD_SHA)),
                checkout=FakeCheckout(tmp_path),
                executor=executor,
            )
            result = await worker.process_next()
            return result, executor
        finally:
            await engine.dispose()

    result, executor = asyncio.run(run_worker_once())
    assert result.outcome is WorkerOutcome.COMPLETED
    assert executor.contexts[-1].head_sha == NEW_HEAD_SHA


@pytest.mark.parametrize(
    ("run_status", "review_id"),
    [
        ("published", 99),
        ("running", None),
    ],
)
def test_poll_does_not_reopen_reviewed_or_active_current_sha(
    postgres_database: DatabaseFactory,
    run_status: str,
    review_id: int | None,
) -> None:
    database_url = postgres_database()
    payloads = [
        _pr_payload(
            head_sha=NEW_HEAD_SHA,
            updated_at=FIXED_NOW - timedelta(minutes=1),
        )
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/repos/{REPO_FULL_NAME}/pulls/{PR_NUMBER}":
            return httpx.Response(
                200,
                json=_pull_request_object(head_sha=NEW_HEAD_SHA),
            )
        return httpx.Response(200, json=payloads)

    _run_poll(database_url, handler)

    assert _enqueue_webhook(database_url, head_sha=OLD_HEAD_SHA, now=FIXED_NOW).outcome is (
        EnqueueOutcome.QUEUED
    )
    current_job = next(job for job in _jobs(database_url) if job["head_sha"] == NEW_HEAD_SHA)
    _insert_run_for_job(
        database_url,
        job_id=current_job["id"],
        head_sha=NEW_HEAD_SHA,
        status=run_status,
        review_id=review_id,
    )

    second = _run_poll(database_url, handler)

    assert second[0].jobs_reopened == 0
    assert second[0].jobs_queued == 0
    current = next(job for job in _jobs(database_url) if job["head_sha"] == NEW_HEAD_SHA)
    assert current["status"] == "superseded"


def test_recovery_reopens_current_sha_on_etag_304(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    list_payload = [
        _pr_payload(
            head_sha=NEW_HEAD_SHA,
            updated_at=FIXED_NOW - timedelta(minutes=1),
        )
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/repos/{REPO_FULL_NAME}/pulls/{PR_NUMBER}":
            return httpx.Response(200, json=_pull_request_object(head_sha=NEW_HEAD_SHA))
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, headers={"ETag": '"v1"'})
        return httpx.Response(200, headers={"ETag": '"v1"'}, json=list_payload)

    first = _run_poll(database_url, handler)
    assert first[0].jobs_queued == 1
    cursor_before = _cursors(database_url)[0]
    assert cursor_before["etag"] == '"v1"'

    assert (
        _enqueue_webhook(database_url, head_sha=OLD_HEAD_SHA, now=FIXED_NOW).outcome
        is EnqueueOutcome.QUEUED
    )
    second = _run_poll(database_url, handler)

    assert second[0].outcome is PollOutcome.NOT_MODIFIED
    jobs = _jobs(database_url)
    current = next(job for job in jobs if job["head_sha"] == NEW_HEAD_SHA)
    assert current["status"] == "queued"
    assert current["trigger"] == "polling"
    assert current["event_action"] is None
    assert current["delivery_id"] is None
    cursor_after = _cursors(database_url)[0]
    assert cursor_after["last_seen_updated_at"] == cursor_before["last_seen_updated_at"]
    assert cursor_after["etag"] == cursor_before["etag"]


def test_recovery_get_error_does_not_reopen_or_move_cursor(
    postgres_database: DatabaseFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    database_url = postgres_database()
    list_payload = [
        _pr_payload(
            head_sha=NEW_HEAD_SHA,
            updated_at=FIXED_NOW - timedelta(minutes=1),
        )
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/repos/{REPO_FULL_NAME}/pulls/{PR_NUMBER}":
            return httpx.Response(503, json={"message": "temporary"})
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, headers={"ETag": '"v1"'})
        return httpx.Response(200, headers={"ETag": '"v1"'}, json=list_payload)

    _run_poll(database_url, handler)
    cursor_before = _cursors(database_url)[0]
    assert (
        _enqueue_webhook(database_url, head_sha=OLD_HEAD_SHA, now=FIXED_NOW).outcome
        is EnqueueOutcome.QUEUED
    )

    with caplog.at_level(logging.INFO):
        second = _run_poll(database_url, handler)

    assert second[0].outcome is PollOutcome.NOT_MODIFIED
    current = next(job for job in _jobs(database_url) if job["head_sha"] == NEW_HEAD_SHA)
    assert current["status"] == "superseded"
    cursor_after = _cursors(database_url)[0]
    assert cursor_after["last_seen_updated_at"] == cursor_before["last_seen_updated_at"]
    assert cursor_after["etag"] == cursor_before["etag"]
    assert "polling_recovery_lookup_failed" in caplog.text
    assert "github_unavailable" in caplog.text


def test_recovery_reopens_older_pr_when_cursor_points_to_newer_pr(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    older_pr = 42
    newer_pr = 43
    newer_sha = "e" * 40
    list_payload = [
        _pr_payload(
            number=newer_pr,
            head_sha=newer_sha,
            updated_at=FIXED_NOW - timedelta(minutes=1),
        ),
        _pr_payload(
            number=older_pr,
            head_sha=NEW_HEAD_SHA,
            updated_at=FIXED_NOW - timedelta(minutes=6),
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/repos/{REPO_FULL_NAME}/pulls/{older_pr}":
            return httpx.Response(
                200,
                json=_pull_request_object(pr_number=older_pr, head_sha=NEW_HEAD_SHA),
            )
        if request.url.path == f"/repos/{REPO_FULL_NAME}/pulls/{newer_pr}":
            return httpx.Response(404)
        return httpx.Response(200, json=list_payload)

    first = _run_poll(database_url, handler)
    assert first[0].jobs_queued == 2
    assert _cursors(database_url)[0]["last_seen_updated_at"] == FIXED_NOW - timedelta(minutes=1)

    assert (
        _enqueue_webhook(
            database_url,
            head_sha=OLD_HEAD_SHA,
            now=FIXED_NOW,
            pr_number=older_pr,
        ).outcome
        is EnqueueOutcome.QUEUED
    )
    before_keys = {job["dedup_key"] for job in _jobs(database_url)}

    second = _run_poll(database_url, handler)

    jobs = _jobs(database_url)
    assert {job["dedup_key"] for job in jobs} == before_keys
    pr42_current = next(
        job for job in jobs if job["pr_number"] == older_pr and job["head_sha"] == NEW_HEAD_SHA
    )
    assert pr42_current["status"] == "queued"
    pr43 = next(job for job in jobs if job["pr_number"] == newer_pr)
    assert pr43["status"] == "queued"
    assert second[0].prs_skipped >= 1


def test_recovery_respects_daily_cap(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, MAX_RUNS_PER_PR_PER_DAY="3")
    list_payload = [
        _pr_payload(
            head_sha=NEW_HEAD_SHA,
            updated_at=FIXED_NOW - timedelta(minutes=1),
        )
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/repos/{REPO_FULL_NAME}/pulls/{PR_NUMBER}":
            return httpx.Response(200, json=_pull_request_object(head_sha=NEW_HEAD_SHA))
        return httpx.Response(200, json=list_payload)

    _run_poll(database_url, handler, settings=settings)
    for index in range(3):
        _insert_started_run(database_url, index=index)
    assert _enqueue_webhook(
        database_url,
        head_sha=OLD_HEAD_SHA,
        now=FIXED_NOW,
        settings=settings,
    ).outcome in {EnqueueOutcome.QUEUED, EnqueueOutcome.DAILY_LIMIT}

    _run_poll(database_url, handler, settings=settings)

    current = next(job for job in _jobs(database_url) if job["head_sha"] == NEW_HEAD_SHA)
    assert current["status"] == "superseded"


def test_poll_filters_ignore_fork_draft_bot_closed_and_merged(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    payloads = [
        _pr_payload(number=1, updated_at=FIXED_NOW - timedelta(minutes=2)),
        _pr_payload(
            number=2,
            head_repo_full_name="someone/fork",
            head_repo_id=999,
            updated_at=FIXED_NOW - timedelta(minutes=2),
        ),
        _pr_payload(number=3, include_head_repo=False, updated_at=FIXED_NOW - timedelta(minutes=2)),
        _pr_payload(number=4, draft=True, updated_at=FIXED_NOW - timedelta(minutes=2)),
        _pr_payload(number=5, author_type="Bot", updated_at=FIXED_NOW - timedelta(minutes=2)),
        _pr_payload(
            number=6,
            author_login="dependabot[bot]",
            updated_at=FIXED_NOW - timedelta(minutes=2),
        ),
        _pr_payload(number=7, state="closed", updated_at=FIXED_NOW - timedelta(minutes=2)),
        _pr_payload(
            number=8,
            merged_at="2026-12-02T11:50:00Z",
            updated_at=FIXED_NOW - timedelta(minutes=2),
        ),
        _pr_payload(number=9, include_user=False, updated_at=FIXED_NOW - timedelta(minutes=2)),
        _pr_payload(
            number=10,
            head_repo_full_name="other/repo",
            base_repo_full_name="other/repo",
            updated_at=FIXED_NOW - timedelta(minutes=2),
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payloads)

    results = _run_poll(database_url, handler)

    assert results[0].prs_returned == 10
    assert results[0].prs_skipped == 9
    assert results[0].jobs_queued == 1
    assert [job["pr_number"] for job in _jobs(database_url)] == [1]


def test_poll_filter_flags_missing_base_repo_and_repo_ids() -> None:
    missing_base = parse_pull_request_summary(
        _pr_payload(number=1, base_repo_full_name=None),
        repo_full_name=REPO_FULL_NAME,
    )
    missing_ids = parse_pull_request_summary(
        _pr_payload(number=2, head_repo_id=None, base_repo_id=None),
        repo_full_name=REPO_FULL_NAME,
    )

    assert poll_ignore_reason(missing_base, REPO_FULL_NAME) is IgnoreReason.BASE_REPO_MISSING
    assert poll_ignore_reason(missing_ids, REPO_FULL_NAME) is IgnoreReason.REPO_ID_MISSING


def test_poll_only_queries_allowlisted_repositories(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, ALLOWLIST_REPOS="other/repo")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    results = _run_poll(database_url, handler, settings=settings)

    assert len(seen) == 1
    assert seen[0].url.path == "/repos/other/repo/pulls"
    assert results[0].outcome is PollOutcome.PROCESSED
    assert _jobs(database_url) == []
    cursor = _cursors(database_url)[0]
    assert cursor["last_seen_updated_at"] == FIXED_NOW - timedelta(minutes=15)


def test_poll_skips_bare_allowlist_entries(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, ALLOWLIST_REPOS="yandex-takehome")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a bare allowlist entry must not produce a GitHub call")

    results = _run_poll(database_url, handler, settings=settings)

    assert results == []
    assert _jobs(database_url) == []
    assert _cursors(database_url) == []


def test_poll_keeps_a_separate_cursor_per_allowlisted_repository(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, ALLOWLIST_REPOS="alpha/one,beta/two")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=[])

    results = _run_poll(database_url, handler, settings=settings)

    assert seen == ["/repos/alpha/one/pulls", "/repos/beta/two/pulls"]
    assert len(results) == 2
    cursors = _cursors(database_url)
    assert [row["repo_full_name"] for row in cursors] == ["alpha/one", "beta/two"]
    assert all(row["last_error"] is None for row in cursors)


def test_poll_server_error_keeps_the_cursor_and_records_a_sanitized_error(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    seen_cursor = FIXED_NOW - timedelta(minutes=5)
    _seed_cursor(database_url, last_seen_updated_at=seen_cursor, etag='"etag-1"')

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            headers={"Retry-After": "90"},
            json={"message": TOKEN},
        )

    results = _run_poll(database_url, handler)

    assert results[0].outcome is PollOutcome.ERROR
    assert results[0].error_code == "github_unavailable"
    assert results[0].retry_after_seconds == 90.0
    assert next_poll_delay_seconds(_settings(database_url), results) == 90.0
    assert _jobs(database_url) == []

    cursor = _cursors(database_url)[0]
    assert cursor["last_seen_updated_at"] == seen_cursor
    assert cursor["etag"] == '"etag-1"'
    assert cursor["last_polled_at"] == FIXED_NOW
    assert cursor["last_error"] == "github_unavailable"
    assert TOKEN not in str(cursor)


def test_poll_rate_limit_keeps_the_cursor_and_uses_retry_after(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    seen_cursor = FIXED_NOW - timedelta(minutes=5)
    _seed_cursor(database_url, last_seen_updated_at=seen_cursor, etag='"etag-1"')

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"}, json={})

    results = _run_poll(database_url, handler)

    assert results[0].outcome is PollOutcome.ERROR
    assert results[0].error_code == "rate_limited"
    assert results[0].retry_after_seconds == 120.0
    assert next_poll_delay_seconds(_settings(database_url), results) == 120.0

    cursor = _cursors(database_url)[0]
    assert cursor["last_seen_updated_at"] == seen_cursor
    assert cursor["last_error"] == "rate_limited"


def test_next_poll_delay_uses_interval_and_error_backoff() -> None:
    settings = _settings("postgresql+asyncpg://reviewer:test@localhost/reviewer_test")
    error = RepoPollResult(
        repo_full_name=REPO_FULL_NAME,
        outcome=PollOutcome.ERROR,
        error_code="github_unavailable",
    )
    rate_limited = RepoPollResult(
        repo_full_name=REPO_FULL_NAME,
        outcome=PollOutcome.ERROR,
        error_code="rate_limited",
        retry_after_seconds=120.0,
    )

    assert next_poll_delay_seconds(settings, []) == 1.0
    assert next_poll_delay_seconds(settings, [error]) == 30.0
    assert next_poll_delay_seconds(settings, [rate_limited]) == 120.0


def test_run_forever_stops_promptly_during_a_long_interval(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, POLL_INTERVAL_SECONDS="60")

    async def scenario() -> float:
        engine = create_engine(settings)
        first_poll = asyncio.Event()

        def handler(request: httpx.Request) -> httpx.Response:
            first_poll.set()
            return httpx.Response(200, json=[])

        async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        github = GitHubClient(settings, client=async_client)
        try:
            factory = create_session_factory(engine)
            poller = PollingService(
                factory,
                settings,
                github,
                queue=QueueService(factory, settings),
            )
            task = asyncio.create_task(poller.run_forever())
            await asyncio.wait_for(first_poll.wait(), timeout=2)
            await asyncio.sleep(0.05)
            started = time.monotonic()
            poller.request_stop()
            await asyncio.wait_for(task, timeout=2)
            return time.monotonic() - started
        finally:
            await github.aclose()
            await async_client.aclose()
            await engine.dispose()

    assert asyncio.run(scenario()) < 1.0


def test_poll_caps_each_repository_at_100_prs_per_cycle_and_drains_the_tail(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    payloads = [
        _pr_payload(
            number=number,
            head_sha=f"{number:040x}",
            updated_at=FIXED_NOW - timedelta(seconds=number),
        )
        for number in range(1, 121)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=payloads[100:])
        return httpx.Response(
            200,
            headers={
                "Link": '<https://api.github.test/repos/x/y/pulls?page=2>; rel="next"',
            },
            json=payloads[:100],
        )

    first = _run_poll(database_url, handler)
    assert first[0].jobs_queued == 100
    assert first[0].cap_reached is True
    assert first[0].pages_fetched == 1
    assert len(_jobs(database_url)) == 100
    # The cursor must not skip the unprocessed tail; the ETag is cleared to
    # force a full re-fetch instead of a 304 next cycle.
    first_cursor = _cursors(database_url)[0]
    assert first_cursor["last_seen_updated_at"] == FIXED_NOW - timedelta(minutes=15)
    assert first_cursor["etag"] is None

    second = _run_poll(database_url, handler)
    assert second[0].jobs_queued == 20
    assert second[0].jobs_deduplicated == 100
    assert second[0].pages_fetched == 2
    assert second[0].cap_reached is False

    jobs = _jobs(database_url)
    assert len(jobs) == 120
    assert sorted(job["pr_number"] for job in jobs) == list(range(1, 121))
    assert _cursors(database_url)[0]["last_seen_updated_at"] == FIXED_NOW - timedelta(seconds=1)


def test_polling_recovers_a_pr_when_the_webhook_was_missed(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[_pr_payload(updated_at=FIXED_NOW - timedelta(minutes=1))],
        )

    results = _run_poll(database_url, handler)

    assert results[0].jobs_queued == 1
    jobs = _jobs(database_url)
    assert len(jobs) == 1
    assert jobs[0]["trigger"] == "polling"
    assert jobs[0]["status"] == "queued"
    # The webhook was never involved: no delivery row and no B run.
    assert _count(database_url, "webhook_deliveries") == 0
    assert _count(database_url, "runs") == 0


def test_poll_daily_cap_creates_a_skipped_job(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, MAX_RUNS_PER_PR_PER_DAY="3")
    for index in range(3):
        _insert_started_run(database_url, index=index)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[_pr_payload(head_sha=NEW_HEAD_SHA, updated_at=FIXED_NOW - timedelta(minutes=1))],
        )

    results = _run_poll(database_url, handler, settings=settings)

    assert results[0].jobs_daily_limited == 1
    assert results[0].jobs_queued == 0
    jobs = _jobs(database_url)
    capped = [job for job in jobs if job["head_sha"] == NEW_HEAD_SHA]
    assert len(capped) == 1
    assert capped[0]["status"] == "skipped"
    assert capped[0]["last_error_code"] == "daily_run_limit"


def test_processing_disabled_skips_polling_jobs(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, PROCESSING_ENABLED="false")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        raise AssertionError("polling must not call GitHub when processing is disabled")

    results = _run_poll(database_url, handler, settings=settings)

    assert seen == []
    assert results[0].outcome is PollOutcome.DISABLED
    assert results[0].reason == "processing_disabled"
    assert _jobs(database_url) == []
    assert _cursors(database_url) == []


def test_polling_logs_do_not_leak_the_pat(
    postgres_database: DatabaseFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    database_url = postgres_database()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"message": TOKEN})

    with caplog.at_level(logging.DEBUG):
        results = _run_poll(database_url, handler)

    assert results[0].error_code == "github_unavailable"
    assert TOKEN not in caplog.text
    assert "Bearer" not in caplog.text
    assert "authorization" not in caplog.text.lower()


class _FailingQueue:
    async def enqueue(
        self,
        *,
        repo_full_name: str,
        pr_number: int,
        head_sha: str,
        trigger: Trigger,
        event_action: EventAction | None = None,
        delivery_id: str | None = None,
        event: str = "pull_request",
        purpose: Purpose = Purpose.REVIEW,
        reopen_superseded: bool = False,
    ) -> EnqueueResult:
        raise OperationalError("INSERT INTO jobs", {}, Exception("db down"))

    async def reopen_superseded_current(
        self,
        *,
        repo_full_name: str,
        pr_number: int,
        head_sha: str,
        trigger: Trigger = Trigger.POLLING,
        purpose: Purpose = Purpose.REVIEW,
    ) -> EnqueueResult:
        raise OperationalError("SELECT jobs", {}, Exception("db down"))


def test_poll_cursor_is_not_advanced_when_enqueue_fails(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url)

    async def scenario() -> list[RepoPollResult]:
        engine = create_engine(settings)
        async_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json=[
                        _pr_payload(
                            updated_at=FIXED_NOW - timedelta(minutes=1),
                        )
                    ],
                )
            )
        )
        github = GitHubClient(settings, client=async_client)
        try:
            factory = create_session_factory(engine)
            poller = PollingService(
                factory,
                settings,
                github,
                queue=_FailingQueue(),
                clock=lambda: FIXED_NOW,
            )
            return await poller.poll_once()
        finally:
            await github.aclose()
            await async_client.aclose()
            await engine.dispose()

    results = asyncio.run(scenario())

    assert results[0].outcome is PollOutcome.ERROR
    assert results[0].error_code == "queue_unavailable"
    assert _jobs(database_url) == []
    cursor = _cursors(database_url)[0]
    assert cursor["last_seen_updated_at"] is None
    assert cursor["etag"] is None
    assert cursor["last_error"] == "queue_unavailable"
