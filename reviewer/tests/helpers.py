"""Helpers shared by the test suite."""

from __future__ import annotations

import os
from typing import Any

import pytest
from app.config import Settings
from app.observability import OBSERVABILITY_EXTRA


def settings_env_field_names() -> set[str]:
    """Lower-case settings field names that map to environment variables."""
    return {name.lower() for name in Settings.model_fields}


def clear_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove all case variants of spec env vars from the process environment."""
    field_names = settings_env_field_names()
    for key in list(os.environ):
        if key.lower() in field_names:
            monkeypatch.delenv(key, raising=False)


def structured_records(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """Return the JSON fields of every record carrying a ``log_event`` payload.

    Each entry is ``{"event": ..., "message": <rendered %-message>, **fields}``,
    i.e. exactly what the JSON formatter would emit (minus ts/level/service).
    This lets caplog-based tests assert on ``event``/fields rather than on the
    formatted line, per D-131, without losing the text check.
    """
    records: list[dict[str, Any]] = []
    for record in caplog.records:
        extra = record.__dict__.get(OBSERVABILITY_EXTRA)
        if not isinstance(extra, dict):
            continue
        fields = extra.get("fields")
        payload: dict[str, Any] = {
            "event": extra.get("event"),
            "message": record.getMessage(),
        }
        if isinstance(fields, dict):
            payload.update(fields)
        records.append(payload)
    return records


def event_names(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [str(record["event"]) for record in structured_records(caplog) if record["event"]]
