from __future__ import annotations

import pytest
from app.config import load_settings
from app.db import create_engine


def test_create_engine_requires_database_url() -> None:
    with pytest.raises(RuntimeError, match="DATABASE_URL is required"):
        create_engine(load_settings({}))


def test_create_engine_masks_invalid_database_url() -> None:
    settings = load_settings({"DATABASE_URL": "not-a-valid-url-with-secret"})

    with pytest.raises(RuntimeError, match="DATABASE_URL is invalid") as exc_info:
        create_engine(settings)

    assert "secret" not in str(exc_info.value)
