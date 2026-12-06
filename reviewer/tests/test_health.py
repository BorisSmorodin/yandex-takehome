from __future__ import annotations

from app.config import Settings, load_settings
from app.health import NOT_READY, READY
from app.main import create_app
from fastapi.testclient import TestClient

from tests.db_helpers import DatabaseFactory

UNREACHABLE_DSN = "postgresql+asyncpg://reviewer:test-only@127.0.0.1:1/reviewer_test"


def _settings(database_url: str) -> Settings:
    return load_settings(
        {
            "DATABASE_URL": database_url,
            "ALLOWLIST_REPOS": "owner/repo",
        }
    )


def test_healthz_is_liveness_without_database() -> None:
    with TestClient(create_app(_settings(UNREACHABLE_DSN))) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_reports_unavailable_database() -> None:
    with TestClient(create_app(_settings(UNREACHABLE_DSN))) as client:
        response = client.get("/readyz")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == NOT_READY
    assert body["checks"]["database"] == "error"
    assert body["checks"]["migrations"] == "unknown"


def test_readyz_is_ready_with_migrated_database(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == READY
    assert body["checks"] == {
        "config": "ok",
        "allowlist": "ok",
        "database": "ok",
        "migrations": "ok",
    }


def test_readyz_reports_pending_migrations(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database(migrate=False)

    with TestClient(create_app(_settings(database_url))) as client:
        response = client.get("/readyz")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == NOT_READY
    assert body["checks"]["database"] == "ok"
    assert body["checks"]["migrations"] == "pending"


def test_readyz_warns_for_bare_allowlist(postgres_database: DatabaseFactory) -> None:
    database_url = postgres_database()

    with TestClient(
        create_app(
            load_settings({"DATABASE_URL": database_url, "ALLOWLIST_REPOS": "yandex-takehome"})
        )
    ) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == READY
    assert body["checks"]["allowlist"] == "warning"
    assert body["checks"]["database"] == "ok"
    assert body["checks"]["migrations"] == "ok"


def test_readyz_does_not_require_webhook_secret(
    postgres_database: DatabaseFactory,
) -> None:
    database_url = postgres_database()
    settings = load_settings(
        {
            "DATABASE_URL": database_url,
            "ALLOWLIST_REPOS": "owner/repo",
        }
    )

    with TestClient(create_app(settings)) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == READY
    assert body["checks"]["allowlist"] == "ok"
