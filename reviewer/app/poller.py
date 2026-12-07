"""Polling reconciliation for missed GitHub webhooks (spec §4.2, FR-5, AC-9).

The poller is a separate C process (``python -m app.poller_entry``) with a narrow
privilege set: PostgreSQL, the read-only GitHub list endpoint and the shared
queue service. It never starts B, never receives a Docker socket or B-only
environment, and only performs ``GET`` requests.

Behaviour:

* for every allowlist repository call
  ``GET /repos/{owner}/{repo}/pulls?state=open&sort=updated&direction=desc&per_page=100``;
* send ``If-None-Match`` when an ETag was stored; a 304 creates no jobs and
  leaves ``last_seen_updated_at`` and ``etag`` unchanged;
* bootstrap ``last_seen_updated_at = now - POLL_BOOTSTRAP_WINDOW_MINUTES`` when
  no cursor exists; there is no deeper historical backfill;
* enqueue one ``trigger=polling`` review job per new/covered head SHA through
  the same dedup/supersede/daily-cap queue used by webhooks;
* advance the cursor only after a full successful sweep; 5xx/429 and database
  failures leave the cursor untouched and record a sanitized ``last_error``;
* follow GitHub ``Link`` pagination (up to 10 pages) and cap each repository at
  100 new review jobs per cycle; a capped/truncated sweep keeps the cursor and
  clears the ETag so the next cycle drains the tail;
* reopen a superseded job for the current head SHA when no review/active run
  exists (out-of-order webhook recovery).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import signal
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from http.server import ThreadingHTTPServer
from typing import Final, Protocol

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config import Settings, load_settings
from app.db import create_engine, create_session_factory
from app.github import (
    MAX_OPEN_PULL_REQUESTS,
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubResponseError,
    GitHubTransientError,
    PullRequestInfo,
    PullRequestListProvider,
    PullRequestSummary,
)
from app.metrics import inc_counter
from app.migrations import current_revision, head_revision
from app.models import EventAction, Job, JobStatus, PollCursor, Purpose, Trigger
from app.observability import configure_logging, log_event
from app.queue import EnqueueOutcome, EnqueueResult, QueueService
from app.webhook_payload import IgnoreReason

logger = logging.getLogger("app.poller")

POLL_CYCLE_PR_CAP: Final[int] = MAX_OPEN_PULL_REQUESTS
POLL_MAX_PAGES_PER_CYCLE: Final[int] = 10
POLL_RECOVERY_BATCH: Final[int] = 100
POLL_ERROR_BACKOFF_SECONDS: Final[float] = 30.0

_DB_ERRORS: Final[tuple[type[BaseException], ...]] = (
    OperationalError,
    InterfaceError,
    OSError,
    TimeoutError,
)


class PollOutcome(StrEnum):
    PROCESSED = "processed"
    NOT_MODIFIED = "not_modified"
    ERROR = "error"
    DISABLED = "disabled"


@dataclass(frozen=True)
class RepoPollResult:
    """One repository result of a polling cycle; safe to log and assert on."""

    repo_full_name: str
    outcome: PollOutcome
    prs_returned: int = 0
    prs_processed: int = 0
    prs_skipped: int = 0
    pages_fetched: int = 0
    jobs_queued: int = 0
    jobs_reopened: int = 0
    jobs_deduplicated: int = 0
    jobs_daily_limited: int = 0
    cap_reached: bool = False
    truncated: bool = False
    error_code: str | None = None
    reason: str | None = None
    retry_after_seconds: float | None = None


@dataclass(frozen=True)
class PollCursorState:
    last_seen_updated_at: datetime | None
    etag: str | None


class EnqueueService(Protocol):
    """Queue operation the poller depends on (satisfied by ``QueueService``)."""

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
    ) -> EnqueueResult: ...

    async def reopen_superseded_current(
        self,
        *,
        repo_full_name: str,
        pr_number: int,
        head_sha: str,
        trigger: Trigger = Trigger.POLLING,
        purpose: Purpose = Purpose.REVIEW,
    ) -> EnqueueResult: ...


class PollCursorStore:
    """Persist the spec §10.2 ``poll_cursors`` row for one repository."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def load(self, repo_full_name: str) -> PollCursorState:
        async with self._session_factory() as session:
            cursor = await session.get(PollCursor, repo_full_name)
            if cursor is None:
                return PollCursorState(last_seen_updated_at=None, etag=None)
            return PollCursorState(
                last_seen_updated_at=cursor.last_seen_updated_at,
                etag=cursor.etag,
            )

    async def mark_success(
        self,
        repo_full_name: str,
        *,
        last_seen_updated_at: datetime | None,
        etag: str | None,
        polled_at: datetime,
    ) -> None:
        """Advance the cursor monotonically and clear the previous error."""
        insert = pg_insert(PollCursor).values(
            repo_full_name=repo_full_name,
            last_seen_updated_at=last_seen_updated_at,
            etag=etag,
            last_polled_at=polled_at,
            last_error=None,
        )
        statement = insert.on_conflict_do_update(
            index_elements=["repo_full_name"],
            set_={
                # GREATEST ignores NULLs, so a successful empty page never
                # moves an existing cursor backwards.
                "last_seen_updated_at": func.greatest(
                    PollCursor.last_seen_updated_at,
                    insert.excluded.last_seen_updated_at,
                ),
                "etag": insert.excluded.etag,
                "last_polled_at": insert.excluded.last_polled_at,
                "last_error": None,
            },
        )
        async with self._session_factory() as session, session.begin():
            await session.execute(statement)

    async def mark_error(
        self,
        repo_full_name: str,
        *,
        error_code: str,
        polled_at: datetime,
        clear_etag: bool = False,
    ) -> None:
        """Record the failure without moving the cursor.

        ``clear_etag`` forces the next cycle to re-fetch page 1 instead of
        accepting a 304 that would hide an unprocessed pagination backlog.
        """
        insert = pg_insert(PollCursor).values(
            repo_full_name=repo_full_name,
            last_seen_updated_at=None,
            etag=None,
            last_polled_at=polled_at,
            last_error=error_code,
        )
        if clear_etag:
            statement = insert.on_conflict_do_update(
                index_elements=["repo_full_name"],
                set_={
                    "last_polled_at": insert.excluded.last_polled_at,
                    "last_error": insert.excluded.last_error,
                    "etag": None,
                },
            )
        else:
            statement = insert.on_conflict_do_update(
                index_elements=["repo_full_name"],
                set_={
                    "last_polled_at": insert.excluded.last_polled_at,
                    "last_error": insert.excluded.last_error,
                },
            )
        async with self._session_factory() as session, session.begin():
            await session.execute(statement)


