"""Helpers shared by the test suite."""

from __future__ import annotations

import os

import pytest
from app.config import Settings


def settings_env_field_names() -> set[str]:
    """Lower-case settings field names that map to environment variables."""
    return {name.lower() for name in Settings.model_fields}


def clear_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove all case variants of spec env vars from the process environment."""
    field_names = settings_env_field_names()
    for key in list(os.environ):
        if key.lower() in field_names:
            monkeypatch.delenv(key, raising=False)
