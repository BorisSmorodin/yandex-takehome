"""Restart recovery, stale-state and retention sweeper for the worker.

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
  cleaner; without one the sweeper stays a pure state machine;
* purges expired state per spec §10.6 / D-069 / D-132: terminal
  ``jobs`` (and their ``runs`` through the FK cascade) older than
  ``DB_RETENTION_DAYS``, ``webhook_deliveries`` older than
  ``DELIVERY_RETENTION_DAYS`` and debug artifacts older than
  ``DEBUG_ARTIFACT_RETENTION_HOURS``. ``poll_cursors`` are kept forever.
  Every delete is bounded by ``PURGE_BATCH`` so one pass never locks a table,
  and the artifact purge is bounded by the same number of directories.

A failing purge stage (database or filesystem) is logged as
``sweeper_purge_failed stage=<name>`` and does not abort the pass: the remaining
stages (including filesystem/container GC) still run, so one transient error
does not stall retention forever.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.checkout import STALE_RUN_DIR_AGE, CheckoutService, remove_tree
from app.config import Settings
from app.docker_client import RunContainerGc
from app.models import Job, JobStatus, PrLock, Run, RunStatus, WebhookDelivery

logger = logging.getLogger(__name__)

MAX_SWEEP_BATCH: Final[int] = 100
# spec §10.6 / D-132: purge runs in bounded batches so a large backlog does not
# hold one long DELETE lock. One sweeper pass removes at most this many rows
# per table and the next periodic pass continues.
PURGE_BATCH: Final[int] = 1000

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
    """Counts of state repaired and purged by one sweeper pass."""

    requeued_jobs: int = 0
    failed_jobs: int = 0
    recovered_runs: int = 0
    closed_runs: int = 0
    removed_locks: int = 0
    removed_run_dirs: int = 0
    removed_containers: int = 0
    purged_jobs: int = 0
    purged_runs: int = 0
    purged_deliveries: int = 0
    purged_artifacts: int = 0


class Sweeper:
    """Recover expired leases, purge expired state and stale filesystem state."""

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
        artifact_root: Path | None = None,
        purge_batch: int = PURGE_BATCH,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._checkout = checkout
        self._containers = containers
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self._stale_run_dir_age = stale_run_dir_age
        self._stale_container_age = stale_container_age
        # Debug artifacts live next to run directories by default
        # (``ReviewExecutor`` writes ``RUN_ROOT/artifacts/<run_id>/``).
        self._artifact_root = (
            artifact_root if artifact_root is not None else settings.run_root / "artifacts"
        )
        self._purge_batch = purge_batch

    def now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("sweeper clock must return timezone-aware datetimes")
        return value

    async def run_once(self) -> SweepReport:
        requeued, failed, recovered_runs = await self._recover_expired_leases()
        closed_runs = await self._close_terminal_job_runs()
        removed_locks = await self._delete_expired_locks()
        # A failing purge stage must not abort the pass (README: "ошибки этапа
        # не ломают остальные этапы"): log the stage and continue, so
        # filesystem/container GC still runs and the next pass retries.
        try:
            purged_jobs, purged_runs = await self._purge_expired_jobs()
        except Exception as exc:
            self._log_purge_failure("jobs", exc)
            purged_jobs = 0
            purged_runs = 0
        try:
            purged_deliveries = await self._purge_expired_deliveries()
        except Exception as exc:
            self._log_purge_failure("deliveries", exc)
            purged_deliveries = 0
        try:
            purged_artifacts = await self._purge_expired_artifacts()
        except Exception as exc:
            self._log_purge_failure("artifacts", exc)
            purged_artifacts = 0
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
            purged_jobs=purged_jobs,
            purged_runs=purged_runs,
            purged_deliveries=purged_deliveries,
            purged_artifacts=purged_artifacts,
        )
        if any(
            (
                report.requeued_jobs,
                report.failed_jobs,
                report.closed_runs,
                report.removed_locks,
                report.removed_run_dirs,
                report.removed_containers,
                report.purged_jobs,
                report.purged_runs,
                report.purged_deliveries,
                report.purged_artifacts,
            )
        ):
            logger.info(
                "sweeper_completed requeued=%s failed=%s recovered_runs=%s "
                "closed_runs=%s removed_locks=%s removed_dirs=%s removed_containers=%s "
                "purged_jobs=%s purged_runs=%s purged_deliveries=%s purged_artifacts=%s",
                report.requeued_jobs,
                report.failed_jobs,
                report.recovered_runs,
                report.closed_runs,
                report.removed_locks,
                report.removed_run_dirs,
                report.removed_containers,
                report.purged_jobs,
                report.purged_runs,
                report.purged_deliveries,
                report.purged_artifacts,
            )
        return report

    @staticmethod
    def _log_purge_failure(stage: str, exc: BaseException) -> None:
        """Record a failed purge stage without leaking details; the pass continues."""
        logger.warning(
            "sweeper_purge_failed stage=%s error_type=%s",
            stage,
            type(exc).__name__,
        )

    async def _purge_expired_jobs(self) -> tuple[int, int]:
        """Delete terminal jobs older than ``DB_RETENTION_DAYS``.

        ``runs`` and ``pr_locks`` leave through the FK cascade
        (``fk_runs_job_id_jobs`` and ``fk_pr_locks_run_id_runs`` both use
        ``ON DELETE CASCADE``), so no separate ``runs`` delete is needed and
        the FK order is guaranteed by PostgreSQL. Non-terminal jobs are never
        purged even if ``finished_at`` is set unexpectedly.

        ``_close_terminal_job_runs`` normally closes an active run attached to
        a terminal job earlier in the same pass, but that stage is bounded by
        ``MAX_SWEEP_BATCH`` and does not filter by ``finished_at``; a stale
        active run whose job is already terminal can therefore still be
        removed by the cascade here. That is safe: the job is terminal and
        past retention, the run is not owned by a claimed job, and the lease
        stage has already handled any live claim.
        """
        cutoff = self.now() - timedelta(days=self._settings.db_retention_days)
        async with self._session_factory() as session, session.begin():
            expired = (
                select(Job.id)
                .where(
                    Job.status.in_(TERMINAL_JOB_STATUSES),
                    Job.finished_at.is_not(None),
                    Job.finished_at < cutoff,
                )
                .order_by(Job.finished_at)
                .limit(self._purge_batch)
            )
            job_ids = list((await session.scalars(expired)).all())
            if not job_ids:
                return 0, 0
            # Count the cascaded runs before the delete removes their rows.
            run_count = len(
                (
                    await session.scalars(
                        select(Run.id).where(Run.job_id.in_(job_ids)),
                    )
                ).all()
            )
            await session.execute(delete(Job).where(Job.id.in_(job_ids)))
        return len(job_ids), run_count

    async def _purge_expired_deliveries(self) -> int:
        """Delete ``webhook_deliveries`` older than ``DELIVERY_RETENTION_DAYS``."""
        cutoff = self.now() - timedelta(days=self._settings.delivery_retention_days)
        async with self._session_factory() as session, session.begin():
            expired = (
                select(WebhookDelivery.delivery_id)
                .where(WebhookDelivery.received_at < cutoff)
                .order_by(WebhookDelivery.received_at)
                .limit(self._purge_batch)
            )
            delivery_ids = list((await session.scalars(expired)).all())
            if not delivery_ids:
                return 0
            await session.execute(
                delete(WebhookDelivery).where(WebhookDelivery.delivery_id.in_(delivery_ids))
            )
        return len(delivery_ids)

    async def _purge_expired_artifacts(self) -> int:
        """Delete debug artifacts older than ``DEBUG_ARTIFACT_RETENTION_HOURS``.

        Only UUID-named directories directly under ``<RUN_ROOT>/artifacts`` are
        touched; foreign entries stay. If the directory does not exist (debug
        artifacts disabled or nothing written yet) this is a no-op, which is
        how "only if enabled" is expressed without an extra switch: nothing is
        written when dry-run artifacts are off, so nothing is deleted.

        At most ``PURGE_BATCH`` directories are removed per pass, oldest first,
        mirroring the SQL purge: a large backlog is drained over several passes
        instead of holding one long pass.
        """
        root = self._artifact_root
        if not root.is_dir():
            return 0
        cutoff_ts = (
            self.now() - timedelta(hours=self._settings.debug_artifact_retention_hours)
        ).timestamp()
        expired: list[tuple[float, Path]] = []
        for child in root.iterdir():
            try:
                UUID(child.name)
            except ValueError:
                # Not an artifact directory of ours.
                continue
            try:
                modified = child.lstat().st_mtime
            except OSError:
                continue
            if modified >= cutoff_ts:
                continue
            expired.append((modified, child))
        expired.sort(key=lambda item: item[0])
        removed = 0
        for _, child in expired[: self._purge_batch]:
            try:
                if child.is_symlink():
                    child.unlink()
                else:
                    remove_tree(child)
            except OSError as exc:
                logger.warning(
                    "sweeper_artifact_purge_failed artifact=%s error_type=%s",
                    child.name,
                    type(exc).__name__,
                )
                continue
            removed += 1
        return removed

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
    "PURGE_BATCH",
    "STARTED_RUN_STATUSES",
    "TERMINAL_JOB_STATUSES",
    "SweepReport",
    "Sweeper",
]
