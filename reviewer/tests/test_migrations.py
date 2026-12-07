from __future__ import annotations

from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from app.migrations import downgrade, head_revision, upgrade
from app.models import Base
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.db_helpers import DatabaseFactory, execute, fetch_all, fetch_scalar, run

JOBS_COLUMNS = {
    "id",
    "dedup_key",
    "repo_full_name",
    "pr_number",
    "head_sha",
    "purpose",
    "trigger",
    "event_action",
    "delivery_id",
    "status",
    "available_at",
    "transient_attempts",
    "repair_attempts",
    "dead_letter",
    "locked_by",
    "locked_at",
    "lease_expires_at",
    "last_error_code",
    "last_error_message",
    "created_at",
    "updated_at",
    "finished_at",
}
RUNS_COLUMNS = {
    "id",
    "job_id",
    "repo_full_name",
    "pr_number",
    "head_sha",
    "status",
    "started_at",
    "finished_at",
    "opencode_session_id",
    "opencode_exit_code",
    "review_complete",
    "incomplete_reason",
    "suspected_injection",
    "review_id",
    "review_url",
    "published_at",
    "tokens_input",
    "tokens_output",
    "wall_time_ms",
    "checkout_ms",
    "opencode_ms",
    "validation_ms",
    "publication_ms",
    "cpu_ms",
    "peak_memory_mb",
    "error_code",
    "error_message",
    "created_at",
    "updated_at",
}
DELIVERY_COLUMNS = {
    "delivery_id",
    "event",
    "action",
    "repo_full_name",
    "pr_number",
    "status",
    "received_at",
    "processed_at",
    "error_code",
}
CURSOR_COLUMNS = {"repo_full_name", "last_seen_updated_at", "etag", "last_polled_at", "last_error"}
LOCK_COLUMNS = {"repo_full_name", "pr_number", "run_id", "locked_at", "lease_expires_at"}

SHA_1 = "a" * 40
SHA_2 = "b" * 40
SHA_3 = "c" * 40


def _insert_job(
    database_url: str,
    *,
    dedup_key: str = "owner/repo#1#aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa#review",
    repo_full_name: str = "owner/repo",
    pr_number: int = 1,
    head_sha: str = SHA_1,
    trigger: str = "webhook",
    status: str = "queued",
) -> str:
    execute(
        database_url,
        """
        INSERT INTO jobs (
            dedup_key, repo_full_name, pr_number, head_sha, trigger, status, available_at
        )
        VALUES (:dedup_key, :repo_full_name, :pr_number, :head_sha, :trigger, :status, now())
        """,
        {
            "dedup_key": dedup_key,
            "repo_full_name": repo_full_name,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "trigger": trigger,
            "status": status,
        },
    )
    job_id = fetch_scalar(
        database_url,
        "SELECT id FROM jobs WHERE dedup_key = :dedup_key",
        {"dedup_key": dedup_key},
    )
    assert job_id is not None
    return str(job_id)


def assert_integrity_error(
    database_url: str,
    query: str,
    params: dict[str, Any] | None = None,
) -> None:
    with pytest.raises(IntegrityError):
        execute(database_url, query, params)