def poll_ignore_reason(
    pull_request: PullRequestSummary,
    repo_full_name: str,
) -> IgnoreReason | None:
    """Apply the spec §1.3 filters that are checkable from a list response."""
    expected = repo_full_name.strip().lower()

    if pull_request.head_repo_full_name is None:
        return IgnoreReason.HEAD_REPO_MISSING
    if pull_request.base_repo_full_name is None:
        return IgnoreReason.BASE_REPO_MISSING

    head_name = pull_request.head_repo_full_name.strip().lower()
    base_name = pull_request.base_repo_full_name.strip().lower()
    if head_name != base_name:
        return IgnoreReason.FORK
    if pull_request.head_repo_id is None or pull_request.base_repo_id is None:
        return IgnoreReason.REPO_ID_MISSING
    if pull_request.head_repo_id != pull_request.base_repo_id:
        return IgnoreReason.FORK
    if head_name != expected or base_name != expected:
        return IgnoreReason.REPO_MISMATCH

    if pull_request.draft:
        return IgnoreReason.DRAFT
    if pull_request.state != "open":
        return IgnoreReason.NOT_OPEN
    if pull_request.merged:
        return IgnoreReason.MERGED

    if pull_request.author_login is None or not pull_request.author_login.strip():
        return IgnoreReason.AUTHOR_UNKNOWN
    if (pull_request.author_type or "").strip().lower() == "bot":
        return IgnoreReason.BOT_AUTHOR
    if pull_request.author_login.strip().lower().endswith("[bot]"):
        return IgnoreReason.BOT_AUTHOR
    return None


