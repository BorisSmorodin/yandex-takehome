"""Structured logging for C components (spec §12.1, T-16, D-131).

The default log sink is one JSON object per line on stdout:

    {"ts": "...", "level": "info", "service": "api", "event": "job_queued",
     "message": "webhook_queued delivery=... repo=...", "run_id": null, ...}

* ``service`` is fixed per process: ``api`` (FastAPI), ``worker`` and
  ``poller`` (see ``configure_logging``). ``publisher`` runs inside the worker
  process, so the worker label covers it.
* ``event`` carries the canonical spec §12.1 event name. Ordinary log lines
  keep ``event: null`` and their previous text in ``message``; the textual
  names (``worker_claimed``, ``executor_published``, ...) are never changed, so
  runbook grep keeps working.
* Only an explicit allowlist of fields reaches the JSON object. Call sites pass
  identifiers, counts and timings; review text, diff/PR content, raw payloads,
  secrets and PII are never passed and would be dropped even if they were.

``LOG_FORMAT=text`` restores the pre-T-16 human-readable format for local
development. The format is a validated setting (``Settings.log_format``), so a
typo fails fast at process start.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Final, Literal, TextIO
from uuid import UUID

ServiceName = Literal["api", "worker", "poller"]

APP_VERSION: Final[str] = "0.1.0"
SPEC_VERSION: Final[str] = "v1"

LOG_FORMAT_JSON: Final[str] = "json"
LOG_FORMAT_TEXT: Final[str] = "text"
LOG_FORMATS: Final[tuple[str, ...]] = (LOG_FORMAT_JSON, LOG_FORMAT_TEXT)

# ``extra`` key used by :func:`log_event`; anything else in a record is ignored.
OBSERVABILITY_EXTRA: Final[str] = "observability"
_HANDLER_MARKER: Final[str] = "_reviewer_observability_handler"
_MAX_FIELD_CHARS: Final[int] = 500
_MAX_EXCEPTION_CHARS: Final[int] = 2000
_URL_CREDENTIALS_RE: Final[re.Pattern[str]] = re.compile(r"(?i)(://)[^/@\s]+@")

# spec §12.1 fields plus a few stable operational identifiers. No free-form
# text field is allowed: a caller cannot smuggle diff/body/PII into the JSON.
LOGGABLE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        # spec §12.1
        "event",
        "run_id",
        "job_id",
        "repo",
        "pr_number",
        "head_sha",
        "trigger",
        "action",
        "status",
        "stage",
        "attempt",
        "queue_wait_ms",
        "checkout_ms",
        "opencode_ms",
        "validation_ms",
        "publication_ms",
        "tokens_input",
        "tokens_output",
        "wall_time_ms",
        "cpu_ms",
        "peak_memory_mb",
        "review_id",
        "review_url",
        "review_complete",
        "incomplete_reason",
        "suspected_injection",
        "redacted_count",
        "dropped_findings",
        "publication_attempts",
        "error_code",
        "error_class",
        "error_message",
        "app_version",
        "spec_version",
        "opencode_version",
        "model",
        "provider_name",
        # Operational identifiers that are not user content.
        "delivery",
        "worker",
        "container",
        "reason",
        "exception",
    }
)

_SERVICE: ServiceName = "api"


def set_service(service: ServiceName) -> None:
    """Set the process service label used by the default JSON formatter."""
    global _SERVICE
    _SERVICE = service


def current_service() -> ServiceName:
    return _SERVICE


def _timestamp(created: float) -> str:
    return (
        datetime.fromtimestamp(created, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _coerce(value: object) -> str | int | float | bool | None:
    """Return a JSON-safe scalar; long strings are truncated, never echoed raw."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, UUID):
        return str(value)
    text = str(value)
    return text[:_MAX_FIELD_CHARS]


