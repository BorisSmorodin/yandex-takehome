"""Durable worker loop: claim, lease/heartbeat, per-PR lock and preparation.

Implements the worker half of ``docs/04-spec/spec.md`` §4.3, §9 and §10.4:

* claim exactly one ``queued`` job with ``FOR UPDATE SKIP LOCKED``;
* hold a 900 s lease extended by a 30 s heartbeat;
* serialize runs per PR through ``pr_locks``; a busy lock requeues the job for
  ``now + 30 s``;
* re-check allowlist, PR state and head SHA before checkout;
* prepare a per-run checkout and the spec §5.8 input files;
* mark the checkout/input directories read-only;
* fail closed when the executor is missing (T-9 wires the full pipeline);
* clean the run directory and the PR lock on every terminal or requeued path.

T-9 wires the ``ReviewExecutor`` (runner -> validation -> repair -> publisher)
behind the ``RunExecutor`` protocol. The worker itself only owns the queue,
checkout and persistence.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import random
import signal
import socket
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from http.server import ThreadingHTTPServer
from typing import Final, Protocol
from uuid import UUID, uuid4

from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.checkout import (
    CheckoutAuthError,
    CheckoutDirtyError,
    CheckoutError,
    CheckoutManager,
    CheckoutService,
    CheckoutShaNotFoundError,
    CheckoutSupersededError,
    CheckoutTimeoutError,
    RunPaths,
    sanitize_message,
)
from app.config import Settings, load_settings
from app.db import create_engine, create_session_factory
from app.docker_client import DockerClientError, DockerSdkClient, RunContainerRef
from app.github import (
    GitHubAuthError,
    GitHubClient,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubResponseError,
    GitHubTransientError,
    PullRequestInfo,
    PullRequestProvider,
    ReviewComment,
)
from app.inputs import build_comments_payload, build_pr_payload, build_task_payload
from app.metrics import inc_counter, observe_histogram
from app.migrations import current_revision, head_revision
from app.models import IncompleteReason, Job, JobStatus, PrLock, Run, RunStatus
from app.observability import configure_logging, log_event, sanitize_error_message
from app.publisher import Publisher
from app.runner import OpenCodeRunner
from app.sweeper import Sweeper
from app.webhook_payload import repo_in_allowlist

logger = logging.getLogger(__name__)

WORKER_IDLE_SLEEP_SECONDS: Final[float] = 5.0
PR_LOCK_RETRY_SECONDS: Final[float] = 30.0
TRANSIENT_BACKOFF_SECONDS: Final[tuple[float, ...]] = (30.0, 120.0)
MIN_FREE_DISK_BYTES: Final[int] = 1024 * 1024 * 1024
RUNNER_NOT_CONFIGURED_CODE: Final[str] = "runner_not_configured"

TERMINAL_JOB_STATUSES: Final[frozenset[str]] = frozenset(
    {
        JobStatus.DONE.value,
        JobStatus.FAILED.value,
        JobStatus.SKIPPED.value,
        JobStatus.SUPERSEDED.value,
    }
)

# Statuses the executor may report back to (spec §2.2, D-136). A terminal run
# is never downgraded to an intermediate stage.
_STAGEABLE_RUN_STATUSES: Final[frozenset[str]] = frozenset(
    {
        RunStatus.RUNNING.value,
        RunStatus.VALIDATING.value,
        RunStatus.REPAIRING.value,
        RunStatus.PUBLISHING.value,
    }
)

_ACTIVE_RUN_TO_STATUS: Final[dict[str, str]] = {
    JobStatus.DONE.value: RunStatus.PUBLISHED.value,
    JobStatus.FAILED.value: RunStatus.FAILED.value,
    JobStatus.SKIPPED.value: RunStatus.SKIPPED.value,
    JobStatus.SUPERSEDED.value: RunStatus.SUPERSEDED.value,
}


class WorkerOutcome(StrEnum):
    IDLE = "idle"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    SUPERSEDED = "superseded"
    REQUEUED = "requeued"
    PR_LOCKED = "pr_locked"


@dataclass(frozen=True)
class WorkerResult:
    outcome: WorkerOutcome
    job_id: UUID | None = None
    run_id: UUID | None = None
    reason: str | None = None


class ExecutionStatus(StrEnum):
    PUBLISHED = "published"
    SKIPPED = "skipped"
    SUPERSEDED = "superseded"
    FAILED = "failed"
    RETRY = "retry"


class RunStage(StrEnum):
    """Intermediate run stages reported by the executor (spec §2.2, D-136)."""

    RUNNING = "running"
    VALIDATING = "validating"
    REPAIRING = "repairing"
    PUBLISHING = "publishing"


@dataclass(frozen=True)
class ExecutionResult:
    """Outcome of the B/validation/publication stage (T-6…T-9)."""

    status: ExecutionStatus
    reason: str | None = None
    error_message: str | None = None
    dead_letter: bool = True
    opencode_session_id: str | None = None
    opencode_exit_code: int | None = None
    tokens_input: int | None = None
    tokens_output: int | None = None
    opencode_ms: int | None = None
    review_complete: bool | None = None
    incomplete_reason: str | None = None
    suspected_injection: bool | None = None
    review_id: int | None = None
    review_url: str | None = None
    published_at: datetime | None = None
    validation_ms: int | None = None
    publication_ms: int | None = None
    wall_time_ms: int | None = None
    # Docker-reported resource totals (spec §12.1); ``None`` when unavailable.
    cpu_ms: int | None = None
    peak_memory_mb: int | None = None
    repair_attempted: bool = False
    retry_after_seconds: float | None = None
    artifact_path: str | None = None
    # Number of actual publisher calls for this run (spec §12.1, D-134).
    publication_attempts: int = 0


@dataclass(frozen=True)
class RunContext:
    """Everything the B runner/validator/publisher need; contains no secrets."""

    run_id: UUID
    job_id: UUID
    repo_full_name: str
    pr_number: int
    head_sha: str
    base_ref: str | None
    base_sha: str | None
    paths: RunPaths
    dry_run: bool
    # Absolute UTC deadline: claim + RUN_TIMEOUT_SECONDS (T-9).
    deadline: datetime | None = None
    # run.started_at, used by the publisher check-then-create lookback.
    started_at: datetime | None = None
    # Number of repairs already performed for this job (jobs.repair_attempts).
    repair_attempts: int = 0
    # Number of transient retries already consumed by B/checkout.
    transient_attempts: int = 0
    # Persisted review id from an earlier attempt, if any.
    review_id: int | None = None
    # Optional stage callback used by the worker to persist spec §2.2 statuses.
    stage_reporter: Callable[[RunStage], Awaitable[None]] | None = None
    # Job trigger (webhook/polling/dry_run) for the spec §12.1 log field.
    trigger: str = "webhook"
    # Time from "job available" to "claimed", and preparation (checkout+input)
    # duration. Both are log-only fields (D-134): no new DB columns.
    queue_wait_ms: int | None = None
    checkout_ms: int | None = None
    # Resolved review language from ``task.json`` (D-130). Used only by the
    # deterministic partial review C publishes when the diff is too large.
    review_language: str = "en"
    # AC-12: a documented ``incomplete_reason`` set when B must not run and C
    # publishes a deterministic partial review instead (e.g. ``diff_too_large``).
    partial_review_reason: str | None = None


class RunExecutor(Protocol):
    """Handoff point implemented by T-6/T-8."""

    async def execute(self, context: RunContext) -> ExecutionResult: ...


class SweeperRunner(Protocol):
    """Periodic and startup sweeper contract used by the worker (D-132)."""

    async def run_once(self) -> object: ...


@dataclass(frozen=True)
class _ClaimedJob:
    id: UUID
    repo_full_name: str
    pr_number: int
    head_sha: str
    transient_attempts: int
    repair_attempts: int
    claimed_at: datetime
    # Queue timestamp used for ``queue_wait_ms`` (spec §12.1): the moment the
    # job became available (created_at plus any debounce).
    available_at: datetime | None = None
    trigger: str = "webhook"
    queue_wait_ms: int | None = None


@dataclass(frozen=True)
class _LockOutcome:
    run_id: UUID | None
    busy: bool
    lost: bool = False
    current_status: str | None = None
    review_id: int | None = None


class Worker:
    """One worker process; safe to run with several instances per PR lock."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        github: PullRequestProvider,
        checkout: CheckoutService,
        sweeper: SweeperRunner | None = None,
        executor: RunExecutor | None = None,
        worker_id: str | None = None,
        clock: Callable[[], datetime] | None = None,
        free_space_provider: Callable[[], int | None] | None = None,
        sweep_sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._github = github
        self._checkout = checkout
        self._sweeper = sweeper
        self._executor = executor
        self._worker_id = worker_id if worker_id is not None else self._default_worker_id()
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self._free_space_provider = (
            free_space_provider if free_space_provider is not None else checkout.free_bytes
        )
        # Injectable only so the periodic sweeper loop is testable without
        # waiting for the real interval (D-132).
        self._sweep_sleep: Callable[[float], Awaitable[None]] = (
            sweep_sleep if sweep_sleep is not None else asyncio.sleep
        )
        self._stop_requested = False

    @staticmethod
    def _default_worker_id() -> str:
        host = (socket.gethostname().split(".")[0] or "worker")[:64]
        return f"{host}:{os.getpid()}:{uuid4().hex[:8]}"

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("worker clock must return timezone-aware datetimes")
        return value

    def request_stop(self) -> None:
        self._stop_requested = True

    async def run_forever(self) -> None:
        """Run startup recovery, a periodic sweeper and the claim loop."""
        if self._sweeper is not None:
            try:
                await self._sweeper.run_once()
            except Exception as exc:  # startup recovery must not crash the loop
                logger.error("sweeper_startup_failed error_type=%s", type(exc).__name__)
        sweep_task: asyncio.Task[None] | None = None
        if self._sweeper is not None:
            sweep_task = asyncio.create_task(
                self._sweeper_loop(),
                name="reviewer-sweeper",
            )
        try:
            while not self._stop_requested:
                result = await self.process_next()
                if result.outcome == WorkerOutcome.IDLE:
                    await asyncio.sleep(WORKER_IDLE_SLEEP_SECONDS)
        finally:
            if sweep_task is not None:
                sweep_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sweep_task

    async def _sweeper_loop(self) -> None:
        """Periodic recovery/GC; never blocks the claim loop (D-132)."""
        sweeper = self._sweeper
        if sweeper is None:
            return
        interval = float(self._settings.sweeper_interval_seconds)
        while True:
            await self._sweep_sleep(interval)
            if self._stop_requested:
                return
            try:
                await sweeper.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("worker_sweeper_failed error_type=%s", type(exc).__name__)

    async def process_next(self) -> WorkerResult:
        """Claim and process at most one job."""
        if self._stop_requested:
            return WorkerResult(WorkerOutcome.IDLE, reason="stopped")
        if not self._settings.processing_enabled:
            return WorkerResult(WorkerOutcome.IDLE, reason="processing_disabled")

        free_bytes = self._free_space_provider()
        if free_bytes is None or free_bytes < MIN_FREE_DISK_BYTES:
            logger.warning("worker_disk_low free_bytes=%s", free_bytes)
            return WorkerResult(WorkerOutcome.IDLE, reason="disk_low")

        job = await self._claim_job()
        if job is None:
            return WorkerResult(WorkerOutcome.IDLE)
        return await self._process_claimed(job)

    async def _claim_job(self) -> _ClaimedJob | None:
        now = self.now()
        async with self._session_factory() as session, session.begin():
            job = await session.scalar(
                select(Job)
                .where(
                    Job.status == JobStatus.QUEUED.value,
                    Job.available_at <= now,
                )
                .order_by(Job.available_at, Job.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if job is None:
                return None
            job.status = JobStatus.CLAIMED.value
            job.locked_by = self._worker_id
            job.locked_at = now
            job.lease_expires_at = now + timedelta(seconds=self._settings.lease_seconds)
            job.updated_at = now
            await session.flush()
            claimed = _ClaimedJob(
                id=job.id,
                repo_full_name=job.repo_full_name,
                pr_number=job.pr_number,
                head_sha=job.head_sha,
                transient_attempts=job.transient_attempts,
                repair_attempts=job.repair_attempts,
                claimed_at=now,
                available_at=job.available_at,
                trigger=job.trigger,
                queue_wait_ms=(
                    max(int((now - job.available_at).total_seconds() * 1000), 0)
                    if job.available_at is not None
                    else None
                ),
            )
        queue_wait_ms = claimed.queue_wait_ms
        if queue_wait_ms is not None:
            observe_histogram("queue_wait_seconds", queue_wait_ms / 1000.0)
        log_event(
            logger,
            logging.INFO,
            None,
            "worker_claimed job=%s repo=%s pr=%s head_sha=%s attempt=%s worker=%s",
            claimed.id,
            claimed.repo_full_name,
            claimed.pr_number,
            claimed.head_sha,
            claimed.transient_attempts,
            self._worker_id,
            job_id=claimed.id,
            repo=claimed.repo_full_name,
            pr_number=claimed.pr_number,
            head_sha=claimed.head_sha,
            attempt=claimed.transient_attempts + 1,
            worker=self._worker_id,
            queue_wait_ms=queue_wait_ms,
            status="claimed",
            trigger=claimed.trigger,
        )
        return claimed

    def _lost_outcome(self, job_id: UUID, status: str | None) -> WorkerResult:
        """Return a safe result without touching run/lock/checkout state."""
        try:
            parsed = JobStatus(status) if status is not None else None
        except ValueError:
            parsed = None
        outcome = (
            self._outcome_for(parsed)
            if parsed is not None and parsed.value in TERMINAL_JOB_STATUSES
            else WorkerOutcome.REQUEUED
        )
        return WorkerResult(
            outcome=outcome,
            job_id=job_id,
            reason="job_not_owned",
        )

    async def _owned_job_for_update(
        self,
        session: AsyncSession,
        job_id: UUID,
    ) -> Job | None:
        """Lock a job and return it only when this worker still owns it."""
        job_row = await session.get(Job, job_id, with_for_update=True)
        if job_row is None:
            return None
        if job_row.status != JobStatus.CLAIMED.value:
            return None
        if job_row.locked_by is None or job_row.locked_by != self._worker_id:
            return None
        return job_row

    async def _run_for_job_for_update(
        self,
        session: AsyncSession,
        job_id: UUID,
        run_id: UUID | None,
    ) -> Run | None:
        """Lock a run after its job; reject a run that belongs to another job."""
        if run_id is None:
            result = await session.scalars(
                select(Run).where(Run.job_id == job_id).with_for_update()
            )
            return result.first()
        run = await session.get(Run, run_id, with_for_update=True)
        if run is None or run.job_id != job_id:
            return None
        return run

    async def _process_claimed(self, job: _ClaimedJob) -> WorkerResult:
        heartbeat = asyncio.create_task(
            self._heartbeat_loop(job.id),
            name=f"reviewer-heartbeat-{job.id}",
        )
        try:
            return await self._process(job)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat

    async def _process(self, job: _ClaimedJob) -> WorkerResult:
        run_id: UUID | None = None
        try:
            if not repo_in_allowlist(job.repo_full_name, self._settings.allowlist_repos):
                return await self._finish_without_run(
                    job,
                    JobStatus.SKIPPED,
                    "repo_not_allowlisted",
                )

            pr = await self._github.get_pull_request(job.repo_full_name, job.pr_number)
            if pr.head_sha != job.head_sha:
                return await self._finish_without_run(
                    job,
                    JobStatus.SUPERSEDED,
                    "head_sha_changed",
                )
            skip_reason = self._pr_skip_reason(pr)
            if skip_reason is not None:
                return await self._finish_without_run(job, JobStatus.SKIPPED, skip_reason)

            lock = await self._acquire_lock_and_run(job)
            if lock.lost:
                return self._lost_outcome(job.id, lock.current_status)
            if lock.busy:
                logger.info(
                    "worker_pr_locked job=%s repo=%s pr=%s",
                    job.id,
                    job.repo_full_name,
                    job.pr_number,
                )
                return WorkerResult(WorkerOutcome.PR_LOCKED, job_id=job.id, reason="pr_busy")
            run_id = lock.run_id
            if run_id is None:
                raise RuntimeError("PR lock acquired without a run")
            return await self._prepare_and_execute(job, run_id, pr, lock.review_id)

        except (GitHubRateLimitError, GitHubTransientError) as exc:
            retry_after = exc.retry_after_seconds if isinstance(exc, GitHubRateLimitError) else None
            return await self._requeue(
                job,
                run_id,
                exc.code,
                retry_after_seconds=retry_after,
            )
        except GitHubAuthError:
            return await self._fail(job, run_id, "auth_failed")
        except GitHubNotFoundError:
            return await self._finish(job, run_id, JobStatus.SKIPPED, "pr_not_found")
        except GitHubResponseError as exc:
            return await self._fail(job, run_id, exc.code)
        except CheckoutAuthError:
            return await self._fail(job, run_id, "auth_failed")
        except (CheckoutShaNotFoundError, CheckoutSupersededError) as exc:
            return await self._finish(
                job,
                run_id,
                JobStatus.SUPERSEDED,
                exc.code,
            )
        except CheckoutDirtyError:
            logger.error(
                "worker_checkout_modified job=%s run=%s repo=%s pr=%s",
                job.id,
                run_id,
                job.repo_full_name,
                job.pr_number,
            )
            return await self._fail(job, run_id, "checkout_modified")
        except (CheckoutTimeoutError, CheckoutError) as exc:
            return await self._requeue(job, run_id, exc.code)
        except asyncio.CancelledError:
            await self._release_on_cancel(job, run_id)
            raise
        except Exception as exc:
            logger.error(
                "worker_unhandled_error job=%s run=%s error_type=%s",
                job.id,
                run_id,
                type(exc).__name__,
            )
            return await self._fail(job, run_id, "internal_error")

    async def _job_is_owned(self, job_id: UUID) -> bool:
        async with self._session_factory() as session:
            job = await session.scalar(select(Job).where(Job.id == job_id))
        return (
            job is not None
            and job.status == JobStatus.CLAIMED.value
            and job.locked_by == self._worker_id
        )

    async def _prepare_and_execute(
        self,
        job: _ClaimedJob,
        run_id: UUID,
        pr: PullRequestInfo,
        review_id: int | None = None,
    ) -> WorkerResult:
        started = time.monotonic()
        paths = await self._checkout.prepare(
            run_id=run_id,
            repo_full_name=job.repo_full_name,
            head_sha=job.head_sha,
        )
        # AC-12: a diff over the GitHub size cap must not fail the run. B is
        # skipped and the executor publishes a deterministic partial review.
        partial_reason: str | None = None
        diff = b""
        comments: list[ReviewComment] = []
        try:
            diff = await self._github.get_pull_request_diff(job.repo_full_name, job.pr_number)
        except GitHubResponseError as exc:
            if exc.code != IncompleteReason.DIFF_TOO_LARGE.value:
                raise
            if self._settings.dry_run:
                # Dry-run builds its diff locally and never publishes; a size
                # cap cannot produce a review there, so fail closed instead of
                # pretending a review happened.
                raise
            partial_reason = exc.code
            log_event(
                logger,
                logging.WARNING,
                None,
                "worker_diff_too_large job=%s run=%s repo=%s pr=%s",
                job.id,
                run_id,
                job.repo_full_name,
                job.pr_number,
                job_id=job.id,
                run_id=run_id,
                repo=job.repo_full_name,
                pr_number=job.pr_number,
                head_sha=job.head_sha,
                status="preparing",
                reason=exc.code,
            )
        if partial_reason is None:
            comments = await self._github.list_review_comments(
                job.repo_full_name,
                job.pr_number,
            )
        pr_payload = build_pr_payload(pr)
        task_payload = build_task_payload(
            self._settings,
            run_id=run_id,
            repo_full_name=job.repo_full_name,
            pr_number=job.pr_number,
            head_sha=job.head_sha,
            dry_run=self._settings.dry_run,
            pr_payload=pr_payload,
        )
        await self._checkout.write_inputs(
            run_id,
            task=task_payload,
            pr=pr_payload,
            diff=diff,
            comments=build_comments_payload(comments),
        )
        await self._checkout.lock_down(run_id)
        checkout_ms = int((time.monotonic() - started) * 1000)
        status = await self._checkout.status_porcelain(run_id)
        if status:
            raise CheckoutDirtyError("checkout changed during input preparation")
        if not await self._record_checkout_duration(job.id, run_id, checkout_ms):
            return await self._finish(job, run_id, JobStatus.SUPERSEDED, "job_not_owned")
        log_event(
            logger,
            logging.INFO,
            None,
            "worker_prepared job=%s run=%s repo=%s pr=%s checkout_ms=%s",
            job.id,
            run_id,
            job.repo_full_name,
            job.pr_number,
            checkout_ms,
            job_id=job.id,
            run_id=run_id,
            repo=job.repo_full_name,
            pr_number=job.pr_number,
            head_sha=job.head_sha,
            stage="prepared",
            status="preparing",
            checkout_ms=checkout_ms,
        )

        context = RunContext(
            run_id=run_id,
            job_id=job.id,
            repo_full_name=job.repo_full_name,
            pr_number=job.pr_number,
            head_sha=job.head_sha,
            base_ref=pr.base_ref,
            base_sha=pr.base_sha,
            paths=paths,
            dry_run=self._settings.dry_run,
            deadline=job.claimed_at + timedelta(seconds=self._settings.run_timeout_seconds),
            started_at=None,
            repair_attempts=job.repair_attempts,
            transient_attempts=job.transient_attempts,
            review_id=review_id,
            trigger=job.trigger,
            queue_wait_ms=job.queue_wait_ms,
            checkout_ms=checkout_ms,
            review_language=_task_review_language(task_payload),
            partial_review_reason=partial_reason,
            stage_reporter=None
            if self._settings.dry_run
            else functools.partial(self._report_stage, job.id, run_id),
        )

        if not await self._job_is_owned(job.id):
            # T-3 superseded the job (new head SHA) while we were preparing.
            # Do not start B and do not publish the stale SHA.
            return await self._finish(job, run_id, JobStatus.SUPERSEDED, "job_superseded")

        if self._executor is None:
            logger.error(
                "worker_runner_not_configured job=%s run=%s: T-9 must wire the executor",
                job.id,
                run_id,
            )
            return await self._fail(
                job,
                run_id,
                RUNNER_NOT_CONFIGURED_CODE,
                dead_letter=True,
            )

        started_at = (
            await self._set_run_running(job.id, run_id)
            if partial_reason is None
            else await self._begin_publication_only(job.id, run_id)
        )
        if started_at is None:
            return await self._finish(job, run_id, JobStatus.SUPERSEDED, "job_not_owned")
        context = replace(context, started_at=started_at)
        executor_started = time.monotonic()
        try:
            result = await self._executor.execute(context)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "worker_executor_failed job=%s run=%s error_type=%s",
                job.id,
                run_id,
                type(exc).__name__,
            )
            return await self._fail(job, run_id, "runner_error", dead_letter=True)
        executor_ms = int((time.monotonic() - executor_started) * 1000)

        status = await self._checkout.status_porcelain(run_id)
        if status:
            logger.error(
                "worker_checkout_modified_after_runner run=%s repo=%s pr=%s",
                run_id,
                job.repo_full_name,
                job.pr_number,
            )
            return await self._fail(job, run_id, "checkout_modified", dead_letter=True)

        if not await self._job_is_owned(job.id):
            # A newer head SHA superseded this job while B was running; never
            # publish the stale SHA. The executor must also check this before
            # its GitHub write (T-8).
            return await self._finish(job, run_id, JobStatus.SUPERSEDED, "job_superseded")

        return await self._apply_execution_result(job, run_id, result, executor_ms)

    def _pr_skip_reason(self, pr: PullRequestInfo) -> str | None:
        if pr.state != "open":
            return "pr_not_open"
        if pr.merged:
            return "pr_merged"
        if pr.draft:
            return "pr_draft"
        return None

    async def _acquire_lock_and_run(self, job: _ClaimedJob) -> _LockOutcome:
        now = self.now()
        async with self._session_factory() as session, session.begin():
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"{job.repo_full_name}#{job.pr_number}"},
            )
            # Lock order: jobs -> runs -> pr_locks (same as the sweeper).
            job_row = await self._owned_job_for_update(session, job.id)
            if job_row is None:
                current = await session.scalar(select(Job.status).where(Job.id == job.id))
                return _LockOutcome(
                    run_id=None,
                    busy=False,
                    lost=True,
                    current_status=current,
                )

            # Same-PR enqueues/workers are serialized by the advisory lock, so
            # the lock row can be inspected without taking a row lock before
            # the run row.
            existing = await session.scalar(
                select(PrLock).where(
                    PrLock.repo_full_name == job.repo_full_name,
                    PrLock.pr_number == job.pr_number,
                )
            )
            if existing is not None and existing.lease_expires_at > now:
                job_row.status = JobStatus.QUEUED.value
                job_row.available_at = now + timedelta(seconds=PR_LOCK_RETRY_SECONDS)
                job_row.locked_by = None
                job_row.locked_at = None
                job_row.lease_expires_at = None
                job_row.updated_at = now
                return _LockOutcome(run_id=None, busy=True)

            run = await session.scalar(select(Run).where(Run.job_id == job.id).with_for_update())
            if existing is not None:
                await session.delete(existing)
                await session.flush()
            if run is None:
                run = Run(
                    job_id=job.id,
                    repo_full_name=job.repo_full_name,
                    pr_number=job.pr_number,
                    head_sha=job.head_sha,
                    status=RunStatus.PREPARING.value,
                    # D-088: runs.started_at marks the B start, not preparation.
                    started_at=None,
                )
                session.add(run)
                await session.flush()
            else:
                run.status = RunStatus.PREPARING.value
                run.error_code = None
                run.error_message = None
                run.finished_at = None
                run.updated_at = now
            session.add(
                PrLock(
                    repo_full_name=job.repo_full_name,
                    pr_number=job.pr_number,
                    run_id=run.id,
                    locked_at=now,
                    lease_expires_at=now + timedelta(seconds=self._settings.lease_seconds),
                )
            )
            await session.flush()
            run_id = run.id
            review_id = run.review_id
        return _LockOutcome(run_id=run_id, busy=False, review_id=review_id)

    async def _heartbeat_loop(self, job_id: UUID) -> None:
        interval = float(self._settings.heartbeat_seconds)
        while True:
            await asyncio.sleep(interval)
            try:
                await self._extend_lease(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "worker_heartbeat_failed job=%s error_type=%s",
                    job_id,
                    type(exc).__name__,
                )

    async def _extend_lease(self, job_id: UUID) -> None:
        now = self.now()
        lease_until = now + timedelta(seconds=self._settings.lease_seconds)
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.locked_by == self._worker_id,
                    Job.status == JobStatus.CLAIMED.value,
                )
                .values(lease_expires_at=lease_until, updated_at=now)
            )
            run_ids = select(Run.id).where(Run.job_id == job_id)
            await session.execute(
                update(PrLock)
                .where(PrLock.run_id.in_(run_ids))
                .values(lease_expires_at=lease_until)
            )

    async def _set_run_running(self, job_id: UUID, run_id: UUID) -> datetime | None:
        now = self.now()
        async with self._session_factory() as session, session.begin():
            # Lock order: jobs -> runs.
            if await self._owned_job_for_update(session, job_id) is None:
                return None
            run = await self._run_for_job_for_update(session, job_id, run_id)
            if run is None:
                return None
            run.status = RunStatus.RUNNING.value
            if run.started_at is None:
                # D-088: this is the "reached B" marker used by the daily cap.
                run.started_at = now
            started_at = run.started_at
            run.updated_at = now
            return started_at

    async def _begin_publication_only(self, job_id: UUID, run_id: UUID) -> datetime | None:
        """Move a run straight to ``publishing`` without starting B (AC-12).

        Used when the diff is over the analysis cap: C publishes a partial
        review, so the run never reaches ``running``. ``runs.started_at`` stays
        ``NULL`` on purpose — spec §4.7 counts only runs that started B toward
        the daily cap (D-088).

        Returns ``None`` when this worker no longer owns the job/run.
        """
        now = self.now()
        async with self._session_factory() as session, session.begin():
            if await self._owned_job_for_update(session, job_id) is None:
                return None
            run = await self._run_for_job_for_update(session, job_id, run_id)
            if run is None:
                return None
            run.status = RunStatus.PUBLISHING.value
            run.updated_at = now
        return now

    async def _report_stage(self, job_id: UUID, run_id: UUID, stage: RunStage) -> None:
        """Persist an intermediate run status (spec §2.2, D-136).

        Ownership is checked in the same transaction as the write, with the
        usual lock order jobs -> runs. Losing ownership (job already
        superseded/failed by another worker or the sweeper) is not an error:
        nothing is written and the executor keeps working with its own state.
        """
        try:
            now = self.now()
            async with self._session_factory() as session, session.begin():
                if await self._owned_job_for_update(session, job_id) is None:
                    logger.info(
                        "worker_stage_skipped run=%s stage=%s reason=job_not_owned",
                        run_id,
                        stage.value,
                    )
                    return
                run = await self._run_for_job_for_update(session, job_id, run_id)
                if run is None:
                    logger.info(
                        "worker_stage_skipped run=%s stage=%s reason=run_not_owned",
                        run_id,
                        stage.value,
                    )
                    return
                if run.status not in _STAGEABLE_RUN_STATUSES:
                    # A terminal run is never reopened into an active stage.
                    logger.info(
                        "worker_stage_skipped run=%s stage=%s reason=run_terminal",
                        run_id,
                        stage.value,
                    )
                    return
                run.status = stage.value
                run.updated_at = now
                log_event(
                    logger,
                    logging.INFO,
                    None,
                    "worker_stage run=%s stage=%s",
                    run_id,
                    stage.value,
                    run_id=run_id,
                    job_id=job_id,
                    stage=stage.value,
                    status=stage.value,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Stage reporting is observability, not a correctness gate; a
            # database hiccup must not turn a running executor into a failure.
            logger.warning(
                "worker_stage_failed run=%s stage=%s error_type=%s",
                run_id,
                stage.value,
                type(exc).__name__,
            )

    async def _record_checkout_duration(
        self,
        job_id: UUID,
        run_id: UUID,
        checkout_ms: int,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            if await self._owned_job_for_update(session, job_id) is None:
                return False
            run = await self._run_for_job_for_update(session, job_id, run_id)
            if run is None:
                return False
            run.checkout_ms = checkout_ms
            run.updated_at = self.now()
            return True

    async def _finish_without_run(
        self,
        job: _ClaimedJob,
        status: JobStatus,
        reason: str,
    ) -> WorkerResult:
        return await self._finish(job, None, status, reason)

    async def _finish(
        self,
        job: _ClaimedJob,
        run_id: UUID | None,
        status: JobStatus,
        reason: str,
        *,
        dead_letter: bool = False,
    ) -> WorkerResult:
        now = self.now()
        message = self._sanitize(reason)
        async with self._session_factory() as session, session.begin():
            # Atomic ownership check in the same transaction as every write.
            # Lock order: jobs -> runs -> pr_locks; never the reverse.
            job_row = await self._owned_job_for_update(session, job.id)
            if job_row is None:
                current = await session.scalar(select(Job.status).where(Job.id == job.id))
                return self._lost_outcome(job.id, current)

            run = await self._run_for_job_for_update(session, job.id, run_id)
            effective_run_id = run.id if run is not None else None
            if run is not None:
                run.status = _ACTIVE_RUN_TO_STATUS[status.value]
                run.error_code = reason if status != JobStatus.DONE else None
                run.error_message = message if status != JobStatus.DONE else None
                run.finished_at = now
                run.updated_at = now

            job_row.status = status.value
            job_row.dead_letter = dead_letter
            job_row.last_error_code = reason
            job_row.last_error_message = message
            job_row.finished_at = now
            job_row.locked_by = None
            job_row.locked_at = None
            job_row.lease_expires_at = None
            job_row.updated_at = now

            if effective_run_id is not None:
                await session.execute(delete(PrLock).where(PrLock.run_id == effective_run_id))

        if effective_run_id is not None:
            await self._cleanup(effective_run_id)
        inc_counter("jobs_total", {"status": status.value})
        if effective_run_id is not None:
            inc_counter("runs_total", {"status": _ACTIVE_RUN_TO_STATUS[status.value]})
            observe_histogram(
                "run_duration_seconds",
                max((now - job.claimed_at).total_seconds(), 0.0),
            )
        _log_terminal(
            logger,
            logging.INFO,
            _ACTIVE_RUN_TO_STATUS[status.value],
            "worker_finished job=%s run=%s status=%s reason=%s",
            job.id,
            effective_run_id,
            status.value,
            reason,
            job_id=job.id,
            run_id=effective_run_id,
            repo=job.repo_full_name,
            pr_number=job.pr_number,
            head_sha=job.head_sha,
            reason=reason,
            error_code=None if status == JobStatus.DONE else reason,
            error_message=None
            if status == JobStatus.DONE
            else sanitize_error_message(message, self._secret_values()),
        )
        return WorkerResult(
            outcome=self._outcome_for(status),
            job_id=job.id,
            run_id=effective_run_id,
            reason=reason,
        )

    async def _fail(
        self,
        job: _ClaimedJob,
        run_id: UUID | None,
        code: str,
        *,
        dead_letter: bool = True,
    ) -> WorkerResult:
        return await self._finish(
            job,
            run_id,
            JobStatus.FAILED,
            code,
            dead_letter=dead_letter,
        )

    async def _requeue(
        self,
        job: _ClaimedJob,
        run_id: UUID | None,
        code: str,
        *,
        retry_after_seconds: float | None = None,
        repair_attempted: bool = False,
    ) -> WorkerResult:
        if job.transient_attempts >= self._settings.max_transient_retries:
            return await self._fail(job, run_id, code, dead_letter=True)

        index = min(job.transient_attempts, len(TRANSIENT_BACKOFF_SECONDS) - 1)
        if retry_after_seconds is not None:
            delay = retry_after_seconds
        else:
            base_delay = TRANSIENT_BACKOFF_SECONDS[index]
            jitter = base_delay * 0.1
            delay = base_delay + random.uniform(-jitter, jitter)  # noqa: S311 - retry jitter
        now = self.now()
        message = self._sanitize(code)
        async with self._session_factory() as session, session.begin():
            # Lock order: jobs -> runs -> pr_locks; never the reverse.
            job_row = await self._owned_job_for_update(session, job.id)
            if job_row is None:
                current = await session.scalar(select(Job.status).where(Job.id == job.id))
                return self._lost_outcome(job.id, current)

            run = await self._run_for_job_for_update(session, job.id, run_id)
            if run_id is not None and run is None:
                # The run no longer belongs to this job. Do not touch it, its
                # lock or its directory; the sweeper will repair the job.
                return WorkerResult(
                    outcome=WorkerOutcome.REQUEUED,
                    job_id=job.id,
                    run_id=None,
                    reason="run_not_owned",
                )

            job_row.status = JobStatus.QUEUED.value
            job_row.available_at = now + timedelta(seconds=max(delay, 0.0))
            job_row.transient_attempts = job.transient_attempts + 1
            if repair_attempted:
                job_row.repair_attempts = max(job.repair_attempts, 1)
            job_row.locked_by = None
            job_row.locked_at = None
            job_row.lease_expires_at = None
            job_row.last_error_code = code
            job_row.last_error_message = message
            job_row.updated_at = now
            effective_run_id = run.id if run is not None else None
            if run is not None:
                run.status = RunStatus.PREPARING.value
                run.error_code = code
                run.error_message = message
                run.finished_at = None
                run.updated_at = now
                await session.execute(delete(PrLock).where(PrLock.run_id == run.id))

        # Do not cleanup after the commit: the job is queued and another worker
        # may claim it and reuse the same run (runs.job_id is unique). The next
        # prepare() resets the run directory safely; terminal paths own cleanup.
        inc_counter("retries_total", {"reason": code})
        log_event(
            logger,
            logging.INFO,
            None,
            "worker_requeued job=%s run=%s code=%s delay=%s attempt=%s",
            job.id,
            effective_run_id,
            code,
            delay,
            job.transient_attempts + 1,
            job_id=job.id,
            run_id=effective_run_id,
            repo=job.repo_full_name,
            pr_number=job.pr_number,
            head_sha=job.head_sha,
            status="requeued",
            reason=code,
            attempt=job.transient_attempts + 1,
            error_code=code,
        )
        return WorkerResult(
            outcome=WorkerOutcome.REQUEUED,
            job_id=job.id,
            run_id=effective_run_id,
            reason=code,
        )

    async def _apply_execution_result(
        self,
        job: _ClaimedJob,
        run_id: UUID,
        result: ExecutionResult,
        executor_ms: int,
    ) -> WorkerResult:
        # StrEnum compared by value on purpose: the worker module must stay
        # correct even if a second copy of it exists (T-10, D-112).
        if result.status == ExecutionStatus.RETRY:
            return await self._requeue(
                job,
                run_id,
                result.reason or "runner_retry",
                retry_after_seconds=result.retry_after_seconds,
                repair_attempted=result.repair_attempted,
            )
        status = ExecutionStatus(result.status)
        reason = result.reason or status.value
        if status == ExecutionStatus.PUBLISHED and result.review_id is None:
            # Fail closed: a published run without a review id cannot be
            # audited or checked for duplicates.
            logger.error("worker_published_without_review job=%s run=%s", job.id, run_id)
            status = ExecutionStatus.FAILED
            reason = "review_id_missing"
        elif status != ExecutionStatus.PUBLISHED and result.review_id is not None:
            # Fail loud: a non-published outcome must not carry a review id.
            logger.error(
                "worker_unexpected_review_id job=%s run=%s status=%s",
                job.id,
                run_id,
                status.value,
            )
        job_status = {
            ExecutionStatus.PUBLISHED.value: JobStatus.DONE,
            ExecutionStatus.SKIPPED.value: JobStatus.SKIPPED,
            ExecutionStatus.SUPERSEDED.value: JobStatus.SUPERSEDED,
            ExecutionStatus.FAILED.value: JobStatus.FAILED,
        }[status.value]
        message = self._sanitize(result.error_message or reason)
        if result.artifact_path:
            message = self._sanitize(f"{message} artifact={result.artifact_path}")
        now = self.now()
        async with self._session_factory() as session, session.begin():
            # Atomic ownership check in the same transaction as all writes.
            # Lock order: jobs -> runs -> pr_locks; never the reverse.
            job_row = await self._owned_job_for_update(session, job.id)
            if job_row is None:
                current = await session.scalar(select(Job.status).where(Job.id == job.id))
                return self._lost_outcome(job.id, current)
            run = await self._run_for_job_for_update(session, job.id, run_id)
            if run is None:
                return WorkerResult(
                    outcome=WorkerOutcome.REQUEUED,
                    job_id=job.id,
                    run_id=None,
                    reason="run_not_owned",
                )
            run.status = _ACTIVE_RUN_TO_STATUS[job_status.value]
            run.finished_at = now
            run.updated_at = now
            run.opencode_session_id = result.opencode_session_id
            run.opencode_exit_code = result.opencode_exit_code
            run.tokens_input = result.tokens_input
            run.tokens_output = result.tokens_output
            run.opencode_ms = result.opencode_ms
            run.validation_ms = result.validation_ms
            run.publication_ms = result.publication_ms
            run.wall_time_ms = result.wall_time_ms or executor_ms
            run.cpu_ms = result.cpu_ms
            run.peak_memory_mb = result.peak_memory_mb
            run.review_complete = result.review_complete
            run.incomplete_reason = result.incomplete_reason
            run.suspected_injection = result.suspected_injection
            if status == ExecutionStatus.PUBLISHED:
                run.review_id = result.review_id
                run.review_url = result.review_url
                run.published_at = result.published_at
                run.error_code = None
                run.error_message = None
            else:
                run.review_id = None
                run.review_url = None
                run.published_at = None
                run.error_code = reason
                run.error_message = message

            job_row.status = job_status.value
            job_row.dead_letter = result.dead_letter and job_status == JobStatus.FAILED
            job_row.last_error_code = None if job_status == JobStatus.DONE else reason
            job_row.last_error_message = None if job_status == JobStatus.DONE else message
            if result.repair_attempted:
                job_row.repair_attempts = max(job.repair_attempts, 1)
            job_row.finished_at = now
            job_row.locked_by = None
            job_row.locked_at = None
            job_row.lease_expires_at = None
            job_row.updated_at = now
            await session.execute(delete(PrLock).where(PrLock.run_id == run.id))

        await self._cleanup(run_id)
        run_status = _ACTIVE_RUN_TO_STATUS[job_status.value]
        inc_counter("jobs_total", {"status": job_status.value})
        inc_counter("runs_total", {"status": run_status})
        run_seconds = (result.wall_time_ms or executor_ms) / 1000.0
        observe_histogram("run_duration_seconds", max(run_seconds, 0.0))
        _log_terminal(
            logger,
            logging.INFO,
            run_status,
            "worker_run_finished job=%s run=%s status=%s reason=%s repair=%s "
            "artifact=%s publication_attempts=%s",
            job.id,
            run_id,
            status.value,
            reason,
            result.repair_attempted,
            result.artifact_path is not None,
            result.publication_attempts,
            job_id=job.id,
            run_id=run_id,
            repo=job.repo_full_name,
            pr_number=job.pr_number,
            head_sha=job.head_sha,
            reason=reason,
            error_code=None if job_status == JobStatus.DONE else reason,
            # The persisted message is already ``_sanitize``-d; the helper is a
            # second bound/credential pass so the field can never exceed 500.
            error_message=None
            if job_status == JobStatus.DONE
            else sanitize_error_message(message, self._secret_values()),
            wall_time_ms=result.wall_time_ms or executor_ms,
            queue_wait_ms=job.queue_wait_ms,
            tokens_input=result.tokens_input,
            tokens_output=result.tokens_output,
            opencode_ms=result.opencode_ms,
            validation_ms=result.validation_ms,
            publication_ms=result.publication_ms,
            review_id=result.review_id,
            review_url=result.review_url,
            review_complete=result.review_complete,
            incomplete_reason=result.incomplete_reason,
            suspected_injection=result.suspected_injection,
            publication_attempts=result.publication_attempts,
        )
        return WorkerResult(
            outcome=self._outcome_for(job_status),
            job_id=job.id,
            run_id=run_id,
            reason=reason,
        )

    async def _release_on_cancel(
        self,
        job: _ClaimedJob,
        run_id: UUID | None,
    ) -> None:
        with contextlib.suppress(Exception):
            await self._requeue(
                job,
                run_id,
                "worker_shutdown",
                retry_after_seconds=0.0,
            )

    async def _cleanup(self, run_id: UUID) -> None:
        try:
            await self._checkout.cleanup(run_id)
        except Exception as exc:
            logger.warning(
                "worker_cleanup_failed run=%s error_type=%s",
                run_id,
                type(exc).__name__,
            )

    def _secret_values(self) -> tuple[str, ...]:
        """Configured secrets scrubbed from log/persisted error text.

        Includes the provider key: the worker never logs it either (spec §12.1),
        and an executor error message could echo it indirectly.
        """
        values: list[str] = []
        for secret in (self._settings.github_pat, self._settings.provider_api_key):
            if secret is None:
                continue
            value = secret.get_secret_value()
            if value:
                values.append(value)
        return tuple(values)

    def _sanitize(self, message: str) -> str:
        return sanitize_message(message, secrets=self._secret_values())

    @staticmethod
    def _outcome_for(status: JobStatus) -> WorkerOutcome:
        return {
            JobStatus.DONE: WorkerOutcome.COMPLETED,
            JobStatus.FAILED: WorkerOutcome.FAILED,
            JobStatus.SKIPPED: WorkerOutcome.SKIPPED,
            JobStatus.SUPERSEDED: WorkerOutcome.SUPERSEDED,
        }[status]


def _task_review_language(task_payload: Mapping[str, object]) -> str:
    """Return the resolved review language written to ``task.json`` (D-130)."""
    value = task_payload.get("review_language")
    return value if isinstance(value, str) and value else "en"


def _log_terminal(
    logger: logging.Logger,
    level: int,
    run_status: str,
    message: str,
    *args: object,
    **fields: object,
) -> None:
    """Emit one terminal run event with the canonical spec §12.1 event name.

    ``run_status`` is the persisted ``runs.status`` value; the ``status`` field
    carries the same value so a log-only reconstruction agrees with the DB.
    """
    event = {
        RunStatus.PUBLISHED.value: "published",
        RunStatus.FAILED.value: "failed",
        RunStatus.SKIPPED.value: "skipped",
        RunStatus.SUPERSEDED.value: "superseded",
    }.get(run_status, "failed")
    fields["status"] = run_status
    log_event(logger, level, event, message, *args, **fields)


def _start_metrics_listener(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    loop: asyncio.AbstractEventLoop,
) -> ThreadingHTTPServer | None:
    """Expose this process's metrics; failure only disables the scrape (T-16).

    The listener must never stop the worker: a busy/forbidden port is logged
    once and the claim loop continues.
    """
    from app import metrics_server as server_module

    if settings.metrics_port == 0:
        return None
    provider = server_module.loop_gauge_provider(loop, session_factory, settings.run_root)
    try:
        server: ThreadingHTTPServer = server_module.start_metrics_server(
            settings.metrics_port,
            provider,
        )
    except OSError as exc:
        log_event(
            logger,
            logging.WARNING,
            None,
            "metrics_listener_unavailable port=%s error_type=%s",
            settings.metrics_port,
            type(exc).__name__,
        )
        return None
    return server


async def verify_schema(engine: AsyncEngine) -> None:
    """Fail fast when the worker starts against a database that is not migrated."""
    async with engine.connect() as connection:
        current = await connection.run_sync(current_revision)
    if current != head_revision():
        raise RuntimeError("database schema is not at head; run `alembic upgrade head`")


class _LazySweeperContainerGc:
    """Creates the Docker GC client on first use; ``None`` when unavailable (D-132).

    Worker startup therefore does not depend on the Docker socket: a missing
    daemon only disables container GC and logs once, while claim processing,
    recovery and run-directory cleanup keep working.
    """

    def __init__(self) -> None:
        self._client: DockerSdkClient | None = None
        self._failed = False

    def _get(self) -> DockerSdkClient | None:
        if self._client is not None:
            return self._client
        if self._failed:
            return None
        try:
            self._client = DockerSdkClient()
        except DockerClientError as exc:
            self._failed = True
            logger.warning(
                "worker_container_gc_disabled error_type=%s",
                type(exc).__name__,
            )
            return None
        return self._client

    def list_run_containers(self) -> Sequence[RunContainerRef]:
        client = self._get()
        if client is None:
            return ()
        return client.list_run_containers()

    def remove_container(self, container_id: str) -> bool:
        client = self._get()
        if client is None:
            return False
        return client.remove_container(container_id)

    def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            client.close()


@dataclass(frozen=True)
class _WorkerRuntime:
    """Owned production resources; ``_run_worker`` closes all of them."""

    worker: Worker
    github: GitHubClient
    publisher_github: GitHubClient
    runner: OpenCodeRunner
    sweeper_containers: _LazySweeperContainerGc
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    settings: Settings


def _build_worker(settings: Settings) -> _WorkerRuntime:
    """Construct the production worker, runner, validator and publisher."""
    # Local import: app.executor imports RunContext/ExecutionResult from here.
    from app.executor import ReviewExecutor

    engine = create_engine(settings)
    session_factory = create_session_factory(engine)
    checkout = CheckoutManager(settings)
    github = GitHubClient(settings)
    # Q-T8-7: publication uses its own 60 s per-request budget; read calls keep
    # the checkout budget.
    publisher_github = GitHubClient(
        settings,
        timeout_seconds=float(settings.publication_timeout_seconds),
    )
    publisher = Publisher(settings, publisher_github)
    runner = OpenCodeRunner(settings)
    executor = ReviewExecutor(settings, runner, publisher)
    sweeper_containers = _LazySweeperContainerGc()
    sweeper = Sweeper(
        session_factory,
        settings,
        checkout,
        containers=sweeper_containers,
    )
    worker = Worker(
        session_factory,
        settings,
        github=github,
        checkout=checkout,
        sweeper=sweeper,
        executor=executor,
    )
    return _WorkerRuntime(
        worker=worker,
        github=github,
        publisher_github=publisher_github,
        runner=runner,
        sweeper_containers=sweeper_containers,
        engine=engine,
        session_factory=session_factory,
        settings=settings,
    )


async def _run_worker() -> None:
    settings = load_settings()
    configure_logging("worker", settings.log_format)
    runtime = _build_worker(settings)
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signal_number, runtime.worker.request_stop)
    metrics_server = _start_metrics_listener(
        settings,
        runtime.session_factory,
        loop,
    )
    try:
        await verify_schema(runtime.engine)
        await runtime.worker.run_forever()
    finally:
        if metrics_server is not None:
            metrics_server.shutdown()
        await runtime.runner.aclose()
        await asyncio.to_thread(runtime.sweeper_containers.close)
        await runtime.publisher_github.aclose()
        await runtime.github.aclose()
        await runtime.engine.dispose()


def main() -> None:
    asyncio.run(_run_worker())


if __name__ == "__main__":
    # Running the package module as __main__ creates a second copy of
    # ExecutionStatus/JobStatus (T-10, D-112) and corrupts run persistence.
    raise SystemExit("run `python -m app.worker_entry`, not `python -m app.worker`")
