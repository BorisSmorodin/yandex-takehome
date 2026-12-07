"""Structured JSON logging (spec §12.1, T-16, D-131).

The default sink is one JSON object per line. These tests pin the shape, the
canonical event vocabulary and the redaction guarantee: a secret/PII/diff/body
value can never appear in any JSON field, because the formatter only copies an
allowlisted set of operation fields.
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from uuid import uuid4

import pytest
from app.observability import (
    APP_VERSION,
    LOGGABLE_FIELDS,
    SPEC_VERSION,
    JsonFormatter,
    TextFormatter,
    configure_logging,
    log_event,
    set_service,
)


@pytest.fixture(autouse=True)
def _restore_service() -> Iterator[None]:
    yield
    # Other tests rely on the default api label; keep the module state clean.
    set_service("api")
    # Drop the handler this module installed so it never captures another test.
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_reviewer_observability_handler", False):
            root.removeHandler(handler)


def _capture(log_format: str, service: str = "worker") -> io.StringIO:
    stream = io.StringIO()
    configure_logging(service, log_format, stream=stream, level=logging.DEBUG)  # type: ignore[arg-type]
    return stream


def _records(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_json_log_has_base_fields_and_event() -> None:
    stream = _capture("json", service="worker")
    logger = logging.getLogger("tests.observability")
    run_id = uuid4()

    log_event(
        logger,
        logging.INFO,
        "run_started",
        "executor_started run=%s repo=%s",
        run_id,
        "owner/repo",
        run_id=run_id,
        repo="owner/repo",
        app_version=APP_VERSION,
        spec_version=SPEC_VERSION,
        tokens_input=12,
    )

    (record,) = _records(stream)
    assert record["level"] == "info"
    assert record["service"] == "worker"
    assert record["event"] == "run_started"
    assert record["message"] == f"executor_started run={run_id} repo=owner/repo"
    assert record["run_id"] == str(run_id)
    assert record["repo"] == "owner/repo"
    assert record["app_version"] == APP_VERSION
    assert record["spec_version"] == SPEC_VERSION
    assert record["tokens_input"] == 12
    assert isinstance(record["ts"], str)
    assert record["ts"].endswith("Z")


def test_ordinary_log_line_keeps_text_in_message_without_event() -> None:
    """Runbook grep on the textual name must keep working (D-131)."""
    stream = _capture("json")
    logging.getLogger("tests.observability").info("worker_claimed job=%s", "job-1")

    (record,) = _records(stream)
    assert record["event"] is None
    assert record["message"] == "worker_claimed job=job-1"


def test_service_label_differs_per_process() -> None:
    for service in ("api", "worker", "poller"):
        stream = _capture("json", service=service)
        logging.getLogger("tests.observability").info("hello")
        (record,) = _records(stream)
        assert record["service"] == service


def test_unknown_fields_are_dropped() -> None:
    stream = _capture("json")
    log_event(
        logging.getLogger("tests.observability"),
        logging.INFO,
        "job_queued",
        "webhook_queued",
        diff="diff --git a/x b/x SECRET-LINE",
        body="PR BODY SHOULD NEVER LEAK",
        not_allowed="value",
    )

    (record,) = _records(stream)
    serialized = json.dumps(record)
    assert "SECRET-LINE" not in serialized
    assert "PR BODY" not in serialized
    assert "not_allowed" not in record


def test_fields_are_allowlisted() -> None:
    # A regression that lets arbitrary fields through would break spec §12.1.
    assert "event" in LOGGABLE_FIELDS
    assert "model" in LOGGABLE_FIELDS
    assert "provider_name" in LOGGABLE_FIELDS
    assert "diff" not in LOGGABLE_FIELDS
    assert "body" not in LOGGABLE_FIELDS
    assert "summary" not in LOGGABLE_FIELDS


def test_long_string_field_is_truncated() -> None:
    stream = _capture("json")
    log_event(
        logging.getLogger("tests.observability"),
        logging.INFO,
        "failed",
        "failed",
        error_message="x" * 5000,
    )
    (record,) = _records(stream)
    assert isinstance(record["error_message"], str)
    assert len(record["error_message"]) <= 500


def test_text_format_matches_legacy_layout() -> None:
    stream = _capture("text", service="api")
    logging.getLogger("tests.observability").warning("legacy %s line", "plain")

    line = stream.getvalue().strip()
    assert "legacy plain line" in line
    assert "WARNING" in line
    assert not line.lstrip().startswith("{")


def test_formatters_are_selectable_independently() -> None:
    assert isinstance(JsonFormatter("api"), JsonFormatter)
    assert "plain" in TextFormatter().format(
        logging.LogRecord("x", logging.INFO, __file__, 1, "plain", None, None),
    )


def test_repeated_configure_does_not_stack_handlers() -> None:
    stream = _capture("json")
    configure_logging("worker", "json", stream=stream)
    logging.getLogger("tests.observability").info("single")
    records = _records(stream)
    # One emission, not one per configure call.
    assert len([r for r in records if r["message"] == "single"]) == 1
