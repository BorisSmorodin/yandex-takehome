from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.checkout import CheckoutManager
from app.config import Settings, load_settings
from app.docker_client import RunContainerRef
from app.models import JobStatus, RunStatus
from app.sweeper import Sweeper
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.db_helpers import DatabaseFactory, execute, fetch_all
from tests.git_fixtures import create_bare_repo
from tests.webhook_fixtures import HEAD_SHA, PR_NUMBER, REPO_FULL_NAME


def _settings(database_url: str, root: Path) -> Settings:
    return load_settings(
        {
            "DATABASE_URL": database_url,
            "ALLOWLIST_REPOS": REPO_FULL_NAME,
            "RUN_ROOT": str(root / "runs"),
        }
    )


def _run_scenario[T](
    settings: Settings,
    scenario: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]],
) -> T:
    async def wrapped() -> T:
        from app.db import create_engine, create_session_factory

        engine = create_engine(settings)
        try:
            return await scenario(create_session_factory(engine))
        finally:
            await engine.dispose()

    return asyncio.run(wrapped())


def _insert_job(
    database_url: str,
    *,
    status: str,
    run_status: str | None = None,
    lease_expires_at: datetime | None = None,
    run_id: UUID | None = None,
) -> tuple[UUID, UUID | None]:
    job_id = uuid4()
    now = datetime.now(UTC)
    execute(
        database_url,
        """
        INSERT INTO jobs (
            id, dedup_key, repo_full_name, pr_number, head_sha, purpose, trigger,
            status, available_at, locked_by, locked_at, lease_expires_at,
            finished_at, created_at, updated_at
        )
        VALUES (
            :id, :dedup, :repo, :pr_number, :head_sha, 'review', 'webhook',
            :status, :now, :locked_by, :locked_at, :lease,
            :finished, :now, :now
        )
        """,
        {
            "id": job_id,
            "dedup": f"seed#{job_id}",
            "repo": REPO_FULL_NAME,
            "pr_number": PR_NUMBER,
            "head_sha": HEAD_SHA,
            "status": status,
            "now": now,
            "locked_by": "worker" if lease_expires_at is not None else None,
            "locked_at": now if lease_expires_at is not None else None,
            "lease": lease_expires_at,
            "finished": now if status in {"done", "failed", "skipped", "superseded"} else None,
        },
    )
    if run_status is None:
        return job_id, None
    run_uuid = run_id if run_id is not None else uuid4()
    execute(
        database_url,
        """
        INSERT INTO runs (
            id, job_id, repo_full_name, pr_number, head_sha, status,
            started_at, created_at, updated_at
        )
        VALUES (
            :id, :job_id, :repo, :pr_number, :head_sha, :status,
            :now, :now, :now
        )
        """,
        {
            "id": run_uuid,
            "job_id": job_id,
            "repo": REPO_FULL_NAME,
            "pr_number": PR_NUMBER,
            "head_sha": HEAD_SHA,
            "status": run_status,
            "now": now,
        },
    )
    return job_id, run_uuid


def _insert_lock(database_url: str, run_id: UUID, *, lease_expires_at: datetime) -> None:
    now = datetime.now(UTC)
    execute(
        database_url,
        """
        INSERT INTO pr_locks (repo_full_name, pr_number, run_id, locked_at, lease_expires_at)
        VALUES (:repo, :pr_number, :run_id, :now, :lease)
        """,
        {
            "repo": REPO_FULL_NAME,
            "pr_number": PR_NUMBER,
            "run_id": run_id,
            "now": now,
            "lease": lease_expires_at,
        },
    )


def _run_status(database_url: str, run_id: UUID) -> dict[str, Any]:
    rows = fetch_all(
        database_url,
        "SELECT status, error_code, finished_at FROM runs WHERE id = :id",
        {"id": run_id},
    )
    assert len(rows) == 1
    return rows[0]


def _locks(database_url: str) -> list[dict[str, Any]]:
    return fetch_all(database_url, "SELECT run_id, lease_expires_at FROM pr_locks")


def test_sweeper_is_noop_on_empty_database(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout).run_once()

    report = _run_scenario(settings, scenario)

    assert report.requeued_jobs == 0
    assert report.failed_jobs == 0
    assert report.removed_locks == 0
    assert report.removed_run_dirs == 0


