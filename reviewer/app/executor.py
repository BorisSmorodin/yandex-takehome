"""Full review pipeline for T-9: B -> validation -> repair -> publication.

The executor is the worker's ``RunExecutor`` implementation. It receives a
prepared :class:`~app.worker.RunContext` (checkout and input files already
written by the worker), then:

1. runs B through :class:`~app.runner.OpenCodeRunner` once;
2. extracts and validates the review JSON (T-7);
3. performs at most one repair B run when validation explicitly asks for it
   (never after a timeout);
4. publishes through :class:`~app.publisher.Publisher` (T-8) with inline
   publication retries so a transient GitHub error never re-runs B;
5. returns a typed :class:`~app.worker.ExecutionResult` for DB persistence.

``dry_run`` runs B and validation, writes ``review_result.json`` under the
artifact directory and never calls the publisher/GitHub. The artifact is
scanned/redacted with the T-8 output policy so a synthetic secret cannot leak
into the evidence file.

The executor logs only stable codes, identifiers, counts and timings. Review
text, diff/PR content, prompts and secrets are never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol

from app.config import Settings
from app.diff_paths import changed_paths_from_diff
from app.metrics import inc_counter, observe_histogram
from app.observability import APP_VERSION, SPEC_VERSION, log_event, sanitize_error_message
from app.output_safety import OutputSafety
from app.publisher import (
    PublicationRequest,
    PublicationResult,
    PublicationStatus,
)
from app.review_schema import IncompleteReason, ReviewJson
from app.review_validation import (
    NormalizedReview,
    ReviewCaps,
    ReviewContext,
    ReviewValidationResult,
    validate_review_response,
)
from app.runner import RunnerRequest, RunnerResult
from app.worker import ExecutionResult, ExecutionStatus, RunContext, RunStage

logger = logging.getLogger(__name__)

RETRY_BACKOFF_SECONDS: Final[tuple[float, ...]] = (30.0, 120.0)
_MAX_ERROR_CHARS: Final[int] = 500
_MAX_ISSUE_DESCRIPTIONS: Final[int] = 5

REASON_DRY_RUN: Final[str] = "dry_run"
REASON_RUN_TIMEOUT: Final[str] = "run_timeout"
REASON_RUNNER_TIMEOUT: Final[str] = "runner_timeout"
REASON_DIFF_MISSING: Final[str] = "review_diff_missing"
REASON_PUBLISHER_MISSING: Final[str] = "publisher_not_configured"
REASON_PUBLICATION_INVALID: Final[str] = "publication_invalid"
REASON_CONTEXT_INVALID: Final[str] = "review_context_invalid"

Sleep = Callable[[float], Awaitable[None]]


class ReviewRunner(Protocol):
    """Subset of :class:`app.runner.OpenCodeRunner` used by the pipeline."""

    async def run(self, request: RunnerRequest) -> RunnerResult: ...


class ReviewPublisher(Protocol):
    """Subset of :class:`app.publisher.Publisher` used by the pipeline."""

    async def publish(self, request: PublicationRequest) -> PublicationResult: ...


@dataclass
class _RunnerTotals:
    """Usage/timing accumulated across the primary and repair B runs."""

    tokens_input: int = 0
    tokens_output: int = 0
    opencode_ms: int = 0
    session_id: str | None = None
    exit_code: int | None = None
    # Docker-reported resource totals summed over the primary/repair B runs.
    cpu_ms: int | None = None
    peak_memory_mb: int | None = None

    def add(self, result: RunnerResult) -> None:
        if result.tokens_input is not None:
            self.tokens_input += result.tokens_input
        if result.tokens_output is not None:
            self.tokens_output += result.tokens_output
        self.opencode_ms += max(result.duration_ms, 0)
        if result.session_id is not None:
            self.session_id = result.session_id
        if result.exit_code is not None:
            self.exit_code = result.exit_code
        if result.cpu_ms is not None:
            self.cpu_ms = (self.cpu_ms or 0) + max(result.cpu_ms, 0)
        if result.peak_memory_mb is not None:
            # Peak across runs: the larger of the two, never a sum.
            self.peak_memory_mb = max(self.peak_memory_mb or 0, result.peak_memory_mb)


class ReviewExecutor:
    """Run the complete review pipeline for one prepared run."""

    def __init__(
        self,
        settings: Settings,
        runner: ReviewRunner,
        publisher: ReviewPublisher | None,
        *,
        artifact_dir: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Sleep | None = None,
    ) -> None:
        self._settings = settings
        self._runner = runner
        self._publisher: ReviewPublisher | None = publisher
        self._artifact_dir = (
            artifact_dir if artifact_dir is not None else settings.run_root / "artifacts"
        )
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self._sleep: Sleep = sleep if sleep is not None else asyncio.sleep
        self._safety = OutputSafety(settings)

    async def execute(self, context: RunContext) -> ExecutionResult:
        started = time.monotonic()
        deadline = context.deadline or self._now() + timedelta(
            seconds=self._settings.run_timeout_seconds
        )
        started_at = context.started_at or self._now()
        log_event(
            logger,
            logging.INFO,
            "run_started",
            "executor_started run=%s repo=%s pr=%s dry_run=%s repair_attempts=%s",
            context.run_id,
            context.repo_full_name,
            context.pr_number,
            context.dry_run,
            context.repair_attempts,
            run_id=context.run_id,
            job_id=context.job_id,
            repo=context.repo_full_name,
            pr_number=context.pr_number,
            head_sha=context.head_sha,
            trigger="dry_run" if context.dry_run else context.trigger,
            queue_wait_ms=context.queue_wait_ms,
            checkout_ms=context.checkout_ms,
            stage="run_started",
            status="running",
            attempt=context.transient_attempts,
            app_version=APP_VERSION,
            spec_version=SPEC_VERSION,
            opencode_version=self._settings.opencode_version,
            model=self._settings.opencode_model,
            provider_name=self._settings.provider_name,
        )

        totals = _RunnerTotals()
        try:
            review_context = ReviewContext(
                repo=context.repo_full_name.strip().lower(),
                pr_number=context.pr_number,
                head_sha=context.head_sha.strip().lower(),
            )
        except ValueError:
            return self._failed(
                started,
                REASON_CONTEXT_INVALID,
                totals,
                "review identity cannot be constructed from the job",
            )
        diff = self._read_diff(context)
        if context.partial_review_reason is not None and not context.dry_run:
            # AC-12: the diff is over the size cap, so B is not started. C
            # publishes a deterministic partial review through the normal
            # publisher path (output safety, check-then-create, retries).
            # Dry-run never reaches this path: it builds the diff locally and has
            # no publisher, so no GitHub size cap applies to it (spec §16.4).
            return await self._publish_partial_review(
                context,
                review_context,
                totals,
                started=started,
                deadline=deadline,
                diff=diff or b"",
            )
        if diff is None:
            return self._failed(
                started,
                REASON_DIFF_MISSING,
                totals,
                "diff.patch is missing from the prepared input",
            )
        changed_paths = changed_paths_from_diff(diff)
        caps = ReviewCaps.from_settings(self._settings)

        runner_result = await self._run_b(context, prompt=None)
        totals.add(runner_result)
        if not runner_result.ok:
            return self._runner_failure(
                context,
                runner_result,
                totals,
                started=started,
                deadline=deadline,
                repair_attempted=False,
            )

        await self._report_stage(context, RunStage.VALIDATING)
        validation_started = time.monotonic()
        validation = validate_review_response(
            runner_result.final_text,
            context=review_context,
            changed_paths=changed_paths,
            caps=caps,
            allow_repair=context.repair_attempts < self._settings.max_repair_attempts,
            repair_attempts=context.repair_attempts,
        )
        validation_ms = _elapsed_ms(validation_started)
        repair_attempted = False

        if not validation.ok:
            repair = validation.repair
            if repair is None or context.repair_attempts >= self._settings.max_repair_attempts:
                return self._validation_failed(
                    validation,
                    totals,
                    started=started,
                    validation_ms=validation_ms,
                    repair_attempted=False,
                )
            log_event(
                logger,
                logging.INFO,
                "run_started",
                "executor_repair_started run=%s code=%s attempt=%s",
                context.run_id,
                validation.error_code.value if validation.error_code is not None else "unknown",
                repair.attempt,
                run_id=context.run_id,
                stage="repairing",
                status="repairing",
                attempt=repair.attempt,
                error_code=validation.error_code.value
                if validation.error_code is not None
                else "unknown",
            )
            await self._report_stage(context, RunStage.REPAIRING)
            # spec §2.2: ``repairing -> running`` once the repair call starts.
            await self._report_stage(context, RunStage.RUNNING)
            repair_result = await self._run_b(context, prompt=repair.prompt)
            totals.add(repair_result)
            repair_attempted = True
            if not repair_result.ok:
                return self._runner_failure(
                    context,
                    repair_result,
                    totals,
                    started=started,
                    deadline=deadline,
                    repair_attempted=True,
                    extra_validation_ms=validation_ms,
                )
            repair_validation_started = time.monotonic()
            await self._report_stage(context, RunStage.VALIDATING)
            validation = validate_review_response(
                repair_result.final_text,
                context=review_context,
                changed_paths=changed_paths,
                caps=caps,
                allow_repair=False,
                repair_attempts=context.repair_attempts + 1,
            )
            validation_ms += _elapsed_ms(repair_validation_started)
            if not validation.ok:
                return self._validation_failed(
                    validation,
                    totals,
                    started=started,
                    validation_ms=validation_ms,
                    repair_attempted=True,
                )

        normalized = validation.normalized
        if normalized is None:  # pragma: no cover - defensive invariant
            return self._failed(
                started,
                "review_validation_internal",
                totals,
                "validated review is missing",
                validation_ms=validation_ms,
                repair_attempted=repair_attempted,
            )
        review = normalized.review
        inc_counter("repair_total", {"result": "succeeded" if repair_attempted else "none"})
        log_event(
            logger,
            logging.INFO,
            "json_validated",
            "executor_json_validated run=%s kept=%s dropped=%s repair=%s incomplete=%s",
            context.run_id,
            normalized.kept_findings,
            max(normalized.received_findings - normalized.kept_findings, 0),
            repair_attempted,
            _incomplete_value(review) or "none",
            run_id=context.run_id,
            stage="json_validated",
            status="validated",
            attempt=1 + (1 if repair_attempted else 0),
            validation_ms=validation_ms,
            dropped_findings=max(normalized.received_findings - normalized.kept_findings, 0),
            review_complete=review.review_complete,
            incomplete_reason=_incomplete_value(review),
            suspected_injection=review.suspected_injection,
        )

        if context.dry_run:
            artifact = self._write_artifact(
                context,
                review=review,
                normalized=normalized,
                validation=validation,
                totals=totals,
                repair_attempted=repair_attempted,
            )

            log_event(
                logger,
                logging.INFO,
                "skipped",
                "executor_dry_run_completed run=%s artifact=%s findings=%s",
                context.run_id,
                artifact,
                normalized.kept_findings,
                run_id=context.run_id,
                repo=context.repo_full_name,
                pr_number=context.pr_number,
                head_sha=context.head_sha,
                trigger="dry_run",
                status="skipped",
                stage="dry_run_completed",
                review_complete=review.review_complete,
                incomplete_reason=_incomplete_value(review),
                dropped_findings=max(normalized.received_findings - normalized.kept_findings, 0),
                tokens_input=totals.tokens_input,
                tokens_output=totals.tokens_output,
                opencode_ms=totals.opencode_ms,
                validation_ms=validation_ms,
                cpu_ms=totals.cpu_ms,
                peak_memory_mb=totals.peak_memory_mb,
            )
            return ExecutionResult(
                status=ExecutionStatus.SKIPPED,
                reason=REASON_DRY_RUN,
                error_message=REASON_DRY_RUN,
                dead_letter=False,
                opencode_session_id=totals.session_id,
                opencode_exit_code=totals.exit_code,
                tokens_input=totals.tokens_input,
                tokens_output=totals.tokens_output,
                opencode_ms=totals.opencode_ms,
                review_complete=review.review_complete,
                incomplete_reason=review.incomplete_reason.value
                if review.incomplete_reason is not None
                else None,
                suspected_injection=review.suspected_injection,
                validation_ms=validation_ms,
                wall_time_ms=_elapsed_ms(started),
                repair_attempted=repair_attempted,
                cpu_ms=totals.cpu_ms,
                peak_memory_mb=totals.peak_memory_mb,
                artifact_path=str(artifact),
            )

        if self._publisher is None:
            return self._failed(
                started,
                REASON_PUBLISHER_MISSING,
                totals,
                "dry_run is disabled but no publisher is configured",
                validation_ms=validation_ms,
                repair_attempted=repair_attempted,
            )
        if self._now() >= deadline:
            return self._failed(
                started,
                REASON_RUN_TIMEOUT,
                totals,
                "run deadline exceeded before publication",
                validation_ms=validation_ms,
                repair_attempted=repair_attempted,
                review_complete=review.review_complete,
                incomplete_reason=_incomplete_value(review),
                suspected_injection=review.suspected_injection,
            )

        request = PublicationRequest(
            repo_full_name=context.repo_full_name.strip().lower(),
            pr_number=context.pr_number,
            head_sha=context.head_sha.strip().lower(),
            review=review,
            diff=diff,
            started_at=started_at,
            review_id=context.review_id,
            run_id=context.run_id,
        )
        await self._report_stage(context, RunStage.PUBLISHING)
        publication, publication_ms, publication_attempts = await self._publish_with_retry(
            context,
            request,
            deadline=deadline,
        )
        if publication is None:
            return self._failed(
                started,
                REASON_RUN_TIMEOUT,
                totals,
                "run deadline exceeded during publication",
                validation_ms=validation_ms,
                publication_ms=publication_ms,
                repair_attempted=repair_attempted,
                review_complete=review.review_complete,
                incomplete_reason=_incomplete_value(review),
                suspected_injection=review.suspected_injection,
                publication_attempts=publication_attempts,
            )
        return self._from_publication(
            context,
            publication,
            review,
            totals,
            started=started,
            validation_ms=validation_ms,
            publication_ms=publication_ms,
            repair_attempted=repair_attempted,
            publication_attempts=publication_attempts,
        )

    async def _run_b(self, context: RunContext, *, prompt: str | None) -> RunnerResult:
        request = RunnerRequest(
            run_id=context.run_id,
            repo_full_name=context.repo_full_name,
            pr_number=context.pr_number,
            paths=context.paths,
            deadline=context.deadline,
            prompt=prompt,
        )
        return await self._runner.run(request)

    async def _report_stage(self, context: RunContext, stage: RunStage) -> None:
        """Report an intermediate stage; dry-run never persists stages (D-136)."""
        if context.dry_run or context.stage_reporter is None:
            return
        await context.stage_reporter(stage)

    def _read_diff(self, context: RunContext) -> bytes | None:
        diff_path = context.paths.input_dir / "diff.patch"
        try:
            return diff_path.read_bytes()
        except OSError:
            return None

    async def _publish_partial_review(
        self,
        context: RunContext,
        review_context: ReviewContext,
        totals: _RunnerTotals,
        *,
        started: float,
        deadline: datetime,
        diff: bytes,
    ) -> ExecutionResult:
        """Publish a deterministic partial review without running B (AC-12).

        Used when the diff exceeds the analysis cap: the review is a summary-only
        ``COMMENT`` with ``review_complete=false`` and
        ``incomplete_reason=diff_too_large``. The summary is a neutral statement
        about the size limit and never describes or invents any code content.
        Publication goes through the same publisher (output safety,
        check-then-create, durability) as a normal review.
        """
        reason = IncompleteReason.DIFF_TOO_LARGE
        review = ReviewJson(
            schema_version="1.0",
            purpose="review",
            repo=review_context.repo,
            pr_number=review_context.pr_number,
            head_sha=review_context.head_sha,
            event="COMMENT",
            summary=_partial_review_summary(context.review_language),
            review_complete=False,
            incomplete_reason=reason,
            suspected_injection=False,
            findings=(),
        )
        log_event(
            logger,
            logging.INFO,
            "json_validated",
            "executor_partial_review run=%s reason=%s",
            context.run_id,
            reason.value,
            run_id=context.run_id,
            repo=context.repo_full_name,
            pr_number=context.pr_number,
            head_sha=context.head_sha,
            stage="json_validated",
            status="validated",
            review_complete=False,
            incomplete_reason=reason.value,
            suspected_injection=False,
        )
        if self._publisher is None:
            return self._failed(
                started,
                REASON_PUBLISHER_MISSING,
                totals,
                "dry_run is disabled but no publisher is configured",
                review_complete=False,
                incomplete_reason=reason.value,
                suspected_injection=False,
            )
        if self._now() >= deadline:
            return self._failed(
                started,
                REASON_RUN_TIMEOUT,
                totals,
                "run deadline exceeded before partial review publication",
                review_complete=False,
                incomplete_reason=reason.value,
                suspected_injection=False,
            )
        request = PublicationRequest(
            repo_full_name=context.repo_full_name.strip().lower(),
            pr_number=context.pr_number,
            head_sha=context.head_sha.strip().lower(),
            review=review,
            diff=diff,
            started_at=context.started_at or self._now(),
            review_id=context.review_id,
            run_id=context.run_id,
        )
        await self._report_stage(context, RunStage.PUBLISHING)
        publication, publication_ms, publication_attempts = await self._publish_with_retry(
            context,
            request,
            deadline=deadline,
        )
        if publication is None:
            return self._failed(
                started,
                REASON_RUN_TIMEOUT,
                totals,
                "run deadline exceeded during partial review publication",
                publication_ms=publication_ms,
                review_complete=False,
                incomplete_reason=reason.value,
                suspected_injection=False,
                publication_attempts=publication_attempts,
            )
        return self._from_publication(
            context,
            publication,
            review,
            totals,
            started=started,
            validation_ms=0,
            publication_ms=publication_ms,
            repair_attempted=False,
            publication_attempts=publication_attempts,
        )

    def _runner_failure(
        self,
        context: RunContext,
        result: RunnerResult,
        totals: _RunnerTotals,
        *,
        started: float,
        deadline: datetime,
        repair_attempted: bool,
        extra_validation_ms: int = 0,
    ) -> ExecutionResult:
        code = result.error_code or "runner_failed"
        timed_out = result.timed_out or code == REASON_RUNNER_TIMEOUT
        if self._now() >= deadline and not timed_out:
            timed_out = True
            code = REASON_RUN_TIMEOUT
        if timed_out or not result.retryable:
            status = ExecutionStatus.FAILED
            reason = code
        else:
            status = ExecutionStatus.RETRY
            reason = code
        return ExecutionResult(
            status=status,
            reason=reason,
            error_message=result.error_message or reason,
            dead_letter=status == ExecutionStatus.FAILED,
            opencode_session_id=totals.session_id,
            opencode_exit_code=totals.exit_code,
            tokens_input=totals.tokens_input,
            tokens_output=totals.tokens_output,
            opencode_ms=totals.opencode_ms,
            validation_ms=extra_validation_ms or None,
            wall_time_ms=_elapsed_ms(started),
            repair_attempted=repair_attempted,
            cpu_ms=totals.cpu_ms,
            peak_memory_mb=totals.peak_memory_mb,
        )

    def _validation_failed(
        self,
        validation: ReviewValidationResult,
        totals: _RunnerTotals,
        *,
        started: float,
        validation_ms: int,
        repair_attempted: bool,
    ) -> ExecutionResult:
        code = (
            validation.error_code.value
            if validation.error_code is not None
            else "review_validation_failed"
        )
        description = "; ".join(
            issue.describe() for issue in validation.issues[:_MAX_ISSUE_DESCRIPTIONS]
        )
        if repair_attempted:
            inc_counter("repair_total", {"result": "failed"})
        log_event(
            logger,
            logging.INFO,
            "failed",
            "executor_validation_failed run_status=failed code=%s",
            code,
            status="failed",
            stage="validation_failed",
            error_code=code,
            error_message=self._safe_error(description or code),
        )
        return ExecutionResult(
            status=ExecutionStatus.FAILED,
            reason=code,
            error_message=description or code,
            dead_letter=True,
            opencode_session_id=totals.session_id,
            opencode_exit_code=totals.exit_code,
            tokens_input=totals.tokens_input,
            tokens_output=totals.tokens_output,
            opencode_ms=totals.opencode_ms,
            validation_ms=validation_ms,
            wall_time_ms=_elapsed_ms(started),
            repair_attempted=repair_attempted,
            cpu_ms=totals.cpu_ms,
            peak_memory_mb=totals.peak_memory_mb,
        )

    async def _publish_with_retry(
        self,
        context: RunContext,
        request: PublicationRequest,
        *,
        deadline: datetime,
    ) -> tuple[PublicationResult | None, int, int]:
        """Publish with inline check-then-create retries (B is never re-run).

        Returns ``(publication, publication_ms, publication_attempts)`` where
        ``publication_attempts`` is the number of actual ``publisher.publish``
        calls performed (spec §12.1, D-134).
        """
        publisher = self._publisher
        if publisher is None:  # pragma: no cover - guarded by execute()
            raise RuntimeError("publisher is not configured")
        started = time.monotonic()
        log_event(
            logger,
            logging.INFO,
            "publication_started",
            "executor_publication_started run=%s",
            context.run_id,
            run_id=context.run_id,
            repo=context.repo_full_name,
            pr_number=context.pr_number,
            head_sha=context.head_sha,
            stage="publishing",
            status="publishing",
        )
        remaining_retries = max(
            self._settings.max_transient_retries - context.transient_attempts,
            0,
        )
        attempts = remaining_retries + 1
        publication: PublicationResult | None = None
        publication_attempts = 0
        for attempt in range(attempts):
            if self._now() >= deadline:
                return None, _elapsed_ms(started), publication_attempts
            publication_attempts += 1
            publication = await publisher.publish(request)
            if publication.status != PublicationStatus.RETRY:
                break
            if attempt + 1 >= attempts:
                break
            delay = self._retry_delay(publication, attempt)
            remaining = (deadline - self._now()).total_seconds()
            if remaining <= 0 or delay >= remaining:
                logger.info(
                    "executor_publication_retry_deadline run=%s reason=%s delay=%s",
                    context.run_id,
                    publication.reason,
                    delay,
                )
                return None, _elapsed_ms(started), publication_attempts
            logger.info(
                "executor_publication_retry run=%s reason=%s attempt=%s delay=%s",
                context.run_id,
                publication.reason,
                attempt + 1,
                delay,
            )
            await self._sleep(delay)
        publication_ms = _elapsed_ms(started)
        observe_histogram("publication_duration_seconds", publication_ms / 1000.0)
        # ``publication_total`` and publication retries are counted by the
        # Publisher (one per actual publish() call); the executor logs the
        # aggregate attempt count but must not double-count.
        status_text = publication.status.value if publication is not None else "none"
        log_event(
            logger,
            logging.INFO,
            None,
            "executor_publication_finished run=%s publication_attempts=%s status=%s",
            context.run_id,
            publication_attempts,
            status_text,
            run_id=context.run_id,
            stage="publication_finished",
            status=status_text,
            publication_ms=publication_ms,
            publication_attempts=publication_attempts,
        )
        return publication, publication_ms, publication_attempts

    def _retry_delay(self, publication: PublicationResult, attempt: int) -> float:
        if publication.retry_after_seconds is not None:
            return max(publication.retry_after_seconds, 0.0)
        index = min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)
        base = RETRY_BACKOFF_SECONDS[index]
        jitter = base * 0.1
        return max(base + random.uniform(-jitter, jitter), 0.0)  # noqa: S311 - retry jitter

    def _from_publication(
        self,
        context: RunContext,
        publication: PublicationResult,
        review: ReviewJson,
        totals: _RunnerTotals,
        *,
        started: float,
        validation_ms: int,
        publication_ms: int,
        repair_attempted: bool,
        publication_attempts: int,
    ) -> ExecutionResult:
        common: dict[str, Any] = {
            "opencode_session_id": totals.session_id,
            "opencode_exit_code": totals.exit_code,
            "tokens_input": totals.tokens_input,
            "tokens_output": totals.tokens_output,
            "opencode_ms": totals.opencode_ms,
            "validation_ms": validation_ms,
            "publication_ms": publication_ms,
            "wall_time_ms": _elapsed_ms(started),
            "repair_attempted": repair_attempted,
            "cpu_ms": totals.cpu_ms,
            "peak_memory_mb": totals.peak_memory_mb,
            "suspected_injection": review.suspected_injection,
            "publication_attempts": publication_attempts,
        }
        lower_complete = publication.review_complete
        lower_incomplete = (
            publication.incomplete_reason.value
            if publication.incomplete_reason is not None
            else None
        )
        if publication.status == PublicationStatus.PUBLISHED:
            if publication.review_id is None:
                return ExecutionResult(
                    status=ExecutionStatus.FAILED,
                    reason=REASON_PUBLICATION_INVALID,
                    error_message="publisher reported success without a review id",
                    **common,
                )
            log_event(
                logger,
                logging.INFO,
                "published",
                "executor_published run=%s review_id=%s existing=%s incomplete=%s",
                context.run_id,
                publication.review_id,
                publication.existing_review,
                lower_incomplete or "none",
                run_id=context.run_id,
                repo=context.repo_full_name,
                pr_number=context.pr_number,
                head_sha=context.head_sha,
                status="published",
                stage="published",
                review_id=publication.review_id,
                review_url=publication.review_url,
                review_complete=lower_complete,
                incomplete_reason=lower_incomplete,
                publication_attempts=publication_attempts,
                redacted_count=publication.redacted_count,
                tokens_input=totals.tokens_input,
                tokens_output=totals.tokens_output,
                opencode_ms=totals.opencode_ms,
                validation_ms=validation_ms,
                publication_ms=publication_ms,
                wall_time_ms=_elapsed_ms(started),
                cpu_ms=totals.cpu_ms,
                peak_memory_mb=totals.peak_memory_mb,
            )
            return ExecutionResult(
                status=ExecutionStatus.PUBLISHED,
                reason="published",
                dead_letter=False,
                review_id=publication.review_id,
                review_url=publication.review_url,
                published_at=publication.published_at,
                review_complete=lower_complete,
                incomplete_reason=lower_incomplete,
                **common,
            )
        if publication.status == PublicationStatus.SKIPPED:
            return ExecutionResult(
                status=ExecutionStatus.SKIPPED,
                reason=publication.reason or "skipped",
                error_message=publication.error_message or publication.reason,
                dead_letter=False,
                review_complete=lower_complete,
                incomplete_reason=lower_incomplete,
                **common,
            )
        if publication.status == PublicationStatus.SUPERSEDED:
            return ExecutionResult(
                status=ExecutionStatus.SUPERSEDED,
                reason=publication.reason or "superseded",
                error_message=publication.error_message or publication.reason,
                dead_letter=False,
                review_complete=lower_complete,
                incomplete_reason=lower_incomplete,
                **common,
            )
        if publication.status == PublicationStatus.RETRY:
            reason = publication.reason or "publication_retry_exhausted"
        else:
            reason = publication.reason or "publication_failed"
        log_event(
            logger,
            logging.INFO,
            "failed",
            "executor_publication_failed run=%s status=%s reason=%s",
            context.run_id,
            publication.status.value,
            reason,
            run_id=context.run_id,
            repo=context.repo_full_name,
            pr_number=context.pr_number,
            head_sha=context.head_sha,
            status="failed",
            stage="publication_failed",
            error_code=reason,
            error_message=self._safe_error(publication.error_message or reason),
            publication_attempts=publication_attempts,
            publication_ms=publication_ms,
            wall_time_ms=_elapsed_ms(started),
        )
        return ExecutionResult(
            status=ExecutionStatus.FAILED,
            reason=reason,
            error_message=publication.error_message or reason,
            dead_letter=True,
            review_complete=lower_complete,
            incomplete_reason=lower_incomplete,
            **common,
        )

    def _failed(
        self,
        started: float,
        reason: str,
        totals: _RunnerTotals,
        message: str,
        *,
        validation_ms: int | None = None,
        publication_ms: int | None = None,
        repair_attempted: bool = False,
        review_complete: bool | None = None,
        incomplete_reason: str | None = None,
        suspected_injection: bool | None = None,
        publication_attempts: int = 0,
    ) -> ExecutionResult:
        log_event(
            logger,
            logging.INFO,
            "failed",
            "executor_failed reason=%s",
            reason,
            status="failed",
            stage="executor_failed",
            error_code=reason,
            error_message=self._safe_error(message),
        )
        return ExecutionResult(
            status=ExecutionStatus.FAILED,
            reason=reason,
            error_message=message[:_MAX_ERROR_CHARS],
            dead_letter=True,
            opencode_session_id=totals.session_id,
            opencode_exit_code=totals.exit_code,
            tokens_input=totals.tokens_input,
            tokens_output=totals.tokens_output,
            opencode_ms=totals.opencode_ms,
            review_complete=review_complete,
            incomplete_reason=incomplete_reason,
            suspected_injection=suspected_injection,
            validation_ms=validation_ms,
            publication_ms=publication_ms,
            wall_time_ms=_elapsed_ms(started),
            repair_attempted=repair_attempted,
            cpu_ms=totals.cpu_ms,
            peak_memory_mb=totals.peak_memory_mb,
            publication_attempts=publication_attempts,
        )

    def _write_artifact(
        self,
        context: RunContext,
        *,
        review: ReviewJson,
        normalized: NormalizedReview,
        validation: ReviewValidationResult,
        totals: _RunnerTotals,
        repair_attempted: bool,
    ) -> Path:
        """Write the dry-run evidence with the T-8 output safety applied."""
        review_payload = review.model_dump(mode="json")
        safety = self._safety
        suspected_injection = review.suspected_injection
        summary_scan = safety.scan(review.summary, suspected_injection=suspected_injection)
        blocked = summary_scan.blocked
        reasons: list[str] = [reason.value for reason in summary_scan.reasons]
        redacted_count = summary_scan.redacted_count
        review_payload["summary"] = None if summary_scan.blocked else summary_scan.text

        findings_payload: list[dict[str, object]] = []
        for finding in review.findings:
            title_scan = safety.scan(finding.title, suspected_injection=suspected_injection)
            message_scan = safety.scan(finding.message, suspected_injection=suspected_injection)
            redacted_count += title_scan.redacted_count + message_scan.redacted_count
            blocked = blocked or title_scan.blocked or message_scan.blocked
            reasons.extend(reason.value for reason in title_scan.reasons)
            reasons.extend(reason.value for reason in message_scan.reasons)
            item = finding.model_dump(mode="json")
            item["title"] = None if title_scan.blocked else title_scan.text
            item["message"] = None if message_scan.blocked else message_scan.text
            findings_payload.append(item)
        review_payload["findings"] = findings_payload

        payload = {
            "schema_version": "1.0",
            "dry_run": True,
            "generated_at": self._now().isoformat(),
            "run_id": str(context.run_id),
            "repo": context.repo_full_name.strip().lower(),
            "pr_number": context.pr_number,
            "head_sha": context.head_sha.strip().lower(),
            "review": review_payload,
            "validation": {
                "ok": True,
                "error_code": None,
                "complete_blocks": validation.complete_blocks,
                "begin_markers": validation.begin_markers,
                "received_findings": normalized.received_findings,
                "kept_findings": normalized.kept_findings,
                "dropped_exact_duplicates": normalized.dropped_exact_duplicates,
                "dropped_conflicts": normalized.dropped_conflicts,
                "dropped_by_findings_cap": normalized.dropped_by_findings_cap,
                "dropped_by_inline_cap": normalized.dropped_by_inline_cap,
                "repair_attempted": repair_attempted,
            },
            "runner": {
                "session_id": totals.session_id,
                "exit_code": totals.exit_code,
                "tokens_input": totals.tokens_input,
                "tokens_output": totals.tokens_output,
                "duration_ms": totals.opencode_ms,
            },
            "output_safety": {
                "blocked": blocked,
                "reasons": sorted(set(reasons)),
                "redacted_count": redacted_count,
            },
        }

        directory = self._artifact_dir / str(context.run_id)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / "review_result.json"
        temporary = directory / ".review_result.json.tmp"
        data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.replace(temporary, path)
        for reason in sorted(set(reasons)):
            inc_counter("blocked_total", {"reason": reason})
            log_event(
                logger,
                logging.WARNING,
                "failed",
                "executor_dry_run_output_block run=%s reason=%s",
                context.run_id,
                reason,
                run_id=context.run_id,
                repo=context.repo_full_name.strip().lower(),
                pr_number=context.pr_number,
                head_sha=context.head_sha,
                trigger="dry_run",
                status="blocked",
                reason=reason,
            )
        if suspected_injection:
            log_event(
                logger,
                logging.WARNING,
                None,
                "executor_dry_run_injection_suspected run=%s repo=%s pr=%s "
                "suspected_injection=true block_reasons=%s redacted_count=%s",
                context.run_id,
                context.repo_full_name.strip().lower(),
                context.pr_number,
                ",".join(sorted(set(reasons))) or "none",
                redacted_count,
                run_id=context.run_id,
                repo=context.repo_full_name.strip().lower(),
                pr_number=context.pr_number,
                head_sha=context.head_sha,
                trigger="dry_run",
                suspected_injection=True,
                redacted_count=redacted_count,
            )
        return path

    def _secret_values(self) -> tuple[str, ...]:
        """Configured secret values, used only to scrub error log fields."""
        values: list[str] = []
        for secret in (self._settings.github_pat, self._settings.provider_api_key):
            if secret is None:
                continue
            value = secret.get_secret_value()
            if value:
                values.append(value)
        return tuple(values)

    def _safe_error(self, message: str | None) -> str | None:
        if message is None:
            return None
        return sanitize_error_message(message, self._secret_values())

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("executor clock must return timezone-aware datetimes")
        return value.astimezone(UTC)


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# AC-12: neutral, language-matched explanation for the deterministic partial
# review. It states only that the change could not be analysed and never
# describes or guesses any code content (spec §8.5).
_PARTIAL_REVIEW_SUMMARIES: Final[dict[str, str]] = {
    "en": (
        "This change was not reviewed: the diff is larger than the analysis "
        "limit. No findings are included because the code was not analysed, and "
        "the absence of comments here does not mean the change is fine. Split "
        "the change into smaller parts or request a manual review."
    ),
    "ru": (
        "Это изменение не проверено: diff превышает лимит для анализа. "
        "Замечаний нет, потому что код не анализировался, и отсутствие "
        "комментариев не означает, что изменение безопасно. Разбейте "
        "изменение на части или запросите ручную проверку."
    ),
}


def _partial_review_summary(language: str) -> str:
    return _PARTIAL_REVIEW_SUMMARIES.get(language, _PARTIAL_REVIEW_SUMMARIES["en"])


def _incomplete_value(review: ReviewJson) -> str | None:
    return review.incomplete_reason.value if review.incomplete_reason is not None else None


__all__ = [
    "REASON_DRY_RUN",
    "ReviewExecutor",
    "ReviewPublisher",
    "ReviewRunner",
]
