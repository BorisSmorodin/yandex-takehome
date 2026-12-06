from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.config import Settings, load_settings
from app.db import create_engine, create_session_factory
from app.models import EventAction, JobStatus, Purpose, Trigger
from app.queue import DAILY_LIMIT_REASON, EnqueueOutcome, QueueService, dedup_key
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.db_helpers import DatabaseFactory, execute, fetch_all
from tests.webhook_fixtures import (
    HEAD_SHA,
    NEW_HEAD_SHA,
    OLD_HEAD_SHA,
    PR_NUMBER,
    REPO_FULL_NAME,
    WEBHOOK_SECRET,
)

FIXED_NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _settings(database_url: str, **overrides: str) -> Settings:
    return load_settings(
        {
            "DATABASE_URL": database_url,
            "GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "ALLOWLIST_REPOS": REPO_FULL_NAME,
            **overrides,
        }
    )


def _run_scenario(
    settings: Settings,
    scenario: Callable[[async_sessionmaker[AsyncSession]], Awaitable[Any]],
) -> Any:
    async def wrapped() -> Any:
        engine = create_engine(settings)
        try:
            factory = create_session_factory(engine)
            return await scenario(factory)
        finally:
            await engine.dispose()

    return asyncio.run(wrapped())


def _jobs(database_url: str) -> list[dict[str, Any]]:
    return fetch_all(
        database_url,
        """
        SELECT dedup_key, head_sha, trigger, status, last_error_code, available_at,
               event_action, delivery_id, finished_at
        FROM jobs
        ORDER BY created_at, dedup_key
        """,
    )


def _deliveries(database_url: str) -> list[dict[str, Any]]:
    return fetch_all(
        database_url,
        "SELECT delivery_id, status, error_code FROM webhook_deliveries ORDER BY delivery_id",
    )


def _insert_job(
    database_url: str,
    *,
    head_sha: str,
    status: str,
    pr_number: int = PR_NUMBER,
) -> None:
    now = datetime.now(UTC)
    execute(
        database_url,
        """
        INSERT INTO jobs (
            dedup_key, repo_full_name, pr_number, head_sha, purpose, trigger,
            status, available_at, finished_at
        )
        VALUES (
            :dedup_key, :repo, :pr_number, :head_sha, 'review', 'webhook',
            :status, :now, :now
        )
        """,
        {
            "dedup_key": f"seed#{pr_number}#{head_sha}#review",
            "repo": REPO_FULL_NAME,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "status": status,
            "now": now,
        },
    )


