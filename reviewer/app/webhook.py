"""GitHub webhook intake for pull request events (spec §4.1).

The handler validates the raw body before parsing it, verifies the HMAC
signature with a timing-safe comparison, applies the PR filters and only then
enqueues a job. The raw payload is never logged or persisted.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
from hmac import compare_digest
from typing import Final

from fastapi import HTTPException, Request, Response
from pydantic import ValidationError
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import ClientDisconnect

from app.config import Settings
from app.metrics import inc_counter
from app.models import DeliveryStatus, Trigger
from app.observability import log_event
from app.queue import EnqueueOutcome, QueueService
from app.webhook_payload import (
    MAX_ACTION_CHARS,
    SUPPORTED_ACTIONS,
    WebhookPayload,
    evaluate_pull_request,
)

logger = logging.getLogger(__name__)

SIGNATURE_HEADER: Final[str] = "x-hub-signature-256"
EVENT_HEADER: Final[str] = "x-github-event"
DELIVERY_HEADER: Final[str] = "x-github-delivery"
SIGNATURE_PREFIX: Final[str] = "sha256="

MAX_EVENT_HEADER_CHARS: Final[int] = 64
MAX_DELIVERY_HEADER_CHARS: Final[int] = 128

# The GitHub ACK budget is 10 seconds (spec §2.4). The DB operation gets a
# smaller budget so a slow/unavailable PostgreSQL produces a fast 503.
WEBHOOK_DB_TIMEOUT_SECONDS: Final[float] = 8.0
WEBHOOK_DELIVERY_CHECK_TIMEOUT_SECONDS: Final[float] = 1.0
WEBHOOK_AUDIT_TIMEOUT_SECONDS: Final[float] = 2.0

_HEADER_VALUE_RE: Final[re.Pattern[str]] = re.compile(r"^[\x21-\x7e]+$")
_SIGNATURE_VALUE_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")


class WebhookRequestError(Exception):
    """A client-side webhook error with a safe, stable error code."""

    status_code: int
    code: str

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


class PayloadTooLargeError(WebhookRequestError):
    def __init__(self) -> None:
        super().__init__(413, "payload_too_large")


class InvalidSignatureError(WebhookRequestError):
    def __init__(self) -> None:
        super().__init__(401, "invalid_signature")


class MalformedWebhookError(WebhookRequestError):
    def __init__(self, code: str) -> None:
        super().__init__(400, code)


def _reject(reason: str, *, level: int) -> None:
    """Count and log one rejected delivery with a stable code only."""
    inc_counter("webhook_total", {"result": "rejected"})
    log_event(
        logger,
        level,
        "failed",
        f"webhook_rejected reason={reason}",
        error_code=reason,
        status="rejected",
    )


async def read_limited_body(request: Request, max_bytes: int) -> bytes:
    """Read the raw request body without allowing it to exceed ``max_bytes``.

    ``Content-Length`` is only a fast path; a chunked body is still counted
    while it is streamed, so a missing or lying header cannot bypass the limit.
    """
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise MalformedWebhookError("invalid_content_length") from exc
        if declared < 0:
            raise MalformedWebhookError("invalid_content_length")
        if declared > max_bytes:
            raise PayloadTooLargeError()

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError()
        chunks.append(chunk)
    return b"".join(chunks)


def _require_header(request: Request, name: str, max_length: int) -> str:
    value = request.headers.get(name)
    if value is None or not value:
        raise MalformedWebhookError(f"missing_{name.replace('-', '_')}")
    if len(value) > max_length or _HEADER_VALUE_RE.fullmatch(value) is None:
        raise MalformedWebhookError(f"invalid_{name.replace('-', '_')}")
    return value


def verify_signature(secret: str, body: bytes, header: str | None) -> None:
    """Verify ``X-Hub-Signature-256`` using a timing-safe comparison."""
    if header is None or not header.startswith(SIGNATURE_PREFIX):
        raise InvalidSignatureError()

    provided = header[len(SIGNATURE_PREFIX) :]
    if _SIGNATURE_VALUE_RE.fullmatch(provided) is None:
        raise InvalidSignatureError()

    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if not compare_digest(expected, provided):
        raise InvalidSignatureError()


def _parse_json_object(body: bytes) -> dict[str, object]:
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MalformedWebhookError("malformed_payload") from exc
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise MalformedWebhookError("malformed_payload") from exc
    if not isinstance(data, dict):
        raise MalformedWebhookError("malformed_payload")
    return data


async def _audit_delivery(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    delivery_id: str,
    event: str,
    action: str | None,
    repo_full_name: str | None,
    pr_number: int | None,
    error_code: str,
    status: DeliveryStatus = DeliveryStatus.IGNORED,
) -> bool | None:
    """Best-effort audit of an ignored or rejected delivery.

    Returns ``True`` when the row was inserted, ``False`` when the id already
    existed (a replay/race), and ``None`` when the audit write failed. The
    response for an ignored event is defined by spec as 204 and must not depend
    on the queue; for 400 responses the caller can turn ``False`` into 204.
    """
    service = QueueService(session_factory, settings)
    try:
        async with asyncio.timeout(WEBHOOK_AUDIT_TIMEOUT_SECONDS):
            return await service.record_delivery(
                delivery_id=delivery_id,
                event=event,
                action=action,
                repo_full_name=repo_full_name,
                pr_number=pr_number,
                status=status,
                error_code=error_code,
            )
    except (OperationalError, InterfaceError, TimeoutError, OSError) as exc:
        logger.warning(
            "webhook_audit_failed delivery=%s error_type=%s",
            delivery_id,
            type(exc).__name__,
        )
        return None


async def _delivery_already_recorded(
    service: QueueService,
    delivery_id: str,
) -> bool:
    """Check delivery idempotency after HMAC and before payload parsing."""
    try:
        async with asyncio.timeout(WEBHOOK_DELIVERY_CHECK_TIMEOUT_SECONDS):
            return await service.delivery_exists(delivery_id)
    except (OperationalError, InterfaceError, TimeoutError, OSError) as exc:
        logger.warning(
            "webhook_delivery_check_failed delivery=%s error_type=%s",
            delivery_id,
            type(exc).__name__,
        )
        return False


async def handle_webhook(request: Request, settings: Settings) -> Response:
    """Handle one GitHub webhook delivery and return the spec status code."""
    secret = settings.github_webhook_secret
    if secret is None or not secret.get_secret_value().strip():
        _reject("secret_not_configured", level=logging.ERROR)
        raise HTTPException(status_code=503, detail="webhook_not_configured")

    session_factory = getattr(request.app.state, "session_factory", None)
    if session_factory is None:
        _reject("queue_unavailable", level=logging.ERROR)
        raise HTTPException(status_code=503, detail="queue_unavailable")

    try:
        body = await read_limited_body(request, settings.max_webhook_bytes)
        event = _require_header(request, EVENT_HEADER, MAX_EVENT_HEADER_CHARS)
        delivery_id = _require_header(
            request,
            DELIVERY_HEADER,
            MAX_DELIVERY_HEADER_CHARS,
        )
        verify_signature(
            secret.get_secret_value(),
            body,
            request.headers.get(SIGNATURE_HEADER),
        )
    except PayloadTooLargeError as exc:
        _reject("payload_too_large", level=logging.WARNING)
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from None
    except ClientDisconnect:
        _reject("client_disconnect", level=logging.WARNING)
        raise HTTPException(status_code=400, detail="client_disconnect") from None
    except InvalidSignatureError as exc:
        _reject("invalid_signature", level=logging.WARNING)
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from None
    except MalformedWebhookError as exc:
        _reject(exc.code, level=logging.WARNING)
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from None

    service = QueueService(session_factory, settings)

    log_event(
        logger,
        logging.INFO,
        "webhook_received",
        "webhook_received delivery=%s event=%s",
        delivery_id,
        event,
        delivery=delivery_id,
        trigger=Trigger.WEBHOOK.value,
        status="received",
    )

    if await _delivery_already_recorded(service, delivery_id):
        inc_counter("webhook_total", {"result": "duplicate"})
        inc_counter("duplicates_total", {"kind": "webhook_delivery"})
        log_event(
            logger,
            logging.INFO,
            "skipped",
            "webhook_duplicate_delivery delivery=%s",
            delivery_id,
            delivery=delivery_id,
            status="skipped",
            reason="duplicate_delivery",
        )
        return Response(status_code=204)

    if not settings.processing_enabled:
        inc_counter("webhook_total", {"result": "ignored"})
        log_event(
            logger,
            logging.INFO,
            "skipped",
            "webhook_ignored reason=processing_disabled delivery=%s event=%s",
            delivery_id,
            event,
            delivery=delivery_id,
            status="skipped",
            reason="processing_disabled",
        )
        await _audit_delivery(
            session_factory,
            settings,
            delivery_id=delivery_id,
            event=event,
            action=None,
            repo_full_name=None,
            pr_number=None,
            error_code="processing_disabled",
        )
        return Response(status_code=204)

    if event != "pull_request":
        inc_counter("webhook_total", {"result": "ignored"})
        log_event(
            logger,
            logging.INFO,
            "skipped",
            "webhook_ignored reason=event_not_supported delivery=%s event=%s",
            delivery_id,
            event,
            delivery=delivery_id,
            status="skipped",
            reason="event_not_supported",
        )
        await _audit_delivery(
            session_factory,
            settings,
            delivery_id=delivery_id,
            event=event,
            action=None,
            repo_full_name=None,
            pr_number=None,
            error_code="event_not_supported",
        )
        return Response(status_code=204)

    try:
        data = _parse_json_object(body)
    except MalformedWebhookError:
        inc_counter("webhook_total", {"result": "rejected"})
        log_event(
            logger,
            logging.WARNING,
            "failed",
            "webhook_rejected reason=malformed_payload delivery=%s event=%s",
            delivery_id,
            event,
            delivery=delivery_id,
            status="rejected",
            error_code="malformed_payload",
        )
        inserted = await _audit_delivery(
            session_factory,
            settings,
            delivery_id=delivery_id,
            event=event,
            action=None,
            repo_full_name=None,
            pr_number=None,
            error_code="malformed_payload",
            status=DeliveryStatus.ERROR,
        )
        if inserted is False:
            return Response(status_code=204)
        raise HTTPException(status_code=400, detail="malformed_payload") from None

    action_value = data.get("action")
    if (
        not isinstance(action_value, str)
        or not action_value
        or len(action_value) > MAX_ACTION_CHARS
    ):
        inc_counter("webhook_total", {"result": "rejected"})
        log_event(
            logger,
            logging.WARNING,
            "failed",
            "webhook_rejected reason=malformed_payload delivery=%s event=%s",
            delivery_id,
            event,
            delivery=delivery_id,
            status="rejected",
            error_code="malformed_payload",
        )
        inserted = await _audit_delivery(
            session_factory,
            settings,
            delivery_id=delivery_id,
            event=event,
            action=None,
            repo_full_name=None,
            pr_number=None,
            error_code="malformed_payload",
            status=DeliveryStatus.ERROR,
        )
        if inserted is False:
            return Response(status_code=204)
        raise HTTPException(status_code=400, detail="malformed_payload")

    if action_value not in SUPPORTED_ACTIONS:
        inc_counter("webhook_total", {"result": "ignored"})
        log_event(
            logger,
            logging.INFO,
            "skipped",
            "webhook_ignored reason=action_not_supported delivery=%s action=%r",
            delivery_id,
            action_value,
            delivery=delivery_id,
            status="skipped",
            action=action_value,
            reason="action_not_supported",
        )
        await _audit_delivery(
            session_factory,
            settings,
            delivery_id=delivery_id,
            event=event,
            action=action_value,
            repo_full_name=None,
            pr_number=None,
            error_code="action_not_supported",
        )
        return Response(status_code=204)

    try:
        payload = WebhookPayload.model_validate(data)
    except ValidationError:
        inc_counter("webhook_total", {"result": "rejected"})
        log_event(
            logger,
            logging.WARNING,
            "failed",
            "webhook_rejected reason=malformed_payload delivery=%s event=%s action=%r",
            delivery_id,
            event,
            action_value,
            delivery=delivery_id,
            status="rejected",
            action=action_value,
            error_code="malformed_payload",
        )
        inserted = await _audit_delivery(
            session_factory,
            settings,
            delivery_id=delivery_id,
            event=event,
            action=action_value,
            repo_full_name=None,
            pr_number=None,
            error_code="malformed_payload",
            status=DeliveryStatus.ERROR,
        )
        if inserted is False:
            return Response(status_code=204)
        raise HTTPException(status_code=400, detail="malformed_payload") from None

    decision = evaluate_pull_request(payload, settings.allowlist_repos)
    if decision.accepted is None:
        reason = decision.reason.value if decision.reason is not None else "ignored"
        inc_counter("webhook_total", {"result": "ignored"})
        log_event(
            logger,
            logging.INFO,
            "skipped",
            "webhook_ignored reason=%s delivery=%s repo=%s pr=%s action=%s",
            reason,
            delivery_id,
            payload.repository.full_name,
            payload.pr_number,
            payload.action,
            delivery=delivery_id,
            repo=payload.repository.full_name,
            pr_number=payload.pr_number,
            action=payload.action,
            status="skipped",
            reason=reason,
        )
        await _audit_delivery(
            session_factory,
            settings,
            delivery_id=delivery_id,
            event=event,
            action=payload.action,
            repo_full_name=payload.repository.full_name,
            pr_number=payload.pr_number,
            error_code=reason,
        )
        return Response(status_code=204)

    accepted = decision.accepted
    try:
        async with asyncio.timeout(WEBHOOK_DB_TIMEOUT_SECONDS):
            result = await service.enqueue(
                repo_full_name=accepted.repo_full_name,
                pr_number=accepted.pr_number,
                head_sha=accepted.head_sha,
                trigger=Trigger.WEBHOOK,
                event_action=accepted.action,
                delivery_id=delivery_id,
                event=event,
            )
    except (OperationalError, InterfaceError, TimeoutError, OSError) as exc:
        inc_counter("webhook_total", {"result": "error"})
        log_event(
            logger,
            logging.WARNING,
            "failed",
            "webhook_queue_unavailable delivery=%s repo=%s pr=%s error_type=%s",
            delivery_id,
            accepted.repo_full_name,
            accepted.pr_number,
            type(exc).__name__,
            delivery=delivery_id,
            repo=accepted.repo_full_name,
            pr_number=accepted.pr_number,
            status="error",
            error_code="queue_unavailable",
            error_class=type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail="queue_unavailable") from exc

    if result.outcome == EnqueueOutcome.QUEUED:
        inc_counter("webhook_total", {"result": "queued"})
        log_event(
            logger,
            logging.INFO,
            "job_queued",
            "webhook_queued delivery=%s job=%s repo=%s pr=%s action=%s available_at=%s",
            delivery_id,
            result.job_id,
            accepted.repo_full_name,
            accepted.pr_number,
            accepted.action.value,
            result.available_at.isoformat() if result.available_at is not None else None,
            delivery=delivery_id,
            job_id=result.job_id,
            repo=accepted.repo_full_name,
            pr_number=accepted.pr_number,
            head_sha=accepted.head_sha,
            trigger=Trigger.WEBHOOK.value,
            action=accepted.action.value,
            status="queued",
        )
        return Response(status_code=202)

    if result.outcome == EnqueueOutcome.DUPLICATE_DELIVERY:
        inc_counter("webhook_total", {"result": "duplicate"})
        inc_counter("duplicates_total", {"kind": "webhook_delivery"})
        log_event(
            logger,
            logging.INFO,
            "skipped",
            "webhook_duplicate_delivery delivery=%s repo=%s pr=%s",
            delivery_id,
            accepted.repo_full_name,
            accepted.pr_number,
            delivery=delivery_id,
            repo=accepted.repo_full_name,
            pr_number=accepted.pr_number,
            status="skipped",
            reason="duplicate_delivery",
        )
        return Response(status_code=204)

    if result.outcome == EnqueueOutcome.DEDUPLICATED:
        inc_counter("webhook_total", {"result": "duplicate"})
        inc_counter("duplicates_total", {"kind": "job"})
        log_event(
            logger,
            logging.INFO,
            "skipped",
            "webhook_deduplicated delivery=%s job=%s status=%s repo=%s pr=%s",
            delivery_id,
            result.job_id,
            result.job_status,
            accepted.repo_full_name,
            accepted.pr_number,
            delivery=delivery_id,
            job_id=result.job_id,
            repo=accepted.repo_full_name,
            pr_number=accepted.pr_number,
            status="skipped",
            reason="job_exists",
        )
        return Response(status_code=204)

    if result.outcome == EnqueueOutcome.DAILY_LIMIT:
        inc_counter("webhook_total", {"result": "daily_limit"})
        log_event(
            logger,
            logging.WARNING,
            "skipped",
            "webhook_daily_limit delivery=%s job=%s repo=%s pr=%s",
            delivery_id,
            result.job_id,
            accepted.repo_full_name,
            accepted.pr_number,
            delivery=delivery_id,
            job_id=result.job_id,
            repo=accepted.repo_full_name,
            pr_number=accepted.pr_number,
            status="skipped",
            reason="daily_run_limit",
        )
        return Response(status_code=204)

    raise RuntimeError(f"unexpected enqueue outcome: {result.outcome}")