class JsonFormatter(logging.Formatter):
    """One JSON object per record with the spec §12.1 base fields."""

    def __init__(self, service: ServiceName | None = None) -> None:
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        extra = record.__dict__.get(OBSERVABILITY_EXTRA)
        event: str | None = None
        fields: Mapping[str, object] = {}
        if isinstance(extra, Mapping):
            raw_event = extra.get("event")
            if isinstance(raw_event, str):
                event = raw_event
            raw_fields = extra.get("fields")
            if isinstance(raw_fields, Mapping):
                fields = raw_fields
        payload: dict[str, object] = {
            "ts": _timestamp(record.created),
            "level": record.levelname.lower(),
            "service": self._service or _SERVICE,
            "event": event,
            "message": record.getMessage(),
        }
        for name, value in fields.items():
            if name not in LOGGABLE_FIELDS:
                continue
            coerced = _coerce(value)
            if coerced is None:
                continue
            payload[name] = coerced
        if record.exc_info is not None:
            payload["exception"] = self.formatException(record.exc_info)[:_MAX_EXCEPTION_CHARS]
        return json.dumps(payload, ensure_ascii=False, sort_keys=False)


class TextFormatter(logging.Formatter):
    """Pre-T-16 human-readable format, kept for local development."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")


def configure_logging(
    service: ServiceName,
    log_format: str,
    *,
    stream: TextIO | None = None,
    level: int = logging.INFO,
) -> None:
    """Install exactly one owned stdout handler on the root logger.

    Only the handler this module created is replaced, so pytest's ``caplog``
    handler (and any other host handler) keeps working. Repeated calls are
    idempotent: a second ``create_app`` does not stack handlers.
    """
    set_service(service)
    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, _HANDLER_MARKER, False):
            root.removeHandler(existing)
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    setattr(handler, _HANDLER_MARKER, True)
    handler.setFormatter(
        JsonFormatter(service) if log_format == LOG_FORMAT_JSON else TextFormatter()
    )
    root.addHandler(handler)
    root.setLevel(level)


def sanitize_error_message(message: object, secrets: Iterable[str] = ()) -> str:
    """Bound and credential-scrub an error message before it becomes a field.

    spec §12.1: ``error_message`` is sanitized and ≤ 500 chars. The same rules
    as checkout/git errors apply here, so a DSN password, a PAT embedded in an
    API error or a ``user:token@host`` URL can never reach the JSON object.
    ``secrets`` are the configured secret values; they are replaced, never
    logged. An empty message yields an empty string, not ``"None"``.
    """
    text = " ".join(str(message).split()) if message is not None else ""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    text = _URL_CREDENTIALS_RE.sub(r"\1***@", text)
    return text[:_MAX_FIELD_CHARS]


def log_event(
    logger: logging.Logger,
    level: int,
    event: str | None,
    message: str,
    *args: object,
    **fields: object,
) -> None:
    """Log ``message`` (unchanged text) with a canonical ``event`` and fields."""
    logger.log(
        level,
        message,
        *args,
        extra={OBSERVABILITY_EXTRA: {"event": event, "fields": dict(fields)}},
    )


def configure_logging_from_env(service: ServiceName) -> None:
    """Configure logging from ``LOG_FORMAT`` before settings are available.

    Used by the local dry-run tool, which parses its own options and only later
    builds a :class:`~app.config.Settings`. Service processes use the validated
    ``Settings.log_format`` instead.
    """
    raw = os.environ.get("LOG_FORMAT", LOG_FORMAT_JSON).strip().lower()
    log_format = raw if raw in LOG_FORMATS else LOG_FORMAT_JSON
    configure_logging(service, log_format)


__all__ = [
    "APP_VERSION",
    "LOGGABLE_FIELDS",
    "LOG_FORMATS",
    "LOG_FORMAT_JSON",
    "LOG_FORMAT_TEXT",
    "OBSERVABILITY_EXTRA",
    "SPEC_VERSION",
    "JsonFormatter",
    "ServiceName",
    "TextFormatter",
    "configure_logging",
    "configure_logging_from_env",
    "current_service",
    "log_event",
    "sanitize_error_message",
    "set_service",
]