def _recovery_pr_matches(pull_request: PullRequestInfo, repo_full_name: str) -> bool:
    """Same-repo/open/not-draft/not-merged check for superseded recovery."""
    expected = repo_full_name.strip().lower()
    if pull_request.state != "open" or pull_request.draft or pull_request.merged:
        return False
    if pull_request.head_repo_full_name is None or pull_request.base_repo_full_name is None:
        return False
    head_name = pull_request.head_repo_full_name.strip().lower()
    base_name = pull_request.base_repo_full_name.strip().lower()
    if head_name != base_name or head_name != expected:
        return False
    if pull_request.head_repo_id is None or pull_request.base_repo_id is None:
        return False
    return pull_request.head_repo_id == pull_request.base_repo_id


def next_poll_delay_seconds(
    settings: Settings,
    results: Sequence[RepoPollResult],
) -> float:
    """Delay before the next cycle: interval+jitter, or GitHub/db backoff."""
    delay = float(settings.poll_interval_seconds)
    if settings.poll_jitter_seconds > 0:
        jitter = float(settings.poll_jitter_seconds)
        delay += random.uniform(0.0, jitter)  # noqa: S311 - scheduling jitter, not crypto

    retry_after = max(
        (result.retry_after_seconds or 0.0 for result in results),
        default=0.0,
    )
    if retry_after > 0.0:
        return max(delay, retry_after)
    if any(result.outcome == PollOutcome.ERROR for result in results):
        return max(delay, POLL_ERROR_BACKOFF_SECONDS)
    return delay


def _sanitize_error_code(code: str) -> str:
    normalized = code.strip().lower()
    if not normalized or any(not (char.isalnum() or char == "_") for char in normalized):
        return "poll_failed"
    return normalized[:100]


