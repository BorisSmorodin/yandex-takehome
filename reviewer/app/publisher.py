"""One ``COMMENT`` review publication path (T-8, spec §4.5/§4.6/§8).

The publisher is a component, not the full pipeline: T-9 calls it with a
validated review, the PR diff and the run's ``started_at``/``review_id``. It
performs, in spec §8.2 order:

1. allowlist, PAT, PR state/open/draft/merged and head SHA checks;
2. position validation against the diff (invalid findings are dropped and the
   review becomes incomplete);
3. baseline output safety (hard secrets block; PII is redacted; external URLs,
   instructions/shell, raw JSON and severity tables block);
4. check-then-create: a recorded review id, or a listing of PAT-owner reviews
   on the same commit since ``started_at - 5 minutes``;
5. one POST with ``event=COMMENT``, or exactly one summary-only retry after a
   position-related 422.

It never approves, requests changes, adds an automation note or rewrites text.
The caller (T-9) persists ``review_id``/``published_at`` and maps the result to
the run state.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID

from app.config import Settings
from app.diff_positions import DiffPositions
from app.github import (
    GitHubAuthError,
    GitHubError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubResponseError,
    GitHubTransientError,
    GitHubUnprocessableError,
    PullRequestInfo,
    ReviewCommentInput,
    ReviewInfo,
    ReviewPublicationProvider,
)
from app.metrics import inc_counter
from app.observability import log_event, sanitize_error_message
from app.output_safety import OutputSafety, SafetyBlockReason
from app.review_schema import (
    INCOMPLETE_REASON_PRIORITY,
    MAX_INLINE_FINDINGS,
    Finding,
    IncompleteReason,
    ReviewJson,
)
from app.review_validation import ReviewCaps
from app.webhook_payload import repo_in_allowlist

logger = logging.getLogger(__name__)

LOOKBACK_BEFORE_RUN: Final[timedelta] = timedelta(minutes=5)
# Schema default; kept as a public alias. The effective inline cap comes from
# settings via ReviewCaps (D-133), so this constant is documentation only.
MAX_INLINE_COMMENTS: Final[int] = MAX_INLINE_FINDINGS

# Stable publication failure/skip reasons. They are safe to log and persist.
REASON_AUTH_FAILED: Final[str] = "auth_failed"
REASON_OUTPUT_BLOCKED: Final[str] = "output_blocked"
REASON_PUBLICATION_AMBIGUOUS: Final[str] = "publication_ambiguous"
REASON_PUBLICATION_INVALID: Final[str] = "publication_invalid"
REASON_UNPROCESSABLE: Final[str] = "github_unprocessable"
REASON_RATE_LIMITED: Final[str] = "rate_limited"
REASON_UNAVAILABLE: Final[str] = "github_unavailable"
REASON_REPO_NOT_ALLOWLISTED: Final[str] = "repo_not_allowlisted"
REASON_PR_NOT_OPEN: Final[str] = "pr_not_open"
REASON_PR_DRAFT: Final[str] = "pr_draft"
REASON_PR_MERGED: Final[str] = "pr_merged"
REASON_PR_NOT_FOUND: Final[str] = "pr_not_found"
REASON_HEAD_SHA_CHANGED: Final[str] = "head_sha_changed"


class PublicationStatus(StrEnum):
    """Terminal/retryable publication outcome for T-9."""

    PUBLISHED = "published"
    FAILED = "failed"
    SKIPPED = "skipped"
    SUPERSEDED = "superseded"
    RETRY = "retry"


@dataclass(frozen=True)
class PublicationRequest:
    """Inputs for one publication; contains no secrets."""

    repo_full_name: str
    pr_number: int
    head_sha: str
    review: ReviewJson
    diff: bytes | str
    started_at: datetime
    review_id: int | None = None
    # Run identifier used only for security/audit log correlation (spec §12.1).
    # Optional so publisher unit tests and dry-run callers can omit it.
    run_id: UUID | None = None


@dataclass(frozen=True)
class PublicationResult:
    """Outcome of one publication attempt."""

    status: PublicationStatus
    reason: str | None = None
    error_message: str | None = None
    retry_after_seconds: float | None = None
    review_id: int | None = None
    review_url: str | None = None
    published_at: datetime | None = None
    existing_review: bool = False
    review_complete: bool | None = None
    incomplete_reason: IncompleteReason | None = None
    redacted_count: int = 0
    inline_count: int = 0
    dropped_inline: int = 0
    summary_only: bool = False
    block_reasons: tuple[SafetyBlockReason, ...] = ()


@dataclass(frozen=True)
class _PreparedReview:
    summary: str
    findings: tuple[Finding, ...]
    review_complete: bool
    incomplete_reason: IncompleteReason | None
    redacted_count: int
    dropped_inline: int


@dataclass(frozen=True)
class _LookupResult:
    review: ReviewInfo | None = None
    failure: PublicationResult | None = None


class Publisher:
    """Publish exactly one review, using check-then-create before every POST."""

    def __init__(
        self,
        settings: Settings,
        github: ReviewPublicationProvider,
        *,
        safety: OutputSafety | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._github = github
        self._safety = safety if safety is not None else OutputSafety(settings)
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        # D-133: the publisher repeats the caps as defence in depth. It reads
        # the same configured values as validation; the schema constants stay
        # the absolute maximums through ReviewCaps.normalized().
        self._caps = ReviewCaps.from_settings(settings)

    async def publish(self, request: PublicationRequest) -> PublicationResult:
        repo = request.repo_full_name.strip().lower()
        head_sha = request.head_sha.strip().lower()
        if not repo_in_allowlist(repo, self._settings.allowlist_repos):
            return self._skip(REASON_REPO_NOT_ALLOWLISTED)
        if not self._has_pat():
            return self._failure(REASON_AUTH_FAILED)
        invalid = self._invalid_request(request, repo, head_sha)
        if invalid is not None:
            return invalid

        try:
            pr = await self._github.get_pull_request(repo, request.pr_number)
        except GitHubError as exc:
            return self._github_failure(exc)
        if pr.head_sha.strip().lower() != head_sha:
            return self._superseded(REASON_HEAD_SHA_CHANGED)
        skip_reason = self._pr_skip_reason(pr)
        if skip_reason is not None:
            return self._skip(skip_reason)

        try:
            owner_login = await self._github.get_authenticated_user()
        except GitHubError as exc:
            return self._github_failure(exc, not_found_is_skip=False)
        if not owner_login.strip():
            return self._failure(REASON_AUTH_FAILED)

        prepared = self._prepare_review(request)
        if isinstance(prepared, PublicationResult):
            return prepared

        try:
            lookup = await self._find_existing(
                request,
                repo=repo,
                head_sha=head_sha,
                owner_login=owner_login,
                summary=prepared.summary,
            )
        except GitHubError as exc:
            return self._github_failure(exc)
        if lookup.failure is not None:
            return lookup.failure
        if lookup.review is not None:
            _record_redactions(prepared.redacted_count)
            inc_counter("duplicates_total", {"kind": "review"})
            _log_publication(
                logger,
                logging.INFO,
                "published",
                "publication_existing repo=%s pr=%s head_sha=%s review_id=%s "
                "inline=%s dropped=%s redacted=%s incomplete=%s",
                repo,
                request.pr_number,
                head_sha,
                lookup.review.id,
                len(prepared.findings),
                prepared.dropped_inline,
                prepared.redacted_count,
                prepared.incomplete_reason.value
                if prepared.incomplete_reason is not None
                else "none",
                request=request,
                status="published",
                stage="published_existing",
                review_id=lookup.review.id,
                review_url=lookup.review.html_url,
                review_complete=prepared.review_complete,
                incomplete_reason=_incomplete(prepared.incomplete_reason),
                redacted_count=prepared.redacted_count,
                dropped_findings=prepared.dropped_inline,
            )
            return self._published(
                lookup.review,
                prepared,
                existing_review=True,
                summary_only=not prepared.findings,
            )

        comments = tuple(
            ReviewCommentInput(
                path=finding.path,
                line=finding.line,
                side=finding.side.value,
                body=finding.message,
                start_line=finding.start_line,
                start_side=finding.start_side.value if finding.start_side is not None else None,
            )
            for finding in prepared.findings
        )
        try:
            created = await self._github.create_review(
                repo,
                request.pr_number,
                commit_id=head_sha,
                body=prepared.summary,
                comments=comments,
            )
        except GitHubUnprocessableError as exc:
            if exc.position_related and comments:
                return await self._retry_summary_only(
                    request,
                    repo=repo,
                    head_sha=head_sha,
                    prepared=prepared,
                    dropped_inline=len(comments),
                )
            logger.warning(
                "publication_unprocessable repo=%s pr=%s position_related=%s",
                repo,
                request.pr_number,
                exc.position_related,
            )
            return self._failure(REASON_UNPROCESSABLE, prepared=prepared)
        except GitHubError as exc:
            return self._github_failure(exc, prepared=prepared)

        _record_redactions(prepared.redacted_count)
        _log_publication(
            logger,
            logging.INFO,
            "published",
            "publication_created repo=%s pr=%s head_sha=%s review_id=%s inline=%s "
            "dropped=%s redacted=%s incomplete=%s",
            repo,
            request.pr_number,
            head_sha,
            created.id,
            len(comments),
            prepared.dropped_inline,
            prepared.redacted_count,
            prepared.incomplete_reason.value if prepared.incomplete_reason is not None else "none",
            request=request,
            status="published",
            stage="published",
            review_id=created.id,
            review_url=created.html_url,
            review_complete=prepared.review_complete,
            incomplete_reason=_incomplete(prepared.incomplete_reason),
            redacted_count=prepared.redacted_count,
            dropped_findings=prepared.dropped_inline,
        )
        return self._published(
            created,
            prepared,
            existing_review=False,
            summary_only=not comments,
        )

    def _invalid_request(
        self,
        request: PublicationRequest,
        repo: str,
        head_sha: str,
    ) -> PublicationResult | None:
        review = request.review
        if request.pr_number < 1:
            return self._failure(REASON_PUBLICATION_INVALID)
        if not _is_sha(head_sha):
            return self._failure(REASON_PUBLICATION_INVALID)
        if request.started_at.tzinfo is None:
            return self._failure(REASON_PUBLICATION_INVALID)
        if (
            review.repo != repo
            or review.pr_number != request.pr_number
            or review.head_sha != head_sha
        ):
            return self._failure("review_context_mismatch")
        if len(review.findings) > self._caps.max_findings:
            return self._failure(REASON_PUBLICATION_INVALID)
        if len(review.summary) > self._caps.max_summary_chars:
            return self._failure(REASON_PUBLICATION_INVALID)
        if any(
            len(finding.title) > self._caps.max_finding_title_chars
            or len(finding.message) > self._caps.max_finding_message_chars
            for finding in review.findings
        ):
            return self._failure(REASON_PUBLICATION_INVALID)
        if review.review_complete and review.incomplete_reason is not None:
            return self._failure(REASON_PUBLICATION_INVALID)
        if not review.review_complete and review.incomplete_reason is None:
            return self._failure(REASON_PUBLICATION_INVALID)
        return None

    def _prepare_review(
        self,
        request: PublicationRequest,
    ) -> _PreparedReview | PublicationResult:
        review = request.review
        suspected_injection = review.suspected_injection
        positions = DiffPositions.parse(request.diff)
        valid_findings, dropped = positions.filter_findings(review.findings)
        if len(valid_findings) > self._caps.max_inline_findings:
            # T-7 already applies the cap; fail closed rather than silently
            # changing a review that bypassed validation.
            return self._failure(REASON_PUBLICATION_INVALID)

        reason = review.incomplete_reason
        if dropped:
            reason = _merge_reason(reason, IncompleteReason.INLINE_POSITION_INVALID)
        review_complete = reason is None

        summary_scan = self._safety.scan(
            review.summary,
            suspected_injection=suspected_injection,
        )
        if summary_scan.blocked:
            return self._blocked(
                request,
                summary_scan.reasons,
                review_complete,
                reason,
                suspected_injection=suspected_injection,
                redacted_count=summary_scan.redacted_count,
            )

        redacted_count = summary_scan.redacted_count
        redacted_findings: list[Finding] = []
        block_reasons: list[SafetyBlockReason] = []
        for finding in valid_findings:
            message_scan = self._safety.scan(
                finding.message,
                suspected_injection=suspected_injection,
            )
            redacted_count += message_scan.redacted_count
            if message_scan.blocked:
                block_reasons.extend(message_scan.reasons)
                continue
            redacted_text = message_scan.text
            if redacted_text is None:
                block_reasons.append(SafetyBlockReason.EMPTY_AFTER_REDACTION)
                continue
            redacted_findings.append(finding.model_copy(update={"message": redacted_text}))
        if block_reasons:
            return self._blocked(
                request,
                tuple(dict.fromkeys(block_reasons)),
                review_complete,
                reason,
                suspected_injection=suspected_injection,
                redacted_count=redacted_count,
            )
        if suspected_injection:
            # spec §6.6: even a safe publication of a flagged review emits a
            # security event. No review text or diff content is logged.
            _log_publication(
                logger,
                logging.WARNING,
                "publication_started",
                "publication_injection_suspected run=%s repo=%s pr=%s head_sha=%s "
                "suspected_injection=true block_reasons=none redacted_count=%s",
                _run_id(request),
                request.repo_full_name.strip().lower(),
                request.pr_number,
                request.head_sha.strip().lower(),
                redacted_count,
                request=request,
                status="running",
                stage="injection_suspected",
                suspected_injection=True,
                redacted_count=redacted_count,
            )

        return _PreparedReview(
            summary=summary_scan.text or "",
            findings=tuple(redacted_findings),
            review_complete=review_complete,
            incomplete_reason=reason,
            redacted_count=redacted_count,
            dropped_inline=dropped,
        )

    async def _find_existing(
        self,
        request: PublicationRequest,
        *,
        repo: str,
        head_sha: str,
        owner_login: str,
        summary: str,
    ) -> _LookupResult:
        if request.review_id is not None:
            try:
                recorded = await self._github.get_review(
                    repo,
                    request.pr_number,
                    request.review_id,
                )
            except GitHubNotFoundError:
                recorded = None
            if recorded is not None and recorded.commit_id == head_sha:
                return _LookupResult(review=recorded)

        reviews = await self._github.list_reviews(repo, request.pr_number)
        cutoff = request.started_at - LOOKBACK_BEFORE_RUN
        owner = owner_login.casefold()
        candidates: list[ReviewInfo] = []
        for review in reviews:
            if review.commit_id != head_sha:
                continue
            if (review.user_login or "").casefold() != owner:
                continue
            # Spec §4.5: only reviews submitted at/after started_at - 5 min can
            # be a duplicate of this run. A missing timestamp is not such a
            # review (pending drafts are ignored by this check).
            if review.submitted_at is None:
                continue
            if review.submitted_at < cutoff:
                continue
            candidates.append(review)

        if len(candidates) > 1:
            logger.warning(
                "publication_ambiguous repo=%s pr=%s head_sha=%s candidates=%s",
                repo,
                request.pr_number,
                head_sha,
                len(candidates),
            )
            return _LookupResult(failure=self._failure(REASON_PUBLICATION_AMBIGUOUS))
        if len(candidates) == 1:
            candidate = candidates[0]
            if candidate.body == summary:
                return _LookupResult(review=candidate)
            logger.warning(
                "publication_ambiguous repo=%s pr=%s head_sha=%s reason=body_mismatch",
                repo,
                request.pr_number,
                head_sha,
            )
            return _LookupResult(failure=self._failure(REASON_PUBLICATION_AMBIGUOUS))
        return _LookupResult()

    async def _retry_summary_only(
        self,
        request: PublicationRequest,
        *,
        repo: str,
        head_sha: str,
        prepared: _PreparedReview,
        dropped_inline: int,
    ) -> PublicationResult:
        reason = _merge_reason(
            prepared.incomplete_reason,
            IncompleteReason.INLINE_POSITION_INVALID,
        )
        retry_prepared = _PreparedReview(
            summary=prepared.summary,
            findings=(),
            review_complete=False,
            incomplete_reason=reason,
            redacted_count=prepared.redacted_count,
            dropped_inline=prepared.dropped_inline + dropped_inline,
        )
        logger.info(
            "publication_retry_summary_only repo=%s pr=%s head_sha=%s dropped_inline=%s",
            repo,
            request.pr_number,
            head_sha,
            dropped_inline,
        )
        try:
            created = await self._github.create_review(
                repo,
                request.pr_number,
                commit_id=head_sha,
                body=prepared.summary,
                comments=(),
            )
        except GitHubUnprocessableError:
            return self._failure(REASON_UNPROCESSABLE, prepared=retry_prepared)
        except GitHubError as exc:
            return self._github_failure(exc, prepared=retry_prepared)
        return self._published(
            created,
            retry_prepared,
            existing_review=False,
            summary_only=True,
        )

    def _published(
        self,
        review: ReviewInfo,
        prepared: _PreparedReview,
        *,
        existing_review: bool,
        summary_only: bool,
    ) -> PublicationResult:
        inc_counter("publication_total", {"result": "published"})
        published_at = review.submitted_at or self._now()
        return PublicationResult(
            status=PublicationStatus.PUBLISHED,
            review_id=review.id,
            review_url=review.html_url,
            published_at=published_at,
            existing_review=existing_review,
            review_complete=prepared.review_complete,
            incomplete_reason=prepared.incomplete_reason,
            redacted_count=prepared.redacted_count,
            inline_count=len(prepared.findings),
            dropped_inline=prepared.dropped_inline,
            summary_only=summary_only,
        )

    def _blocked(
        self,
        request: PublicationRequest,
        reasons: Sequence[SafetyBlockReason],
        review_complete: bool,
        incomplete_reason: IncompleteReason | None,
        *,
        suspected_injection: bool,
        redacted_count: int,
    ) -> PublicationResult:
        stable = tuple(dict.fromkeys(reasons))
        inc_counter("publication_total", {"result": "failed"})
        for reason in stable:
            inc_counter("blocked_total", {"reason": reason.value})
        _record_redactions(redacted_count)
        _log_publication(
            logger,
            logging.WARNING,
            "failed",
            "publication_blocked run=%s repo=%s pr=%s head_sha=%s suspected_injection=%s "
            "block_reasons=%s redacted_count=%s",
            _run_id(request),
            request.repo_full_name.strip().lower(),
            request.pr_number,
            request.head_sha.strip().lower(),
            str(suspected_injection).lower(),
            ",".join(reason.value for reason in stable),
            redacted_count,
            request=request,
            status="failed",
            stage="output_blocked",
            error_code=REASON_OUTPUT_BLOCKED,
            error_message=self._safe_error(REASON_OUTPUT_BLOCKED),
            suspected_injection=suspected_injection,
            redacted_count=redacted_count,
            review_complete=review_complete,
            incomplete_reason=_incomplete(incomplete_reason),
        )
        return PublicationResult(
            status=PublicationStatus.FAILED,
            reason=REASON_OUTPUT_BLOCKED,
            error_message=REASON_OUTPUT_BLOCKED,
            review_complete=review_complete,
            incomplete_reason=incomplete_reason,
            redacted_count=redacted_count,
            block_reasons=stable,
        )

    def _github_failure(
        self,
        exc: GitHubError,
        *,
        prepared: _PreparedReview | None = None,
        not_found_is_skip: bool = True,
    ) -> PublicationResult:
        if isinstance(exc, GitHubAuthError):
            return self._failure(REASON_AUTH_FAILED, prepared=prepared)
        if isinstance(exc, GitHubRateLimitError):
            return self._retry(REASON_RATE_LIMITED, exc.retry_after_seconds)
        if isinstance(exc, GitHubTransientError):
            return self._retry(REASON_UNAVAILABLE, None)
        if isinstance(exc, GitHubNotFoundError):
            if not_found_is_skip:
                return self._skip(REASON_PR_NOT_FOUND)
            return self._failure(exc.code, prepared=prepared, message=str(exc))
        if isinstance(exc, GitHubUnprocessableError):
            return self._failure(REASON_UNPROCESSABLE, prepared=prepared, message=str(exc))
        if isinstance(exc, GitHubResponseError):
            return self._failure(exc.code, prepared=prepared, message=str(exc))
        return self._failure("github_error", prepared=prepared, message=str(exc))

    def _failure(
        self,
        reason: str,
        *,
        prepared: _PreparedReview | None = None,
        message: str | None = None,
    ) -> PublicationResult:
        inc_counter("publication_total", {"result": "failed"})
        safe_message = self._safe_error(message or reason)
        log_event(
            logger,
            logging.WARNING,
            "failed",
            "publication_failed reason=%s",
            reason,
            status="failed",
            stage="publication_failed",
            error_code=reason,
            error_message=safe_message,
            reason=reason,
        )
        return PublicationResult(
            status=PublicationStatus.FAILED,
            reason=reason,
            error_message=reason,
            review_complete=prepared.review_complete if prepared is not None else None,
            incomplete_reason=prepared.incomplete_reason if prepared is not None else None,
            redacted_count=prepared.redacted_count if prepared is not None else 0,
            inline_count=len(prepared.findings) if prepared is not None else 0,
            dropped_inline=prepared.dropped_inline if prepared is not None else 0,
            summary_only=prepared is not None and not prepared.findings,
        )

    def _retry(self, reason: str, retry_after: float | None) -> PublicationResult:
        inc_counter("publication_total", {"result": "retry"})
        inc_counter("retries_total", {"reason": reason})
        log_event(
            logger,
            logging.WARNING,
            "failed",
            "publication_retry reason=%s retry_after=%s",
            reason,
            retry_after,
            status="retry",
            stage="publication_retry",
            error_code=reason,
            error_message=self._safe_error(reason),
        )
        return PublicationResult(
            status=PublicationStatus.RETRY,
            reason=reason,
            error_message=reason,
            retry_after_seconds=retry_after,
        )

    def _skip(self, reason: str) -> PublicationResult:
        inc_counter("publication_total", {"result": "skipped"})
        log_event(
            logger,
            logging.INFO,
            "skipped",
            "publication_skipped reason=%s",
            reason,
            status="skipped",
            stage="publication_skipped",
            reason=reason,
        )
        return PublicationResult(
            status=PublicationStatus.SKIPPED,
            reason=reason,
            error_message=reason,
        )

    def _superseded(self, reason: str) -> PublicationResult:
        inc_counter("publication_total", {"result": "superseded"})
        log_event(
            logger,
            logging.INFO,
            "superseded",
            "publication_superseded reason=%s",
            reason,
            status="superseded",
            stage="publication_superseded",
            reason=reason,
        )
        return PublicationResult(
            status=PublicationStatus.SUPERSEDED,
            reason=reason,
            error_message=reason,
        )

    def _has_pat(self) -> bool:
        pat = self._settings.github_pat
        return pat is not None and bool(pat.get_secret_value().strip())

    def _secret_values(self) -> tuple[str, ...]:
        """Configured secret values, used only to scrub error fields (never logged)."""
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
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @staticmethod
    def _pr_skip_reason(pr: PullRequestInfo) -> str | None:
        if pr.state != "open":
            return REASON_PR_NOT_OPEN
        if pr.merged:
            return REASON_PR_MERGED
        if pr.draft:
            return REASON_PR_DRAFT
        return None


def _merge_reason(
    existing: IncompleteReason | None,
    new: IncompleteReason,
) -> IncompleteReason:
    candidates = [reason for reason in (existing, new) if reason is not None]
    return min(candidates, key=INCOMPLETE_REASON_PRIORITY.index)


def _incomplete(reason: IncompleteReason | None) -> str | None:
    return reason.value if reason is not None else None


def _record_redactions(count: int) -> None:
    for _ in range(max(count, 0)):
        inc_counter("redactions_total", {"kind": "pii"})


def _log_publication(
    logger: logging.Logger,
    level: int,
    event: str | None,
    message: str,
    *args: object,
    request: PublicationRequest,
    **fields: object,
) -> None:
    """Log a publication event with the spec §12.1 identity fields filled in."""
    payload: dict[str, object] = {
        "run_id": request.run_id,
        "repo": request.repo_full_name.strip().lower(),
        "pr_number": request.pr_number,
        "head_sha": request.head_sha.strip().lower(),
    }
    payload.update(fields)
    log_event(logger, level, event, message, *args, **payload)


def _is_sha(value: str) -> bool:
    return len(value) == 40 and all(character in "0123456789abcdef" for character in value)


def _run_id(request: PublicationRequest) -> str:
    """Correlation id for security events; ``-`` keeps plain-text logs stable."""
    return str(request.run_id) if request.run_id is not None else "-"


__all__ = [
    "LOOKBACK_BEFORE_RUN",
    "MAX_INLINE_COMMENTS",
    "PublicationRequest",
    "PublicationResult",
    "PublicationStatus",
    "Publisher",
]