def _insert_run(
    database_url: str,
    *,
    index: int,
    status: str,
    started_at: datetime,
    opencode_session_id: str | None,
) -> None:
    now = datetime.now(UTC)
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
            finished_at, opencode_session_id
        )
        SELECT id, :repo, :pr_number, :head_sha, :status, :started_at,
               :now, :session
        FROM new_job
        """,
        {
            "dedup_key": f"seed-run#{index}#review",
            "repo": REPO_FULL_NAME,
            "pr_number": PR_NUMBER,
            "head_sha": head_sha,
            "now": now,
            "status": status,
            "started_at": started_at,
            "session": opencode_session_id,
        },
    )


def test_dedup_key_matches_spec() -> None:
    assert (
        dedup_key("BorisSmorodin/Yandex-Takehome", 42, "A" * 40, Purpose.REVIEW)
        == f"{REPO_FULL_NAME}#42#{'a' * 40}#review"
    )


def test_opened_is_available_immediately(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: FIXED_NOW)
        return await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.OPENED,
            delivery_id="delivery-opened",
        )

    result = _run_scenario(settings, scenario)

    assert result.outcome is EnqueueOutcome.QUEUED
    assert result.available_at == FIXED_NOW
    job = _jobs(database_url)[0]
    assert job["status"] == JobStatus.QUEUED.value
    assert job["available_at"] == FIXED_NOW


def test_synchronize_uses_configured_debounce(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, DEBOUNCE_SECONDS="30")

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: FIXED_NOW)
        return await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.SYNCHRONIZE,
            delivery_id="delivery-sync",
        )

    result = _run_scenario(settings, scenario)

    assert result.outcome is EnqueueOutcome.QUEUED
    assert result.available_at == FIXED_NOW + timedelta(seconds=30)
    assert _jobs(database_url)[0]["available_at"] == FIXED_NOW + timedelta(seconds=30)


def test_enqueue_without_delivery_id_supports_polling(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: FIXED_NOW)
        return await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=HEAD_SHA,
            trigger=Trigger.POLLING,
        )

    result = _run_scenario(settings, scenario)

    assert result.outcome is EnqueueOutcome.QUEUED
    assert _jobs(database_url)[0]["delivery_id"] is None
    assert _deliveries(database_url) == []


def test_existing_job_is_deduplicated(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: FIXED_NOW)
        first = await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.OPENED,
            delivery_id="delivery-1",
        )
        second = await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.SYNCHRONIZE,
            delivery_id="delivery-2",
        )
        return first, second

    first, second = _run_scenario(settings, scenario)

    assert first.outcome is EnqueueOutcome.QUEUED
    assert second.outcome is EnqueueOutcome.DEDUPLICATED
    assert len(_jobs(database_url)) == 1
    deliveries = {row["delivery_id"]: row for row in _deliveries(database_url)}
    assert deliveries["delivery-1"]["status"] == "accepted"
    assert deliveries["delivery-2"]["status"] == "ignored"
    assert deliveries["delivery-2"]["error_code"] == "job_exists"


def test_new_head_supersedes_queued_and_claimed_jobs(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    _insert_job(database_url, head_sha=OLD_HEAD_SHA, status=JobStatus.QUEUED.value)
    _insert_job(database_url, head_sha="d" * 40, status=JobStatus.CLAIMED.value)
    _insert_job(database_url, head_sha="e" * 40, status=JobStatus.DONE.value)
    _insert_job(database_url, head_sha="f" * 40, status=JobStatus.FAILED.value)
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: FIXED_NOW)
        return await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=NEW_HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.SYNCHRONIZE,
            delivery_id="delivery-new",
        )

    result = _run_scenario(settings, scenario)

    assert result.outcome is EnqueueOutcome.QUEUED
    jobs = {job["head_sha"]: job for job in _jobs(database_url)}
    assert jobs[OLD_HEAD_SHA]["status"] == JobStatus.SUPERSEDED.value
    assert jobs["d" * 40]["status"] == JobStatus.SUPERSEDED.value
    assert jobs["e" * 40]["status"] == JobStatus.DONE.value
    assert jobs["f" * 40]["status"] == JobStatus.FAILED.value
    assert jobs[NEW_HEAD_SHA]["status"] == JobStatus.QUEUED.value


def test_supersede_does_not_touch_other_pr(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    _insert_job(database_url, head_sha=OLD_HEAD_SHA, status=JobStatus.QUEUED.value, pr_number=99)
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: FIXED_NOW)
        return await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=NEW_HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.OPENED,
            delivery_id="delivery-pr-42",
        )

    result = _run_scenario(settings, scenario)

    assert result.outcome is EnqueueOutcome.QUEUED
    jobs = _jobs(database_url)
    other_pr_job = next(job for job in jobs if job["dedup_key"].startswith("seed#99#"))
    assert other_pr_job["status"] == JobStatus.QUEUED.value


def test_daily_cap_counts_failed_after_running(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    now = datetime.now(UTC)
    for index in range(4):
        _insert_run(
            database_url,
            index=index,
            status="published",
            started_at=now - timedelta(hours=1),
            opencode_session_id=f"session-{index}",
        )
    _insert_run(
        database_url,
        index=4,
        status="failed",
        started_at=now - timedelta(hours=2),
        opencode_session_id="failed-session",
    )
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: now)
        return await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=NEW_HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.OPENED,
            delivery_id="delivery-cap",
        )

    result = _run_scenario(settings, scenario)

    assert result.outcome is EnqueueOutcome.DAILY_LIMIT
    job = next(job for job in _jobs(database_url) if job["head_sha"] == NEW_HEAD_SHA)
    assert job["status"] == JobStatus.SKIPPED.value
    assert job["last_error_code"] == DAILY_LIMIT_REASON
    assert job["finished_at"] is not None


def test_daily_cap_counts_failed_run_by_started_at(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    now = datetime.now(UTC)
    for index in range(5):
        _insert_run(
            database_url,
            index=index,
            status="running",
            started_at=now - timedelta(hours=1),
            opencode_session_id=None,
        )
    # Simulate running -> failed after B started; daily cap must still count.
    execute(database_url, "UPDATE runs SET status = 'failed'")
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: now)
        return await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=NEW_HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.OPENED,
            delivery_id="delivery-cap-started-at",
        )

    result = _run_scenario(settings, scenario)

    # D-088: status is irrelevant; reaching B (started_at) consumes the cap
    # even when the run later failed and has no session/exit-code markers.
    assert result.outcome is EnqueueOutcome.DAILY_LIMIT


def test_daily_cap_honors_configured_limit(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    now = datetime.now(UTC)
    for index in range(3):
        _insert_run(
            database_url,
            index=index,
            status="published",
            started_at=now - timedelta(hours=1),
            opencode_session_id=f"session-{index}",
        )
    settings = _settings(database_url, MAX_RUNS_PER_PR_PER_DAY="3")

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: now)
        return await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=NEW_HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.OPENED,
            delivery_id="delivery-cap-3",
        )

    result = _run_scenario(settings, scenario)

    assert result.outcome is EnqueueOutcome.DAILY_LIMIT
    job = next(job for job in _jobs(database_url) if job["head_sha"] == NEW_HEAD_SHA)
    assert job["status"] == JobStatus.SKIPPED.value


def test_daily_cap_still_supersedes_old_jobs(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    now = datetime.now(UTC)
    for index in range(5):
        _insert_run(
            database_url,
            index=index,
            status="published",
            started_at=now - timedelta(hours=1),
            opencode_session_id=f"session-{index}",
        )
    _insert_job(database_url, head_sha=OLD_HEAD_SHA, status=JobStatus.QUEUED.value)
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: now)
        return await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=NEW_HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.SYNCHRONIZE,
            delivery_id="delivery-cap-supersede",
        )

    result = _run_scenario(settings, scenario)

    assert result.outcome is EnqueueOutcome.DAILY_LIMIT
    jobs = {job["head_sha"]: job for job in _jobs(database_url)}
    assert jobs[OLD_HEAD_SHA]["status"] == JobStatus.SUPERSEDED.value
    assert jobs[NEW_HEAD_SHA]["status"] == JobStatus.SKIPPED.value


def test_polling_reopens_a_superseded_current_head_without_review(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        service = QueueService(factory, settings, clock=lambda: FIXED_NOW)
        current = await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=NEW_HEAD_SHA,
            trigger=Trigger.POLLING,
        )
        out_of_order = await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=OLD_HEAD_SHA,
            trigger=Trigger.WEBHOOK,
            event_action=EventAction.OPENED,
        )
        reopened = await service.enqueue(
            repo_full_name=REPO_FULL_NAME,
            pr_number=PR_NUMBER,
            head_sha=NEW_HEAD_SHA,
            trigger=Trigger.POLLING,
            reopen_superseded=True,
        )
        return current, out_of_order, reopened

    current, out_of_order, reopened = _run_scenario(settings, scenario)

    assert current.outcome is EnqueueOutcome.QUEUED
    assert out_of_order.outcome is EnqueueOutcome.QUEUED
    assert reopened.outcome is EnqueueOutcome.REOPENED
    assert reopened.job_status == JobStatus.QUEUED.value
    assert reopened.available_at == FIXED_NOW
    jobs = {job["head_sha"]: job for job in _jobs(database_url)}
    assert jobs[NEW_HEAD_SHA]["status"] == JobStatus.QUEUED.value
    assert jobs[NEW_HEAD_SHA]["trigger"] == Trigger.POLLING.value
    assert jobs[NEW_HEAD_SHA]["event_action"] is None
    assert jobs[NEW_HEAD_SHA]["delivery_id"] is None
    assert jobs[OLD_HEAD_SHA]["status"] == JobStatus.QUEUED.value


def test_concurrent_enqueue_of_same_head_creates_one_job(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        first_service = QueueService(factory, settings, clock=lambda: FIXED_NOW)
        second_service = QueueService(factory, settings, clock=lambda: FIXED_NOW)
        return await asyncio.gather(
            first_service.enqueue(
                repo_full_name=REPO_FULL_NAME,
                pr_number=PR_NUMBER,
                head_sha=HEAD_SHA,
                trigger=Trigger.WEBHOOK,
                event_action=EventAction.OPENED,
                delivery_id="delivery-concurrent-1",
            ),
            second_service.enqueue(
                repo_full_name=REPO_FULL_NAME,
                pr_number=PR_NUMBER,
                head_sha=HEAD_SHA,
                trigger=Trigger.WEBHOOK,
                event_action=EventAction.OPENED,
                delivery_id="delivery-concurrent-2",
            ),
        )

    results = _run_scenario(settings, scenario)

    outcomes = sorted(result.outcome.value for result in results)
    assert outcomes == ["deduplicated", "queued"]
    assert len(_jobs(database_url)) == 1
    assert len(_deliveries(database_url)) == 2