class PollingService:
    """One polling process; safe to run as the only writer of poll_cursors."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        github: PullRequestListProvider,
        *,
        queue: EnqueueService | None = None,
        cursors: PollCursorStore | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._github = github
        self._session_factory = session_factory
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self._queue: EnqueueService = (
            queue
            if queue is not None
            else QueueService(session_factory, settings, clock=self._clock)
        )
        self._cursors = cursors if cursors is not None else PollCursorStore(session_factory)
        self._stop_requested = False
        self._stop_event = asyncio.Event()

    def now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("poller clock must return timezone-aware datetimes")
        return value

    def request_stop(self) -> None:
        self._stop_requested = True
        self._stop_event.set()

    async def run_forever(self) -> None:
        """Poll every allowlist repository until stopped.

        The wait between cycles is interruptible, so SIGTERM under the Compose
        ``stop_grace_period`` does not have to wait for a full 60 s interval.
        """
        while not self._stop_requested:
            results = await self.poll_once()
            delay = next_poll_delay_seconds(self._settings, results)
            logger.info("polling_cycle_finished delay_seconds=%.1f", delay)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)

    async def poll_once(self) -> list[RepoPollResult]:
        """Run one cycle over the allowlist, sorted for deterministic tests."""
        allowlist = sorted(self._settings.allowlist_repos)
        repos = [repo for repo in allowlist if "/" in repo]
        bare = [repo for repo in allowlist if "/" not in repo]
        if bare:
            # Spec §14 declares owner/name entries; a bare name cannot form a
            # GitHub repository path and never matches a full name (T-3).
            logger.warning(
                "polling_allowlist_ignored entries=%s reason=not_owner_name",
                ",".join(bare),
            )
        if not self._settings.processing_enabled:
            # Do not advance cursors: after the kill switch is lifted the next
            # cycle must still reconcile everything that changed meanwhile.
            log_event(
                logger,
                logging.INFO,
                "skipped",
                "polling_skipped reason=processing_disabled",
                trigger="polling",
                status="skipped",
                reason="processing_disabled",
            )
            disabled = [
                RepoPollResult(
                    repo_full_name=repo,
                    outcome=PollOutcome.DISABLED,
                    reason="processing_disabled",
                )
                for repo in repos
            ]
            for result in disabled:
                inc_counter("poll_total", {"result": result.outcome.value})
            return disabled

        results: list[RepoPollResult] = []
        for repo in repos:
            try:
                await self._recover_superseded(repo)
            except Exception as exc:  # recovery must not break normal polling
                logger.warning(
                    "polling_recovery_failed repo=%s error_type=%s",
                    repo,
                    type(exc).__name__,
                )
            try:
                result = await self._poll_repo(repo)
                inc_counter("poll_total", {"result": result.outcome.value})
                results.append(result)
            except _DB_ERRORS as exc:
                logger.warning(
                    "polling_db_error repo=%s error_type=%s",
                    repo,
                    type(exc).__name__,
                )
                failed = await self._fail(repo, "queue_unavailable")
                inc_counter("poll_total", {"result": failed.outcome.value})
                results.append(failed)
            except Exception as exc:  # one repo must not kill the whole cycle
                logger.error(
                    "polling_repo_crashed repo=%s error_type=%s",
                    repo,
                    type(exc).__name__,
                )
                failed = await self._fail(repo, "poll_failed")
                inc_counter("poll_total", {"result": failed.outcome.value})
                results.append(failed)
        return results

    async def _superseded_candidates(self, repo_full_name: str) -> dict[int, set[str]]:
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(Job.pr_number, Job.head_sha)
                    .where(
                        Job.repo_full_name == repo_full_name,
                        Job.status == JobStatus.SUPERSEDED.value,
                        Job.purpose == Purpose.REVIEW.value,
                    )
                    .order_by(Job.updated_at.desc(), Job.created_at.desc())
                    .limit(POLL_RECOVERY_BATCH)
                )
            ).all()
        candidates: dict[int, set[str]] = {}
        for pr_number, head_sha in rows:
            candidates.setdefault(int(pr_number), set()).add(str(head_sha))
        return candidates

    async def _recover_superseded(self, repo_full_name: str) -> None:
        """Reopen current-SHA superseded jobs independently of list/ETag/cursor.

        F-6: an out-of-order webhook only mutates the local queue; GitHub's list
        and ETag do not change. This pass scans local superseded jobs, asks the
        read-only PR endpoint for the actual current SHA and performs an
        reopen-only operation. It never enqueues a job, never moves the cursor
        and never creates work for an older SHA.
        """
        candidates = await self._superseded_candidates(repo_full_name)
        if not candidates:
            return

        reopened = 0
        for pr_number, superseded_shas in candidates.items():
            try:
                pull_request = await self._github.get_pull_request(
                    repo_full_name,
                    pr_number,
                )
            except GitHubRateLimitError as exc:
                logger.info(
                    "polling_recovery_lookup_failed repo=%s pr=%s error_code=rate_limited",
                    repo_full_name,
                    pr_number,
                )
                if exc.retry_after_seconds is not None:
                    break
                continue
            except GitHubAuthError:
                logger.info(
                    "polling_recovery_lookup_failed repo=%s pr=%s error_code=auth_failed",
                    repo_full_name,
                    pr_number,
                )
                continue
            except GitHubError as exc:
                logger.info(
                    "polling_recovery_lookup_failed repo=%s pr=%s error_code=%s",
                    repo_full_name,
                    pr_number,
                    _sanitize_error_code(exc.code),
                )
                continue
            except Exception as exc:
                logger.warning(
                    "polling_recovery_lookup_crashed repo=%s pr=%s error_type=%s",
                    repo_full_name,
                    pr_number,
                    type(exc).__name__,
                )
                continue

            if not _recovery_pr_matches(pull_request, repo_full_name):
                continue
            if pull_request.head_sha not in superseded_shas:
                continue

            try:
                result = await self._queue.reopen_superseded_current(
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    head_sha=pull_request.head_sha,
                )
            except _DB_ERRORS as exc:
                logger.warning(
                    "polling_recovery_db_failed repo=%s pr=%s error_type=%s",
                    repo_full_name,
                    pr_number,
                    type(exc).__name__,
                )
                continue
            if result.outcome == EnqueueOutcome.REOPENED:
                reopened += 1
                logger.info(
                    "polling_recovery_reopened repo=%s pr=%s head_sha=%s job=%s",
                    repo_full_name,
                    pr_number,
                    pull_request.head_sha,
                    result.job_id,
                )

        logger.info(
            "polling_recovery_finished repo=%s candidates=%s reopened=%s",
            repo_full_name,
            len(candidates),
            reopened,
        )

    async def _poll_repo(self, repo_full_name: str) -> RepoPollResult:
        state = await self._cursors.load(repo_full_name)
        now = self.now()
        cursor = state.last_seen_updated_at
        if cursor is None:
            cursor = now - timedelta(minutes=self._settings.poll_bootstrap_window_minutes)

        max_items = min(self._settings.poll_max_prs_per_repo, POLL_CYCLE_PR_CAP)
        page_number = 1
        pages_fetched = 0
        page_etag: str | None = state.etag
        prs_returned = 0
        prs_processed = 0
        skipped = 0
        queued = 0
        reopened = 0
        deduplicated = 0
        daily_limited = 0
        cap_consumed = 0
        cap_reached = False
        truncated = False
        max_seen = cursor

        while True:
            try:
                page = await self._github.list_open_pull_requests(
                    repo_full_name,
                    etag=state.etag if page_number == 1 else None,
                    page=page_number,
                )
            except GitHubRateLimitError as exc:
                return await self._fail(
                    repo_full_name,
                    "rate_limited",
                    retry_after_seconds=exc.retry_after_seconds,
                    clear_etag=page_number > 1,
                )
            except GitHubAuthError:
                return await self._fail(
                    repo_full_name,
                    "auth_failed",
                    clear_etag=page_number > 1,
                )
            except GitHubNotFoundError:
                return await self._fail(
                    repo_full_name,
                    "not_found",
                    clear_etag=page_number > 1,
                )
            except GitHubTransientError as exc:
                return await self._fail(
                    repo_full_name,
                    "github_unavailable",
                    retry_after_seconds=exc.retry_after_seconds,
                    clear_etag=page_number > 1,
                )
            except GitHubResponseError:
                return await self._fail(
                    repo_full_name,
                    "github_bad_response",
                    clear_etag=page_number > 1,
                )

            if page_number == 1 and page.not_modified:
                try:
                    await self._cursors.mark_success(
                        repo_full_name,
                        last_seen_updated_at=state.last_seen_updated_at,
                        etag=state.etag if state.etag is not None else page.etag,
                        polled_at=self.now(),
                    )
                except _DB_ERRORS as exc:
                    logger.warning(
                        "polling_cursor_write_failed repo=%s error_type=%s",
                        repo_full_name,
                        type(exc).__name__,
                    )
                    return await self._fail(repo_full_name, "queue_unavailable")
                logger.info("polling_not_modified repo=%s", repo_full_name)
                return RepoPollResult(
                    repo_full_name=repo_full_name,
                    outcome=PollOutcome.NOT_MODIFIED,
                    reason="not_modified",
                )

            pages_fetched += 1
            if page_number == 1:
                page_etag = page.etag
            prs_returned += len(page.items)

            for pull_request in page.items:
                prs_processed += 1
                if pull_request.updated_at > max_seen:
                    max_seen = pull_request.updated_at
                if pull_request.updated_at < cursor:
                    skipped += 1
                    continue

                reason = poll_ignore_reason(pull_request, repo_full_name)
                if reason is not None:
                    skipped += 1
                    logger.debug(
                        "polling_pr_skipped repo=%s pr=%s reason=%s",
                        repo_full_name,
                        pull_request.number,
                        reason.value,
                    )
                    continue

                if cap_consumed >= max_items:
                    # A fresh eligible PR does not fit into this cycle. Keep the
                    # cursor at its previous boundary and re-fetch next cycle;
                    # the ETag is cleared below so a 304 cannot hide the tail.
                    cap_reached = True
                    break

                try:
                    enqueued = await self._queue.enqueue(
                        repo_full_name=repo_full_name,
                        pr_number=pull_request.number,
                        head_sha=pull_request.head_sha,
                        trigger=Trigger.POLLING,
                        event_action=None,
                        delivery_id=None,
                        purpose=Purpose.REVIEW,
                        reopen_superseded=True,
                    )
                except _DB_ERRORS as exc:
                    logger.warning(
                        "polling_queue_failed repo=%s pr=%s error_type=%s",
                        repo_full_name,
                        pull_request.number,
                        type(exc).__name__,
                    )
                    return await self._fail(
                        repo_full_name,
                        "queue_unavailable",
                        clear_etag=True,
                    )

                if enqueued.outcome == EnqueueOutcome.QUEUED:
                    queued += 1
                    cap_consumed += 1
                    log_event(
                        logger,
                        logging.INFO,
                        "job_queued",
                        "polling_job_enqueued repo=%s pr=%s head_sha=%s job=%s trigger=polling",
                        repo_full_name,
                        pull_request.number,
                        pull_request.head_sha,
                        enqueued.job_id,
                        repo=repo_full_name,
                        pr_number=pull_request.number,
                        head_sha=pull_request.head_sha,
                        job_id=enqueued.job_id,
                        trigger="polling",
                        status="queued",
                    )
                elif enqueued.outcome == EnqueueOutcome.REOPENED:
                    queued += 1
                    reopened += 1
                    cap_consumed += 1
                    logger.info(
                        "polling_job_reopened repo=%s pr=%s head_sha=%s job=%s trigger=polling",
                        repo_full_name,
                        pull_request.number,
                        pull_request.head_sha,
                        enqueued.job_id,
                    )
                elif enqueued.outcome == EnqueueOutcome.DEDUPLICATED:
                    deduplicated += 1
                    inc_counter("duplicates_total", {"kind": "job"})
                    logger.debug(
                        "polling_job_deduplicated repo=%s pr=%s head_sha=%s job=%s",
                        repo_full_name,
                        pull_request.number,
                        pull_request.head_sha,
                        enqueued.job_id,
                    )
                elif enqueued.outcome == EnqueueOutcome.DAILY_LIMIT:
                    daily_limited += 1
                    cap_consumed += 1
                    logger.warning(
                        "polling_daily_limit repo=%s pr=%s head_sha=%s job=%s",
                        repo_full_name,
                        pull_request.number,
                        pull_request.head_sha,
                        enqueued.job_id,
                    )

            if cap_reached:
                break
            if not page.has_next:
                break
            if cap_consumed >= max_items:
                cap_reached = True
                break
            if page_number >= POLL_MAX_PAGES_PER_CYCLE:
                truncated = True
                break
            page_number += 1

        incomplete = cap_reached or truncated
        if incomplete:
            # Do not advance last_seen_updated_at over unprocessed PRs. Clearing
            # the ETag forces a full page-1 fetch next cycle instead of a 304.
            try:
                await self._cursors.mark_success(
                    repo_full_name,
                    last_seen_updated_at=(
                        state.last_seen_updated_at
                        if state.last_seen_updated_at is not None
                        else cursor
                    ),
                    etag=None,
                    polled_at=self.now(),
                )
            except _DB_ERRORS as exc:
                logger.warning(
                    "polling_cursor_write_failed repo=%s error_type=%s",
                    repo_full_name,
                    type(exc).__name__,
                )
                return await self._fail(
                    repo_full_name,
                    "queue_unavailable",
                    clear_etag=True,
                )
            logger.info(
                "polling_repo_incomplete repo=%s returned=%s processed=%s queued=%s "
                "reopened=%s deduplicated=%s daily_limited=%s skipped=%s "
                "cap_reached=%s truncated=%s cursor_kept=%s",
                repo_full_name,
                prs_returned,
                prs_processed,
                queued,
                reopened,
                deduplicated,
                daily_limited,
                skipped,
                cap_reached,
                truncated,
                cursor.isoformat(),
            )
            return RepoPollResult(
                repo_full_name=repo_full_name,
                outcome=PollOutcome.PROCESSED,
                prs_returned=prs_returned,
                prs_processed=prs_processed,
                prs_skipped=skipped,
                pages_fetched=pages_fetched,
                jobs_queued=queued,
                jobs_reopened=reopened,
                jobs_deduplicated=deduplicated,
                jobs_daily_limited=daily_limited,
                cap_reached=cap_reached,
                truncated=truncated,
            )

        try:
            await self._cursors.mark_success(
                repo_full_name,
                last_seen_updated_at=max_seen,
                etag=page_etag,
                polled_at=self.now(),
            )
        except _DB_ERRORS as exc:
            logger.warning(
                "polling_cursor_write_failed repo=%s error_type=%s",
                repo_full_name,
                type(exc).__name__,
            )
            return await self._fail(
                repo_full_name,
                "queue_unavailable",
                clear_etag=True,
            )

        logger.info(
            "polling_repo_processed repo=%s returned=%s processed=%s pages=%s "
            "queued=%s reopened=%s deduplicated=%s daily_limited=%s skipped=%s "
            "cursor=%s",
            repo_full_name,
            prs_returned,
            prs_processed,
            pages_fetched,
            queued,
            reopened,
            deduplicated,
            daily_limited,
            skipped,
            max_seen.isoformat(),
        )
        return RepoPollResult(
            repo_full_name=repo_full_name,
            outcome=PollOutcome.PROCESSED,
            prs_returned=prs_returned,
            prs_processed=prs_processed,
            prs_skipped=skipped,
            pages_fetched=pages_fetched,
            jobs_queued=queued,
            jobs_reopened=reopened,
            jobs_deduplicated=deduplicated,
            jobs_daily_limited=daily_limited,
        )

    async def _fail(
        self,
        repo_full_name: str,
        error_code: str,
        *,
        retry_after_seconds: float | None = None,
        clear_etag: bool = False,
    ) -> RepoPollResult:
        code = _sanitize_error_code(error_code)
        try:
            await self._cursors.mark_error(
                repo_full_name,
                error_code=code,
                polled_at=self.now(),
                clear_etag=clear_etag,
            )
        except _DB_ERRORS as exc:
            logger.error(
                "polling_cursor_error_write_failed repo=%s error_type=%s",
                repo_full_name,
                type(exc).__name__,
            )
        logger.info(
            "polling_repo_failed repo=%s error_code=%s retry_after=%s",
            repo_full_name,
            code,
            retry_after_seconds,
        )
        return RepoPollResult(
            repo_full_name=repo_full_name,
            outcome=PollOutcome.ERROR,
            error_code=code,
            retry_after_seconds=retry_after_seconds,
        )


async def verify_schema(engine: AsyncEngine) -> None:
    """Fail fast when the poller starts against a non-migrated database."""
    async with engine.connect() as connection:
        current = await connection.run_sync(current_revision)
    if current != head_revision():
        raise RuntimeError("database schema is not at head; run `alembic upgrade head`")


async def _run_poller() -> None:
    settings = load_settings()
    configure_logging("poller", settings.log_format)
    engine = create_engine(settings)
    github = GitHubClient(settings)
    session_factory = create_session_factory(engine)
    metrics_server = _start_metrics_listener(settings, session_factory)
    try:
        await verify_schema(engine)
        poller = PollingService(session_factory, settings, github)
        loop = asyncio.get_running_loop()
        for signal_number in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(signal_number, poller.request_stop)
        logger.info(
            "poller_started interval=%s jitter=%s bootstrap_minutes=%s max_prs=%s "
            "repos=%s processing_enabled=%s",
            settings.poll_interval_seconds,
            settings.poll_jitter_seconds,
            settings.poll_bootstrap_window_minutes,
            min(settings.poll_max_prs_per_repo, POLL_CYCLE_PR_CAP),
            len(settings.allowlist_repos),
            settings.processing_enabled,
        )
        await poller.run_forever()
    finally:
        if metrics_server is not None:
            metrics_server.shutdown()
        await github.aclose()
        await engine.dispose()


def _start_metrics_listener(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> ThreadingHTTPServer | None:
    """Expose this process's metrics; failure only disables the scrape (T-16)."""
    from app import metrics_server as server_module

    if settings.metrics_port == 0:
        return None
    loop = asyncio.get_running_loop()
    provider = server_module.loop_gauge_provider(loop, session_factory, settings.run_root)
    try:
        return server_module.start_metrics_server(settings.metrics_port, provider)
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


def main() -> None:
    asyncio.run(_run_poller())


if __name__ == "__main__":
    # Same reason as app/worker.py: never execute the package module as
    # __main__ (T-10, D-112).
    raise SystemExit("run `python -m app.poller_entry`, not `python -m app.poller`")


__all__ = [
    "POLL_CYCLE_PR_CAP",
    "POLL_ERROR_BACKOFF_SECONDS",
    "POLL_MAX_PAGES_PER_CYCLE",
    "PollCursorState",
    "PollCursorStore",
    "PollOutcome",
    "PollingService",
    "RepoPollResult",
    "next_poll_delay_seconds",
    "poll_ignore_reason",
    "verify_schema",
]
