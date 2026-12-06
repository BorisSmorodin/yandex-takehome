"""Health and readiness checks for the C application."""

from __future__ import annotations

import asyncio
from typing import Final, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.db import DB_CONNECT_TIMEOUT_SECONDS
from app.migrations import current_revision, head_revision

READINESS_TIMEOUT_SECONDS = DB_CONNECT_TIMEOUT_SECONDS + 1.0

READY: Final[Literal["ready"]] = "ready"
NOT_READY: Final[Literal["not_ready"]] = "not_ready"
WARNING: Final[Literal["warning"]] = "warning"

# A warning is informative and does not block readiness (polling-only W1 may
# run without the webhook secret or with an easy-to-spot bare allowlist).
READY_CHECK_STATUSES: Final[frozenset[str]] = frozenset({"ok", WARNING})


def _allowlist_status(settings: Settings) -> str:
    """Report a bare-only allowlist as a non-blocking warning.

    A bare entry such as the spec default ``yandex-takehome`` never matches a
    full ``owner/name``; the app would silently ignore every PR. Live setups
    must use a full lower-case entry, but polling-only readiness should not be
    blocked just because the operator kept the spec default locally.
    """
    if not settings.allowlist_repos:
        return "error"
    if any("/" in entry for entry in settings.allowlist_repos):
        return "ok"
    return WARNING


async def readiness_checks(engine: AsyncEngine, settings: Settings) -> dict[str, str]:
    """Return non-sensitive readiness details for ``GET /readyz``.

    The database DSN, SQL errors and secrets are never included in the result.
    """
    checks: dict[str, str] = {
        "config": "ok",
        "allowlist": _allowlist_status(settings),
        "database": "error",
        "migrations": "unknown",
    }

    try:
        async with asyncio.timeout(READINESS_TIMEOUT_SECONDS):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
                checks["database"] = "ok"
                current = await connection.run_sync(current_revision)
                checks["migrations"] = "ok" if current == head_revision() else "pending"
    except Exception:  # readiness must not leak DB errors
        return checks

    return checks


def is_ready(checks: dict[str, str]) -> bool:
    return all(status in READY_CHECK_STATUSES for status in checks.values())