def test_upgrade_creates_tables_from_spec(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()

    tables = {
        row["table_name"]
        for row in fetch_all(
            url,
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'",
        )
    }
    assert tables == {
        "jobs",
        "runs",
        "webhook_deliveries",
        "poll_cursors",
        "pr_locks",
        "alembic_version",
    }

    expected = {
        "jobs": JOBS_COLUMNS,
        "runs": RUNS_COLUMNS,
        "webhook_deliveries": DELIVERY_COLUMNS,
        "poll_cursors": CURSOR_COLUMNS,
        "pr_locks": LOCK_COLUMNS,
    }
    for table, columns in expected.items():
        actual = {
            row["column_name"]
            for row in fetch_all(
                url,
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = :table
                """,
                {"table": table},
            )
        }
        assert actual == columns, table


def test_column_types_match_spec(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()
    rows = {
        (row["table_name"], row["column_name"]): row["data_type"]
        for row in fetch_all(
            url,
            """
            SELECT table_name, column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name IN ('jobs', 'runs', 'webhook_deliveries')
            """,
        )
    }

    assert rows[("jobs", "id")] == "uuid"
    assert rows[("jobs", "repo_full_name")] == "text"
    assert rows[("jobs", "pr_number")] == "integer"
    assert rows[("jobs", "available_at")] == "timestamp with time zone"
    assert rows[("jobs", "dead_letter")] == "boolean"
    assert rows[("runs", "review_id")] == "bigint"
    assert rows[("runs", "review_complete")] == "boolean"
    assert rows[("runs", "tokens_input")] == "integer"
    assert rows[("webhook_deliveries", "delivery_id")] == "text"


def test_named_constraints_are_not_double_prefixed(
    postgres_database: DatabaseFactory,
) -> None:
    url = postgres_database()
    names = {
        row["conname"]
        for row in fetch_all(
            url,
            "SELECT conname FROM pg_constraint WHERE connamespace = 'public'::regnamespace",
        )
    }

    assert {
        "pk_jobs",
        "uq_jobs_dedup_key",
        "ck_jobs_purpose",
        "ck_jobs_status",
        "ck_jobs_repo_lowercase",
        "pk_runs",
        "uq_runs_job_id",
        "ck_runs_status",
        "fk_runs_job_id_jobs",
        "fk_pr_locks_run_id_runs",
    } <= names
    assert not any("ck_jobs_ck_" in name for name in names)
    assert not any("uq_jobs_uq_" in name for name in names)


def test_indexes_support_claim_and_lookup(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()
    indexes = {
        row["indexname"]: row["indexdef"]
        for row in fetch_all(
            url,
            """
            SELECT indexname, indexdef FROM pg_indexes
            WHERE schemaname = 'public' AND tablename IN ('jobs', 'runs')
            """,
        )
    }

    assert "ix_jobs_status_available_at" in indexes
    assert "(status, available_at)" in indexes["ix_jobs_status_available_at"]
    assert "ix_jobs_repo_pr_created_at" in indexes
    assert "(repo_full_name, pr_number, created_at)" in indexes["ix_jobs_repo_pr_created_at"]
    assert "ix_runs_status" in indexes
    assert "ix_runs_repo_pr_head_sha" in indexes
    assert "(repo_full_name, pr_number, head_sha)" in indexes["ix_runs_repo_pr_head_sha"]
    assert indexes["uq_runs_review_per_head_sha"].startswith("CREATE UNIQUE INDEX")
    assert "review_id IS NOT NULL" in indexes["uq_runs_review_per_head_sha"]


def test_unique_dedup_key(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()
    _insert_job(url)

    assert_integrity_error(
        url,
        """
        INSERT INTO jobs (
            dedup_key, repo_full_name, pr_number, head_sha, trigger, available_at
        )
        VALUES (:dedup_key, 'owner/repo', 1, :head_sha, 'webhook', now())
        """,
        {
            "dedup_key": "owner/repo#1#aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa#review",
            "head_sha": SHA_2,
        },
    )


def test_job_check_constraints(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()

    assert_integrity_error(
        url,
        """
        INSERT INTO jobs (
            dedup_key, repo_full_name, pr_number, head_sha, trigger, status, available_at
        )
        VALUES ('dedup-bad-status', 'owner/repo', 1, :head_sha, 'webhook', 'unknown', now())
        """,
        {"head_sha": SHA_1},
    )
    assert_integrity_error(
        url,
        """
        INSERT INTO jobs (dedup_key, repo_full_name, pr_number, head_sha, trigger, available_at)
        VALUES ('dedup-upper-repo', 'Owner/Repo', 1, :head_sha, 'webhook', now())
        """,
        {"head_sha": SHA_1},
    )
    assert_integrity_error(
        url,
        """
        INSERT INTO jobs (dedup_key, repo_full_name, pr_number, head_sha, trigger, available_at)
        VALUES ('dedup-bad-trigger', 'owner/repo', 1, :head_sha, 'manual', now())
        """,
        {"head_sha": SHA_1},
    )
    assert_integrity_error(
        url,
        """
        INSERT INTO jobs (
            dedup_key, repo_full_name, pr_number, head_sha, trigger,
            transient_attempts, available_at
        )
        VALUES ('dedup-attempts', 'owner/repo', 1, :head_sha, 'webhook', 3, now())
        """,
        {"head_sha": SHA_1},
    )
    assert_integrity_error(
        url,
        """
        INSERT INTO jobs (
            dedup_key, repo_full_name, pr_number, head_sha, trigger,
            last_error_message, available_at
        )
        VALUES ('dedup-message', 'owner/repo', 1, :head_sha, 'webhook', :message, now())
        """,
        {"head_sha": SHA_1, "message": "x" * 501},
    )


def test_runs_fk_and_unique_job_id(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()
    job_id = _insert_job(url)

    insert_run = """
        INSERT INTO runs (job_id, repo_full_name, pr_number, head_sha, status)
        VALUES (:job_id, 'owner/repo', 1, :head_sha, 'preparing')
    """
    execute(url, insert_run, {"job_id": job_id, "head_sha": SHA_1})
    assert_integrity_error(url, insert_run, {"job_id": job_id, "head_sha": SHA_1})

    assert_integrity_error(
        url,
        """
        INSERT INTO runs (job_id, repo_full_name, pr_number, head_sha, status)
        VALUES ('00000000-0000-0000-0000-000000000000', 'owner/repo', 1, :head_sha, 'preparing')
        """,
        {"head_sha": SHA_1},
    )


def test_one_review_per_repo_pr_head_sha(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()
    job_1 = _insert_job(url, dedup_key="owner/repo#1#a#review")
    job_2 = _insert_job(url, dedup_key="owner/repo#1#b#review", head_sha=SHA_2)
    job_3 = _insert_job(url, dedup_key="owner/repo#1#c#review", head_sha=SHA_3)

    insert_run = """
        INSERT INTO runs (job_id, repo_full_name, pr_number, head_sha, status, review_id)
        VALUES (:job_id, 'owner/repo', 1, :head_sha, 'published', :review_id)
    """
    execute(url, insert_run, {"job_id": job_1, "head_sha": SHA_1, "review_id": 101})
    assert_integrity_error(
        url,
        insert_run,
        {"job_id": job_2, "head_sha": SHA_1, "review_id": 102},
    )

    # A run without a review does not claim the head SHA.
    execute(url, insert_run, {"job_id": job_2, "head_sha": SHA_1, "review_id": None})
    execute(url, insert_run, {"job_id": job_3, "head_sha": SHA_1, "review_id": None})


def test_run_and_delivery_check_constraints(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()
    job_id = _insert_job(url)

    assert_integrity_error(
        url,
        """
        INSERT INTO runs (job_id, repo_full_name, pr_number, head_sha, status)
        VALUES (:job_id, 'owner/repo', 1, :head_sha, 'unknown')
        """,
        {"job_id": job_id, "head_sha": SHA_1},
    )
    assert_integrity_error(
        url,
        """
        INSERT INTO runs (job_id, repo_full_name, pr_number, head_sha, status, incomplete_reason)
        VALUES (:job_id, 'owner/repo', 1, :head_sha, 'published', 'not_a_reason')
        """,
        {"job_id": job_id, "head_sha": SHA_1},
    )
    assert_integrity_error(
        url,
        """
        INSERT INTO webhook_deliveries (delivery_id, event, status)
        VALUES ('delivery-1', 'pull_request', 'unknown')
        """,
    )


def test_delivery_and_cursor_primary_keys(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()
    insert_delivery = """
        INSERT INTO webhook_deliveries (delivery_id, event, status)
        VALUES ('delivery-1', 'pull_request', 'accepted')
    """
    execute(url, insert_delivery)
    assert_integrity_error(url, insert_delivery)

    execute(url, "INSERT INTO poll_cursors (repo_full_name) VALUES ('owner/repo')")
    assert_integrity_error(url, "INSERT INTO poll_cursors (repo_full_name) VALUES ('owner/repo')")


def test_pr_locks_are_unique_per_pr(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()
    job_id = _insert_job(url)
    run_id = fetch_scalar(
        url,
        """
        INSERT INTO runs (job_id, repo_full_name, pr_number, head_sha, status)
        VALUES (:job_id, 'owner/repo', 1, :head_sha, 'preparing')
        RETURNING id
        """,
        {"job_id": job_id, "head_sha": SHA_1},
    )

    execute(
        url,
        """
        INSERT INTO pr_locks (repo_full_name, pr_number, run_id, locked_at, lease_expires_at)
        VALUES ('owner/repo', 1, :run_id, now(), now() + interval '15 minutes')
        """,
        {"run_id": run_id},
    )
    assert_integrity_error(
        url,
        """
        INSERT INTO pr_locks (repo_full_name, pr_number, run_id, locked_at, lease_expires_at)
        VALUES ('owner/repo', 1, :run_id, now(), now() + interval '15 minutes')
        """,
        {"run_id": run_id},
    )


def test_models_match_migration(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()

    async def diff() -> list[object]:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.connect() as connection:
                result = await connection.run_sync(
                    lambda sync_connection: compare_metadata(
                        MigrationContext.configure(sync_connection),
                        Base.metadata,
                    )
                )
                return [
                    entry
                    for entry in result
                    if not (
                        isinstance(entry, tuple)
                        and entry
                        and entry[0] == "remove_table"
                        and getattr(entry[1], "name", None) == "alembic_version"
                    )
                ]
        finally:
            await engine.dispose()

    assert run(diff()) == []


def test_migrations_are_idempotent(postgres_database: DatabaseFactory) -> None:
    url = postgres_database(migrate=False)
    upgrade(url)
    upgrade(url)

    version = fetch_scalar(url, "SELECT version_num FROM alembic_version")
    assert version == head_revision()


def test_downgrade_and_upgrade_round_trip(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()
    downgrade(url, "base")

    tables = {
        row["table_name"]
        for row in fetch_all(
            url,
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'",
        )
    }
    assert tables == {"alembic_version"}

    upgrade(url)
    tables = {
        row["table_name"]
        for row in fetch_all(
            url,
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'",
        )
    }
    assert {"jobs", "runs", "webhook_deliveries", "poll_cursors", "pr_locks"} <= tables


RETENTION_INDEXES = {
    "ix_jobs_finished_at": ("jobs", "finished_at"),
    "ix_runs_finished_at": ("runs", "finished_at"),
    "ix_webhook_deliveries_received_at": ("webhook_deliveries", "received_at"),
}


def _indexes_for_tables(url: str, tables: tuple[str, ...]) -> dict[str, str]:
    rows = fetch_all(
        url,
        """
        SELECT indexname, indexdef FROM pg_indexes
        WHERE schemaname = 'public' AND tablename = ANY(:tables)
        """,
        {"tables": list(tables)},
    )
    return {row["indexname"]: row["indexdef"] for row in rows}


def test_retention_indexes_exist_after_upgrade(postgres_database: DatabaseFactory) -> None:
    url = postgres_database()

    indexes = _indexes_for_tables(url, ("jobs", "runs", "webhook_deliveries"))

    for name, (table, column) in RETENTION_INDEXES.items():
        assert name in indexes, name
        assert indexes[name] == f"CREATE INDEX {name} ON public.{table} USING btree ({column})"


def test_retention_migration_downgrade_and_upgrade_round_trip(
    postgres_database: DatabaseFactory,
) -> None:
    url = postgres_database()
    assert fetch_scalar(url, "SELECT version_num FROM alembic_version") == head_revision()

    downgrade(url, "0001_initial_schema")
    indexes = _indexes_for_tables(url, ("jobs", "runs", "webhook_deliveries"))
    assert RETENTION_INDEXES.keys().isdisjoint(indexes)
    # 0001 indexes survive: the downgrade only drops the retention indexes.
    assert "ix_jobs_status_available_at" in indexes
    assert "ix_runs_status" in indexes

    upgrade(url)
    indexes = _indexes_for_tables(url, ("jobs", "runs", "webhook_deliveries"))
    assert set(RETENTION_INDEXES) <= set(indexes)
    assert fetch_scalar(url, "SELECT version_num FROM alembic_version") == head_revision()


def test_retention_migration_is_idempotent_on_existing_indexes(
    postgres_database: DatabaseFactory,
) -> None:
    url = postgres_database(migrate=False)
    upgrade(url, "0001_initial_schema")
    # Simulate an operator who created one index by hand before the migration.
    run(_create_index_by_hand(url, "ix_runs_finished_at", "runs", "finished_at"))

    upgrade(url)
    upgrade(url)

    indexes = _indexes_for_tables(url, ("jobs", "runs", "webhook_deliveries"))
    assert set(RETENTION_INDEXES) <= set(indexes)


async def _create_index_by_hand(url: str, index_name: str, table: str, column: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(f"CREATE INDEX IF NOT EXISTS {index_name} ON {table} ({column})")
            )
    finally:
        await engine.dispose()


async def _drop_index_if_present(url: str, index_name: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f"DROP INDEX IF EXISTS {index_name}"))
    finally:
        await engine.dispose()


def test_retention_migration_downgrade_tolerates_missing_indexes(
    postgres_database: DatabaseFactory,
) -> None:
    """``downgrade`` uses ``IF EXISTS``: a missing index must not break it.

    An interrupted upgrade or a manual ``DROP INDEX`` can leave the table
    without one retention index while ``alembic_version`` still says 0002.
    Downgrading then must not raise ``UndefinedObject``; both plain and mixed
    (one index already gone) states are covered.
    """
    url = postgres_database()
    assert fetch_scalar(url, "SELECT version_num FROM alembic_version") == head_revision()

    # Drop one index and re-run downgrade: the missing index is skipped.
    run(_drop_index_if_present(url, "ix_runs_finished_at"))
    downgrade(url, "0001_initial_schema")
    indexes = _indexes_for_tables(url, ("jobs", "runs", "webhook_deliveries"))
    assert RETENTION_INDEXES.keys().isdisjoint(indexes)

    # Idempotent on a second downgrade to the same revision (no indexes left).
    downgrade(url, "0001_initial_schema")
    assert fetch_scalar(url, "SELECT version_num FROM alembic_version") == "0001_initial_schema"

    upgrade(url)
    indexes = _indexes_for_tables(url, ("jobs", "runs", "webhook_deliveries"))
    assert set(RETENTION_INDEXES) <= set(indexes)


def test_retention_migration_downgrade_with_all_indexes_missing(
    postgres_database: DatabaseFactory,
) -> None:
    url = postgres_database()
    for index_name in RETENTION_INDEXES:
        run(_drop_index_if_present(url, index_name))

    downgrade(url, "0001_initial_schema")

    indexes = _indexes_for_tables(url, ("jobs", "runs", "webhook_deliveries"))
    assert RETENTION_INDEXES.keys().isdisjoint(indexes)
    assert "ix_jobs_status_available_at" in indexes
    assert fetch_scalar(url, "SELECT version_num FROM alembic_version") == "0001_initial_schema"