@pytest.mark.parametrize(
    "run_status",
    [
        RunStatus.RUNNING.value,
        RunStatus.VALIDATING.value,
        RunStatus.REPAIRING.value,
        RunStatus.PUBLISHING.value,
    ],
)
def test_lease_recovery_started_run_fails_without_retry(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    run_status: str,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    now = datetime.now(UTC)
    job_id, run_id = _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        run_status=run_status,
        lease_expires_at=now - timedelta(seconds=5),
    )
    assert run_id is not None
    _insert_lock(database_url, run_id, lease_expires_at=now - timedelta(seconds=5))

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout).run_once()

    report = _run_scenario(settings, scenario)

    # D-087: B already started; never reopen the run or retry the job.
    assert report.failed_jobs == 1
    assert report.requeued_jobs == 0
    job = fetch_all(
        database_url,
        "SELECT status, dead_letter, transient_attempts FROM jobs WHERE id = :id",
        {"id": job_id},
    )[0]
    assert job["status"] == JobStatus.FAILED.value
    assert job["dead_letter"] is True
    assert job["transient_attempts"] == 0
    run = _run_status(database_url, run_id)
    assert run["status"] == RunStatus.FAILED.value
    assert run["error_code"] == "worker_lease_expired"
    assert _locks(database_url) == []


def test_lease_recovery_preparing_run_is_reopened(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    now = datetime.now(UTC)
    job_id, run_id = _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        run_status=RunStatus.PREPARING.value,
        lease_expires_at=now - timedelta(seconds=5),
    )
    assert run_id is not None
    _insert_lock(database_url, run_id, lease_expires_at=now - timedelta(seconds=5))

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout).run_once()

    report = _run_scenario(settings, scenario)

    assert report.requeued_jobs == 1
    assert report.failed_jobs == 0
    job = fetch_all(
        database_url,
        "SELECT status, transient_attempts FROM jobs WHERE id = :id",
        {"id": job_id},
    )[0]
    assert job["status"] == JobStatus.QUEUED.value
    assert job["transient_attempts"] == 1
    run = _run_status(database_url, run_id)
    assert run["status"] == RunStatus.PREPARING.value
    assert run["error_code"] == "worker_lease_expired"
    assert _locks(database_url) == []


def test_sweeper_closes_run_of_terminal_job(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    job_id, run_id = _insert_job(
        database_url,
        status=JobStatus.DONE.value,
        run_status=RunStatus.RUNNING.value,
    )
    assert run_id is not None
    _insert_lock(database_url, run_id, lease_expires_at=datetime.now(UTC) + timedelta(minutes=5))

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout).run_once()

    report = _run_scenario(settings, scenario)

    assert report.closed_runs == 1
    run = _run_status(database_url, run_id)
    assert run["status"] == RunStatus.PUBLISHED.value
    assert run["finished_at"] is not None
    assert _locks(database_url) == []
    assert job_id is not None


