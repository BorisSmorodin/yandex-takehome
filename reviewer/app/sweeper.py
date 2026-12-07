"""Restart recovery and stale-state sweeper for the worker.

`WORKER_CONCURRENCY` is 1 in the reference deployment, but a crashed worker
must not lose a claimed job. On startup and periodically (D-132) the sweeper:

* returns jobs whose lease expired to ``queued`` (bounded by
  ``MAX_TRANSIENT_RETRIES``) or fails them with ``dead_letter=true``;
* closes runs whose job already reached a terminal state;
* deletes expired ``pr_locks``;
* removes run directories older than 24 hours that are not held by a claimed
  job. Foreign entries under ``RUN_ROOT`` are never touched;
* removes stale B containers labeled ``reviewer-run`` that do not belong to an
  active run (spec §9.3). Container cleanup is opt-in through an injected
  cleaner; without one the sweeper stays a pure state machine.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.checkout import STALE_RUN_DIR_AGE, CheckoutService
from app.config import Settings
from app.docker_client import RunContainerGc
from app.models import Job, JobStatus, PrLock, Run, RunStatus

logger = logging.getLogger(__name__)

MAX_SWEEP_BATCH: Final[int] = 100

ACTIVE_RUN_STATUSES: Final[tuple[str, ...]] = (
    RunStatus.PREPARING.value,
    RunStatus.RUNNING.value,
    RunStatus.VALIDATING.value,
    RunStatus.REPAIRING.value,
    RunStatus.PUBLISHING.value,
)

# D-087: once B has started, an expired lease must not reopen the run or
# retry it. Only a run that never reached B (preparing) may be requeued.
STARTED_RUN_STATUSES: Final[tuple[str, ...]] = (
    RunStatus.RUNNING.value,
    RunStatus.VALIDATING.value,
    RunStatus.REPAIRING.value,
    RunStatus.PUBLISHING.value,
)

TERMINAL_JOB_STATUSES: Final[tuple[str, ...]] = (
    JobStatus.DONE.value,
    JobStatus.FAILED.value,
    JobStatus.SKIPPED.value,
    JobStatus.SUPERSEDED.value,
)

_TERMINAL_RUN_FOR_JOB: Final[dict[str, str]] = {
    JobStatus.DONE.value: RunStatus.PUBLISHED.value,
    JobStatus.FAILED.value: RunStatus.FAILED.value,
    JobStatus.SKIPPED.value: RunStatus.SKIPPED.value,
    JobStatus.SUPERSEDED.value: RunStatus.SUPERSEDED.value,
}

LEASE_EXPIRED_CODE: Final[str] = "worker_lease_expired"
LEASE_EXPIRED_MESSAGE: Final[str] = "worker lease expired before the run finished"
JOB_TERMINAL_CODE: Final[str] = "job_terminal"


@dataclass(frozen=True)
class SweepReport:
    """Counts of state repaired by one sweeper pass."""

    requeued_jobs: int = 0
    failed_jobs: int = 0
    recovered_runs: int = 0
    closed_runs: int = 0
    removed_locks: int = 0
    removed_run_dirs: int = 0
    removed_containers: int = 0


class Sweeper:
    """Recover expired leases and stale filesystem state."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        checkout: CheckoutService,
        *,
        containers: RunContainerGc | None = None,
        clock: Callable[[], datetime] | None = None,
        stale_run_dir_age: timedelta = STALE_RUN_DIR_AGE,
        stale_container_age: timedelta = STALE_RUN_DIR_AGE,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._checkout = checkout
        self._containers = containers
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self._stale_run_dir_age = stale_run_dir_age
        self._stale_container_age = stale_container_age

    def now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("sweeper clock must return timezone-aware datetimes")
        return value

    async def run_once(self) -> SweepReport:
        requeued, failed, recovered_runs = await self._recover_expired_leases()
        closed_runs = await self._close_terminal_job_runs()
        removed_locks = await self._delete_expired_locks()
        active_run_ids = await self._active_run_ids()
        removed_dirs = await self._checkout.cleanup_stale(
            active_run_ids=active_run_ids,
            older_than=self._stale_run_dir_age,
        )
        removed_containers = await self._remove_stale_containers(active_run_ids)
        report = SweepReport(
            requeued_jobs=requeued,
            failed_jobs=failed,
            recovered_runs=recovered_runs,
            closed_runs=closed_runs,
            removed_locks=removed_locks,
            removed_run_dirs=len(removed_dirs),
            removed_containers=removed_containers,
        )
        if any(
            (
                report.requeued_jobs,
                report.failed_jobs,
                report.closed_runs,
                report.removed_locks,
                report.removed_run_dirs,
                report.removed_containers,
            )
        ):
            logger.info(
                "sweeper_completed requeued=%s failed=%s recovered_runs=%s "
                "closed_runs=%s removed_locks=%s removed_dirs=%s removed_containers=%s",
                report.requeued_jobs,
                report.failed_jobs,
                report.recovered_runs,
                report.closed_runs,
                report.removed_locks,
                report.removed_run_dirs,
                report.removed_containers,
            )
        return report

    async def _remove_stale_containers(self, active_run_ids: frozenset[UUID]) -> int:
        """Remove old B containers that no active run owns (spec §9.3, D-132)."""
        if self._containers is None:
            return 0
        try:
            containers = await asyncio.to_thread(self._containers.list_run_containers)
        except Exception as exc:
            logger.warning(
                "sweeper_container_list_failed error_type=%s",
                type(exc).__name__,
            )
            return 0
        threshold = self.now() - self._stale_container_age
        removed = 0
        for container in containers:
            if not container.container_id or container.run_id is None:
                # Foreign or unlabeled container: never touch it.
                continue
            if container.run_id in active_run_ids:
                continue
            if container.created_at is None or container.created_at >= threshold:
                continue
            try:
                deleted = await asyncio.to_thread(
                    self._containers.remove_container,
                    container.container_id,
                )
            except Exception as exc:
                logger.warning(
                    "sweeper_container_remove_failed run=%s error_type=%s",
                    container.run_id,
                    type(exc).__name__,
                )
                continue
            if deleted:
                removed += 1
                logger.info(
                    "sweeper_container_removed run=%s container=%s running=%s",
                    container.run_id,
                    container.container_id,
                    container.running,
                )
        return removed

    async def _recover_expired_leases(self) -> tuple[int, int, int]:
        now = self.now()
        requeued = 0
        failed = 0
        recovered_runs = 0
        async with self._session_factory() as session, session.begin():
            jobs = (
                await session.scalars(
                    select(Job)
                    .where(
                        Job.status == JobStatus.CLAIMED.value,
                        Job.lease_expires_at.is_not(None),
                        Job.lease_expires_at < now,
                    )
                    .order_by(Job.lease_expires_at)
                    .limit(MAX_SWEEP_BATCH)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for job in jobs:
                # Lock order: jobs -> runs -> pr_locks.
                run = await session.scalar(
                    select(Run).where(Run.job_id == job.id).with_for_update()
                )
                if run is not None:
                    await session.execute(delete(PrLock).where(PrLock.run_id == run.id))
                    recovered_runs += 1

                job.locked_by = None
                job.locked_at = None
                job.lease_expires_at = None
                job.updated_at = now
                job.last_error_code = LEASE_EXPIRED_CODE
                job.last_error_message = LEASE_EXPIRED_MESSAGE

                if run is not None and run.status in STARTED_RUN_STATUSES:
                    # B already started: no terminal->active, no second B run.
                    job.status = JobStatus.FAILED.value
                    job.dead_letter = True
                    job.finished_at = now
                    run.status = RunStatus.FAILED.value
                    run.error_code = LEASE_EXPIRED_CODE
                    run.error_message = LEASE_EXPIRED_MESSAGE
                    run.finished_at = now
                    run.updated_at = now
                    failed += 1
                    continue

                if run is not None and run.status != RunStatus.PREPARING.value:
                    # A terminal/inconsistent run cannot be reopened (runs.job_id
                    # is unique); fail closed instead of retrying.
                    job.status = JobStatus.FAILED.value
                    job.dead_letter = True
                    job.finished_at = now
                    failed += 1
                    continue

                if job.transient_attempts >= self._settings.max_transient_retries:
                    job.status = JobStatus.FAILED.value
                    job.dead_letter = True
                    job.finished_at = now
                    if run is not None:
                        run.status = RunStatus.FAILED.value
                        run.error_code = LEASE_EXPIRED_CODE
                        run.error_message = LEASE_EXPIRED_MESSAGE
                        run.finished_at = now
                        run.updated_at = now
                    failed += 1
                else:
                    job.status = JobStatus.QUEUED.value
                    job.available_at = now
                    job.transient_attempts += 1
                    if run is not None:
                        # Only a preparing run may be reopened; it never
                        # reached B, so no second B execution is implied.
                        run.status = RunStatus.PREPARING.value
                        run.error_code = LEASE_EXPIRED_CODE
                        run.error_message = LEASE_EXPIRED_MESSAGE
                        run.finished_at = None
                        run.updated_at = now
                    requeued += 1
        return requeued, failed, recovered_runs

    async def _close_terminal_job_runs(self) -> int:
        now = self.now()
        closed = 0
        async with self._session_factory() as session, session.begin():
            # Lock order: jobs -> runs -> pr_locks.
            jobs = (
                await session.scalars(
                    select(Job)
                    .where(Job.status.in_(TERMINAL_JOB_STATUSES))
                    .order_by(Job.updated_at)
                    .limit(MAX_SWEEP_BATCH)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for job in jobs:
                run = await session.scalar(
                    select(Run)
                    .where(
                        Run.job_id == job.id,
                        Run.status.in_(ACTIVE_RUN_STATUSES),
                    )
                    .with_for_update()
                )
                if run is None:
                    continue
                target = _TERMINAL_RUN_FOR_JOB.get(job.status)
                if target is None:
                    continue
                run.status = target
                run.finished_at = run.finished_at or now
                run.error_code = run.error_code or JOB_TERMINAL_CODE
                run.updated_at = now
                await session.execute(delete(PrLock).where(PrLock.run_id == run.id))
                closed += 1
        return closed

    async def _delete_expired_locks(self) -> int:
        now = self.now()
        async with self._session_factory() as session, session.begin():
            live_run_ids = (
                select(Run.id)
                .join(Job, Run.job_id == Job.id)
                .where(
                    Job.status == JobStatus.CLAIMED.value,
                    Job.lease_expires_at.is_not(None),
                    Job.lease_expires_at >= now,
                )
            )
            removed = (
                await session.scalars(
                    delete(PrLock)
                    .where(
                        PrLock.lease_expires_at < now,
                        PrLock.run_id.not_in(live_run_ids),
                    )
                    .returning(PrLock.run_id)
                )
            ).all()
        return len(removed)

    async def _active_run_ids(self) -> frozenset[UUID]:
        async with self._session_factory() as session:
            statement = (
                select(Run.id)
                .join(Job, Run.job_id == Job.id)
                .where(
                    Run.status.in_(ACTIVE_RUN_STATUSES),
                    Job.status == JobStatus.CLAIMED.value,
                )
            )
            return frozenset((await session.scalars(statement)).all())


__all__ = [
    "ACTIVE_RUN_STATUSES",
    "MAX_SWEEP_BATCH",
    "STARTED_RUN_STATUSES",
    "TERMINAL_JOB_STATUSES",
    "SweepReport",
    "Sweeper",
]
