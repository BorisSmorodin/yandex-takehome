from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

DatabaseFactory = Callable[..., str]


def run(coroutine: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coroutine)


async def _fetch_all(
    database_url: str,
    query: str,
    params: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text(query), dict(params or {}))
            return [dict(row._mapping) for row in result]
    finally:
        await engine.dispose()


def fetch_all(
    database_url: str,
    query: str,
    params: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", run(_fetch_all(database_url, query, params)))


async def _execute(
    database_url: str,
    query: str,
    params: Mapping[str, Any] | None = None,
) -> None:
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(query), dict(params or {}))
    finally:
        await engine.dispose()


def execute(database_url: str, query: str, params: Mapping[str, Any] | None = None) -> None:
    run(_execute(database_url, query, params))


async def _fetch_scalar(
    database_url: str,
    query: str,
    params: Mapping[str, Any] | None = None,
) -> Any:
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            result = await connection.execute(text(query), dict(params or {}))
            return result.scalar_one()
    finally:
        await engine.dispose()


def fetch_scalar(
    database_url: str,
    query: str,
    params: Mapping[str, Any] | None = None,
) -> Any:
    return run(_fetch_scalar(database_url, query, params))