def test_sweeper_keeps_expired_lock_of_live_job(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    job_id, run_id = _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        run_status=RunStatus.PREPARING.value,
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    assert run_id is not None
    _insert_lock(database_url, run_id, lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout).run_once()

    report = _run_scenario(settings, scenario)

    # The job lease is still valid: do not break per-PR serialization just
    # because the lock row is late; the heartbeat/recovery owns that state.
    assert report.removed_locks == 0
    assert len(_locks(database_url)) == 1
    job = fetch_all(database_url, "SELECT status FROM jobs WHERE id = :id", {"id": job_id})
    assert job[0]["status"] == JobStatus.CLAIMED.value
    assert _run_status(database_url, run_id)["status"] == RunStatus.PREPARING.value


def test_sweeper_deletes_expired_lock_of_inactive_job(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    job_id, run_id = _insert_job(
        database_url,
        status=JobStatus.QUEUED.value,
        run_status=RunStatus.PREPARING.value,
    )
    assert run_id is not None
    _insert_lock(database_url, run_id, lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout).run_once()

    report = _run_scenario(settings, scenario)

    assert report.removed_locks == 1
    assert _locks(database_url) == []
    job = fetch_all(database_url, "SELECT status FROM jobs WHERE id = :id", {"id": job_id})
    assert job[0]["status"] == JobStatus.QUEUED.value


def test_sweeper_removes_only_stale_inactive_run_dirs(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    active_run_id = uuid4()
    _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        run_status=RunStatus.PREPARING.value,
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        run_id=active_run_id,
    )
    stale_run_id = uuid4()
    run_root = settings.run_root
    run_root.mkdir(parents=True)
    for run_id in (active_run_id, stale_run_id):
        (run_root / str(run_id)).mkdir()
    foreign = run_root / "foreign-directory"
    foreign.mkdir()
    old = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    os.utime(run_root / str(active_run_id), (old, old))
    os.utime(run_root / str(stale_run_id), (old, old))

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout).run_once()

    report = _run_scenario(settings, scenario)

    assert report.removed_run_dirs == 1
    assert (run_root / str(active_run_id)).is_dir()
    assert not (run_root / str(stale_run_id)).exists()
    assert foreign.is_dir()


class FakeContainerGc:
    """Records stale-container GC calls (D-132)."""

    def __init__(self, containers: list[RunContainerRef]) -> None:
        self._containers = containers
        self.removed: list[str] = []
        self.list_calls = 0

    def list_run_containers(self) -> list[RunContainerRef]:
        self.list_calls += 1
        return list(self._containers)

    def remove_container(self, container_id: str) -> bool:
        self.removed.append(container_id)
        return True


def test_sweeper_removes_only_stale_inactive_containers(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    active_run_id = uuid4()
    _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        run_status=RunStatus.RUNNING.value,
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        run_id=active_run_id,
    )
    stale_run_id = uuid4()
    old = datetime.now(UTC) - timedelta(days=2)
    fresh = datetime.now(UTC) - timedelta(minutes=5)
    gc = FakeContainerGc(
        [
            RunContainerRef(
                container_id="active",
                run_id=active_run_id,
                created_at=old,
                running=True,
            ),
            RunContainerRef(
                container_id="stale",
                run_id=stale_run_id,
                created_at=old,
                running=False,
            ),
            RunContainerRef(
                container_id="fresh",
                run_id=uuid4(),
                created_at=fresh,
                running=False,
            ),
            RunContainerRef(
                container_id="unlabeled",
                run_id=None,
                created_at=old,
                running=False,
            ),
        ]
    )

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout, containers=gc).run_once()

    report = _run_scenario(settings, scenario)

    assert report.removed_containers == 1
    assert gc.removed == ["stale"]
    assert gc.list_calls == 1


def test_sweeper_container_gc_disabled_without_docker_client(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout).run_once()

    report = _run_scenario(settings, scenario)

    assert report.removed_containers == 0


def test_sweeper_container_gc_failures_do_not_break_the_pass(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    old = datetime.now(UTC) - timedelta(days=2)

    class BrokenContainerGc:
        def __init__(self) -> None:
            self.remove_calls = 0

        def list_run_containers(self) -> list[RunContainerRef]:
            return [
                RunContainerRef(
                    container_id="stale",
                    run_id=uuid4(),
                    created_at=old,
                    running=False,
                )
            ]

        def remove_container(self, container_id: str) -> bool:
            self.remove_calls += 1
            raise RuntimeError("docker gone")

    gc = BrokenContainerGc()

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout, containers=gc).run_once()

    report = _run_scenario(settings, scenario)

    assert report.removed_containers == 0
    assert gc.remove_calls == 1


def test_sweeper_container_list_failure_keeps_other_recovery(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path)
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    now = datetime.now(UTC)
    _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        run_status=RunStatus.PREPARING.value,
        lease_expires_at=now - timedelta(seconds=5),
    )

    class ListBrokenGc:
        def list_run_containers(self) -> list[RunContainerRef]:
            raise RuntimeError("daemon unavailable")

        def remove_container(self, container_id: str) -> bool:  # pragma: no cover
            raise AssertionError("must not be called when listing fails")

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(
            factory,
            settings,
            checkout,
            containers=ListBrokenGc(),
        ).run_once()

    report = _run_scenario(settings, scenario)

    assert report.requeued_jobs == 1
    assert report.removed_containers == 0
