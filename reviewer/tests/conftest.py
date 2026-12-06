from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator

import pytest
from app.migrations import upgrade
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.db_helpers import DatabaseFactory
from tests.helpers import clear_settings_env


@pytest.fixture(autouse=True)
def _clean_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove spec env vars in any case so tests are independent from the shell."""
    clear_settings_env(monkeypatch)


def _run_admin_statement(url: URL, statement: str) -> None:
    async def run() -> None:
        engine = create_async_engine(
            url,
            isolation_level="AUTOCOMMIT",
            poolclass=NullPool,
        )
        try:
            async with engine.connect() as connection:
                await connection.execute(text(statement))
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.fixture(scope="session")
def test_database_dsn() -> str:
    """PostgreSQL admin DSN for integration tests.

    ``TEST_DATABASE_URL`` must point to a database whose name ends with
    ``_test``. Each test creates a throwaway database named
    ``<dsn_database>_<hex>`` and drops only that database afterwards.
    """
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("TEST_DATABASE_URL is not set; PostgreSQL integration tests skipped")

    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg":
        pytest.fail("TEST_DATABASE_URL must use the postgresql+asyncpg driver")
    if not url.database or not url.database.endswith("_test"):
        pytest.fail("TEST_DATABASE_URL must point to a database name ending with '_test'")
    return dsn


@pytest.fixture
def postgres_database(test_database_dsn: str) -> Iterator[DatabaseFactory]:
    """Create isolated databases and drop them after the test."""
    base = make_url(test_database_dsn)
    admin_url = base.set(database="postgres")
    created: list[URL] = []

    def create(*, migrate: bool = True) -> str:
        assert base.database is not None
        name = f"{base.database}_{uuid.uuid4().hex[:10]}"
        _run_admin_statement(admin_url, f'CREATE DATABASE "{name}"')
        url = base.set(database=name)
        created.append(url)
        if migrate:
            upgrade(url.render_as_string(hide_password=False))
        return url.render_as_string(hide_password=False)

    yield create

    for url in reversed(created):
        assert url.database is not None
        _run_admin_statement(admin_url, f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)')
