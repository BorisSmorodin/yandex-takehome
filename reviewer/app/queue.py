"""Durable job queue operations for webhook and polling triggers.

The repository implements the enqueue half of ``docs/04-spec/spec.md`` §4.3,
§4.7 and §2.3:

* one job per ``repo#pr#head_sha#purpose`` (unique ``dedup_key``);
* ``synchronize`` jobs get ``available_at = now + DEBOUNCE_SECONDS``;
* a new head SHA supersedes queued/claimed jobs of the same PR;
* the rolling 24-hour daily cap counts runs that reached the B runner;
* webhook deliveries are deduplicated by ``X-GitHub-Delivery``;
* polling can reopen a superseded job for the current head SHA when no review
  or active run exists (out-of-order webhook recovery, Q-T3-6).

Claim/lease, worker execution and polling cursors are intentionally out of
scope here (T-4/T-11).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models import (
    DeliveryStatus,
    EventAction,
    Job,
    JobStatus,
    Purpose,
    Run,
    RunStatus,
    Trigger,
    WebhookDelivery,
)

DAILY_WINDOW: Final[timedelta] = timedelta(hours=24)
DAILY_LIMIT_REASON: Final[str] = "daily_run_limit"
JOB_EXISTS_REASON: Final[str] = "job_exists"
ACTIVE_RUN_STATUSES: Final[tuple[str, ...]] = (
    RunStatus.PREPARING.value,
    RunStatus.RUNNING.value,
    RunStatus.VALIDATING.value,
    RunStatus.REPAIRING.value,
    RunStatus.PUBLISHING.value,
)

# D-088: a run counts toward the daily cap once it reached the B runner, which
# T-4 records as runs.started_at. Status is not used: a run that started and
# later failed must still consume the per-PR daily budget.


class EnqueueOutcome(StrEnum):
    QUEUED = "queued"
    REOPENED = "reopened"
    DEDUPLICATED = "deduplicated"
    DAILY_LIMIT = "daily_limit"
    DUPLICATE_DELIVERY = "duplicate_delivery"


@dataclass(frozen=True)
class EnqueueResult:
    outcome: EnqueueOutcome
    job_id: UUID | None = None
    job_status: str | None = None
    available_at: datetime | None = None


def dedup_key(repo_full_name: str, pr_number: int, head_sha: str, purpose: Purpose) -> str:
    """Build the spec §2.3 dedup key."""
    return (
        f"{repo_full_name.strip().lower()}#{pr_number}#{head_sha.strip().lower()}#{purpose.value}"
    )


class QueueService:
    """Transactional enqueue operations shared by webhook and polling."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))

    def now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("queue clock must return timezone-aware datetimes")
        return value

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
        """Enqueue one job and apply dedup, supersede and the daily cap.

        ``reopen_superseded`` is used only by polling reconciliation. It revives
        a superseded job for the same current head SHA when the SHA has no
        review and no active/terminal work is in flight. Without it, an
        out-of-order webhook for an older SHA could permanently park the
        current SHA as ``superseded`` (Q-T3-6).
        """
        repo = repo_full_name.strip().lower()
        sha = head_sha.strip().lower()
        key = dedup_key(repo, pr_number, sha, purpose)
        now = self.now()

        async with self._session_factory() as session, session.begin():
            # Serialize concurrent enqueues for the same PR. Without this,
            # two webhooks could both observe cap-1 and exceed the daily
            # limit. The lock is released at commit.
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"{repo}#{pr_number}"},
            )

            if delivery_id is not None and not await self._claim_delivery(
                session,
                delivery_id=delivery_id,
                event=event,
                action=event_action,
                repo_full_name=repo,
                pr_number=pr_number,
                now=now,
            ):
                return EnqueueResult(outcome=EnqueueOutcome.DUPLICATE_DELIVERY)

            existing = await session.scalar(select(Job).where(Job.dedup_key == key))
            if existing is not None:
                if (
                    reopen_superseded
                    and existing.status == JobStatus.SUPERSEDED.value
                    and await self._reopen_superseded_job(
                        session,
                        existing,
                        repo_full_name=repo,
                        pr_number=pr_number,
                        now=now,
                        trigger=trigger,
                        event_action=event_action,
                        delivery_id=delivery_id,
                    )
                ):
                    if delivery_id is not None:
                        await self._finish_delivery(
                            session,
                            delivery_id=delivery_id,
                            status=DeliveryStatus.ACCEPTED,
                            error_code=None,
                            now=now,
                        )
                    return EnqueueResult(
                        outcome=EnqueueOutcome.REOPENED,
                        job_id=existing.id,
                        job_status=JobStatus.QUEUED.value,
                        available_at=now,
                    )
                if delivery_id is not None:
                    await self._finish_delivery(
                        session,
                        delivery_id=delivery_id,
                        status=DeliveryStatus.IGNORED,
                        error_code=JOB_EXISTS_REASON,
                        now=now,
                    )
                return EnqueueResult(
                    outcome=EnqueueOutcome.DEDUPLICATED,
                    job_id=existing.id,
                    job_status=existing.status,
                    available_at=existing.available_at,
                )

            await self._supersede_other_heads(
                session,
                repo_full_name=repo,
                pr_number=pr_number,
                current_head_sha=sha,
                now=now,
            )

            if await self._daily_cap_reached(session, repo, pr_number, now):
                job_id = await self._insert_job(
                    session,
                    key=key,
                    repo_full_name=repo,
                    pr_number=pr_number,
                    head_sha=sha,
                    trigger=trigger,
                    event_action=event_action,
                    delivery_id=delivery_id,
                    status=JobStatus.SKIPPED,
                    available_at=now,
                    finished_at=now,
                    error_code=DAILY_LIMIT_REASON,
                    purpose=purpose,
                )
                if job_id is None:
                    # A concurrent enqueue created the same dedup key
                    # despite the advisory lock (e.g. a different lock
                    # namespace); keep idempotency.
                    existing = await session.scalar(select(Job).where(Job.dedup_key == key))
                    if existing is None:
                        raise RuntimeError("job dedup conflict without an existing job")
                    if delivery_id is not None:
                        await self._finish_delivery(
                            session,
                            delivery_id=delivery_id,
                            status=DeliveryStatus.IGNORED,
                            error_code=JOB_EXISTS_REASON,
                            now=now,
                        )
                    return EnqueueResult(
                        outcome=EnqueueOutcome.DEDUPLICATED,
                        job_id=existing.id,
                        job_status=existing.status,
                        available_at=existing.available_at,
                    )
                if delivery_id is not None:
                    await self._finish_delivery(
                        session,
                        delivery_id=delivery_id,
                        status=DeliveryStatus.ACCEPTED,
                        error_code=DAILY_LIMIT_REASON,
                        now=now,
                    )
                return EnqueueResult(
                    outcome=EnqueueOutcome.DAILY_LIMIT,
                    job_id=job_id,
                    job_status=JobStatus.SKIPPED.value,
                    available_at=now,
                )

            available_at = now
            if event_action == EventAction.SYNCHRONIZE:
                available_at = now + timedelta(seconds=self._settings.debounce_seconds)

            job_id = await self._insert_job(
                session,
                key=key,
                repo_full_name=repo,
                pr_number=pr_number,
                head_sha=sha,
                trigger=trigger,
                event_action=event_action,
                delivery_id=delivery_id,
                status=JobStatus.QUEUED,
                available_at=available_at,
                finished_at=None,
                error_code=None,
                purpose=purpose,
            )
            if job_id is None:
                existing = await session.scalar(select(Job).where(Job.dedup_key == key))
                if existing is None:
                    raise RuntimeError("job dedup conflict without an existing job")
                if delivery_id is not None:
                    await self._finish_delivery(
                        session,
                        delivery_id=delivery_id,
                        status=DeliveryStatus.IGNORED,
                        error_code=JOB_EXISTS_REASON,
                        now=now,
                    )
                return EnqueueResult(
                    outcome=EnqueueOutcome.DEDUPLICATED,
                    job_id=existing.id,
                    job_status=existing.status,
                    available_at=existing.available_at,
                )

            if delivery_id is not None:
                await self._finish_delivery(
                    session,
                    delivery_id=delivery_id,
                    status=DeliveryStatus.ACCEPTED,
                    error_code=None,
                    now=now,
                )
            return EnqueueResult(
                outcome=EnqueueOutcome.QUEUED,
                job_id=job_id,
                job_status=JobStatus.QUEUED.value,
                available_at=available_at,
            )

    async def reopen_superseded_current(
        self,
        *,
        repo_full_name: str,
        pr_number: int,
        head_sha: str,
        trigger: Trigger = Trigger.POLLING,
        purpose: Purpose = Purpose.REVIEW,
    ) -> EnqueueResult:
        """Reopen only an existing superseded job for the current head SHA.

        This is the polling recovery path (Q-T3-6 / F-6): it never creates a
        job, never supersedes other heads and never touches unrelated jobs. The
        job must already have the exact ``dedup_key`` for the current SHA; its
        trigger/action/delivery are rewritten to the polling recovery (F-9).
        """
        repo = repo_full_name.strip().lower()
        sha = head_sha.strip().lower()
        key = dedup_key(repo, pr_number, sha, purpose)
        now = self.now()

        async with self._session_factory() as session, session.begin():
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"{repo}#{pr_number}"},
            )
            existing = await session.scalar(select(Job).where(Job.dedup_key == key))
            if existing is None or existing.status != JobStatus.SUPERSEDED.value:
                return EnqueueResult(
                    outcome=EnqueueOutcome.DEDUPLICATED,
                    job_id=existing.id if existing is not None else None,
                    job_status=existing.status if existing is not None else None,
                    available_at=existing.available_at if existing is not None else None,
                )

            reopened = await self._reopen_superseded_job(
                session,
                existing,
                repo_full_name=repo,
                pr_number=pr_number,
                now=now,
                trigger=trigger,
                event_action=None,
                delivery_id=None,
            )
            if not reopened:
                return EnqueueResult(
                    outcome=EnqueueOutcome.DEDUPLICATED,
                    job_id=existing.id,
                    job_status=existing.status,
                    available_at=existing.available_at,
                )
            return EnqueueResult(
                outcome=EnqueueOutcome.REOPENED,
                job_id=existing.id,
                job_status=JobStatus.QUEUED.value,
                available_at=now,
            )

    async def delivery_exists(self, delivery_id: str) -> bool:
        """Return whether a delivery id was already recorded."""
        async with self._session_factory() as session:
            found = await session.scalar(
                select(WebhookDelivery.delivery_id)
                .where(WebhookDelivery.delivery_id == delivery_id)
                .limit(1)
            )
            return found is not None

    async def record_delivery(
        self,
        *,
        delivery_id: str,
        event: str,
        action: str | None,
        repo_full_name: str | None,
        pr_number: int | None,
        status: DeliveryStatus,
        error_code: str | None = None,
    ) -> bool:
        """Record an ignored/error delivery; return ``False`` if it exists.

        This is deliberately separate from :meth:`enqueue`: an ignored event
        does not need the queue, so the webhook handler treats audit writes as
        best effort and keeps the spec-mandated 204 response. The boolean lets
        the caller turn a losing race (another request recorded the same id)
        into a duplicate 204 instead of a second 400.
        """
        now = self.now()
        repo = repo_full_name.strip().lower() if repo_full_name is not None else None
        async with self._session_factory() as session, session.begin():
            inserted = await session.scalar(
                pg_insert(WebhookDelivery)
                .values(
                    delivery_id=delivery_id,
                    event=event,
                    action=action,
                    repo_full_name=repo,
                    pr_number=pr_number,
                    status=status.value,
                    received_at=now,
                    processed_at=now,
                    error_code=error_code,
                )
                .on_conflict_do_nothing(index_elements=["delivery_id"])
                .returning(WebhookDelivery.delivery_id)
            )
            return inserted is not None

    async def _claim_delivery(
        self,
        session: AsyncSession,
        *,
        delivery_id: str,
        event: str,
        action: EventAction | None,
        repo_full_name: str,
        pr_number: int,
        now: datetime,
    ) -> bool:
        """Atomically claim a delivery id; ``False`` means it was a replay."""
        inserted = await session.scalar(
            pg_insert(WebhookDelivery)
            .values(
                delivery_id=delivery_id,
                event=event,
                action=action.value if action is not None else None,
                repo_full_name=repo_full_name,
                pr_number=pr_number,
                status=DeliveryStatus.IGNORED.value,
                received_at=now,
                processed_at=None,
                error_code=None,
            )
            .on_conflict_do_nothing(index_elements=["delivery_id"])
            .returning(WebhookDelivery.delivery_id)
        )
        return inserted is not None

    async def _finish_delivery(
        self,
        session: AsyncSession,
        *,
        delivery_id: str,
        status: DeliveryStatus,
        error_code: str | None,
        now: datetime,
    ) -> None:
        await session.execute(
            update(WebhookDelivery)
            .where(WebhookDelivery.delivery_id == delivery_id)
            .values(status=status.value, error_code=error_code, processed_at=now)
        )

    async def _reopen_superseded_job(
        self,
        session: AsyncSession,
        job: Job,
        *,
        repo_full_name: str,
        pr_number: int,
        now: datetime,
        trigger: Trigger = Trigger.POLLING,
        event_action: EventAction | None = None,
        delivery_id: str | None = None,
    ) -> bool:
        """Return a superseded job to ``queued`` when no work/review exists.

        A review for this head SHA is final: never reopen it. An active run is
        owned by its worker/lease: never steal it. The daily cap still applies,
        so an out-of-order recovery cannot start more runs than the normal cap.
        F-9: polling recovery rewrites trigger/action/delivery so the audit shows
        the polling recovery, not the stale webhook that superseded the SHA.
        """
        reviewed_run = await session.scalar(
            select(Run.id)
            .where(
                Run.job_id == job.id,
                Run.review_id.is_not(None),
            )
            .limit(1)
        )
        if reviewed_run is not None:
            return False

        active_run = await session.scalar(
            select(Run.id)
            .where(
                Run.job_id == job.id,
                Run.status.in_(ACTIVE_RUN_STATUSES),
            )
            .limit(1)
        )
        if active_run is not None:
            return False

        if await self._daily_cap_reached(session, repo_full_name, pr_number, now):
            return False

        job.status = JobStatus.QUEUED.value
        job.trigger = trigger.value
        job.event_action = event_action.value if event_action is not None else None
        job.delivery_id = delivery_id
        job.available_at = now
        job.finished_at = None
        job.last_error_code = None
        job.last_error_message = None
        job.dead_letter = False
        job.locked_by = None
        job.locked_at = None
        job.lease_expires_at = None
        job.updated_at = now
        await session.flush()
        return True

    async def _supersede_other_heads(
        self,
        session: AsyncSession,
        *,
        repo_full_name: str,
        pr_number: int,
        current_head_sha: str,
        now: datetime,
    ) -> None:
        await session.execute(
            update(Job)
            .where(
                Job.repo_full_name == repo_full_name,
                Job.pr_number == pr_number,
                Job.purpose == Purpose.REVIEW.value,
                Job.head_sha != current_head_sha,
                Job.status.in_((JobStatus.QUEUED.value, JobStatus.CLAIMED.value)),
            )
            .values(
                status=JobStatus.SUPERSEDED.value,
                finished_at=now,
                updated_at=now,
            )
        )

    async def _daily_cap_reached(
        self,
        session: AsyncSession,
        repo_full_name: str,
        pr_number: int,
        now: datetime,
    ) -> bool:
        window_start = now - DAILY_WINDOW
        count = await session.scalar(
            select(func.count())
            .select_from(Run)
            .where(
                Run.repo_full_name == repo_full_name,
                Run.pr_number == pr_number,
                Run.started_at.is_not(None),
                Run.started_at >= window_start,
            )
        )
        return int(count or 0) >= self._settings.max_runs_per_pr_per_day

    async def _insert_job(
        self,
        session: AsyncSession,
        *,
        key: str,
        repo_full_name: str,
        pr_number: int,
        head_sha: str,
        trigger: Trigger,
        event_action: EventAction | None,
        delivery_id: str | None,
        status: JobStatus,
        available_at: datetime,
        finished_at: datetime | None,
        error_code: str | None,
        purpose: Purpose,
    ) -> UUID | None:
        inserted = await session.scalar(
            pg_insert(Job)
            .values(
                dedup_key=key,
                repo_full_name=repo_full_name,
                pr_number=pr_number,
                head_sha=head_sha,
                purpose=purpose.value,
                trigger=trigger.value,
                event_action=event_action.value if event_action is not None else None,
                delivery_id=delivery_id,
                status=status.value,
                available_at=available_at,
                finished_at=finished_at,
                last_error_code=error_code,
            )
            .on_conflict_do_nothing(index_elements=["dedup_key"])
            .returning(Job.id)
        )
        return inserted
