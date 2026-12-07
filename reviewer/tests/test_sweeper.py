from __future__ import annotations

import asyncio
import logging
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


def _settings(database_url: str, root: Path, **env: str) -> Settings:
    return load_settings(
        {
            "DATABASE_URL": database_url,
            "ALLOWLIST_REPOS": REPO_FULL_NAME,
            "RUN_ROOT": str(root / "runs"),
            **env,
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


# --- T-17 retention purge (spec §10.6, D-069, D-132) -------------------------

FROZEN_NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _insert_terminal_job(
    database_url: str,
    *,
    status: str = JobStatus.DONE.value,
    finished_at: datetime,
    run_status: str | None = None,
) -> tuple[UUID, UUID | None]:
    """Insert a terminal job with an explicit ``finished_at`` (purge boundary)."""
    job_id = uuid4()
    execute(
        database_url,
        """
        INSERT INTO jobs (
            id, dedup_key, repo_full_name, pr_number, head_sha, purpose, trigger,
            status, available_at, finished_at, created_at, updated_at
        )
        VALUES (
            :id, :dedup, :repo, :pr_number, :head_sha, 'review', 'webhook',
            :status, :finished, :finished, :finished, :finished
        )
        """,
        {
            "id": job_id,
            "dedup": f"seed#{job_id}",
            "repo": REPO_FULL_NAME,
            "pr_number": PR_NUMBER,
            "head_sha": HEAD_SHA,
            "status": status,
            "finished": finished_at,
        },
    )
    if run_status is None:
        return job_id, None
    run_uuid = uuid4()
    execute(
        database_url,
        """
        INSERT INTO runs (
            id, job_id, repo_full_name, pr_number, head_sha, status,
            started_at, finished_at, created_at, updated_at
        )
        VALUES (
            :id, :job_id, :repo, :pr_number, :head_sha, :status,
            :finished, :finished, :finished, :finished
        )
        """,
        {
            "id": run_uuid,
            "job_id": job_id,
            "repo": REPO_FULL_NAME,
            "pr_number": PR_NUMBER,
            "head_sha": HEAD_SHA,
            "status": run_status,
            "finished": finished_at,
        },
    )
    return job_id, run_uuid


def _insert_delivery(database_url: str, delivery_id: str, received_at: datetime) -> None:
    execute(
        database_url,
        """
        INSERT INTO webhook_deliveries (delivery_id, event, status, received_at)
        VALUES (:delivery_id, 'pull_request', 'accepted', :received_at)
        """,
        {"delivery_id": delivery_id, "received_at": received_at},
    )


def _purge_scenario(
    settings_path_root: Path,
    database_url: str,
    *,
    artifact_root: Path | None = None,
    purge_batch: int = 1000,
) -> Callable[[async_sessionmaker[AsyncSession]], Awaitable[Any]]:
    """Build a scenario that runs one sweeper pass with a frozen clock.

    Each call gets its own bare-repo fixture directory so a test can run
    several passes over the same database without colliding on ``work/``.
    """
    settings = _settings(database_url, settings_path_root)
    bare = create_bare_repo(settings_path_root / f"bare-{uuid4().hex[:8]}")
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        sweeper = Sweeper(
            factory,
            settings,
            checkout,
            clock=lambda: FROZEN_NOW,
            artifact_root=artifact_root,
            purge_batch=purge_batch,
        )
        return await sweeper.run_once()

    return scenario


@pytest.mark.parametrize(
    ("age_days", "expect_purged"),
    [(29, False), (30, False), (31, True)],
)
def test_purge_jobs_retention_boundaries(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    age_days: int,
    expect_purged: bool,
) -> None:
    database_url = postgres_database()
    job_id, run_id = _insert_terminal_job(
        database_url,
        finished_at=FROZEN_NOW - timedelta(days=age_days),
        run_status=RunStatus.PUBLISHED.value,
    )
    assert run_id is not None

    scenario = _purge_scenario(tmp_path, database_url)
    report = _run_scenario(_settings(database_url, tmp_path), scenario)

    jobs = fetch_all(database_url, "SELECT id FROM jobs WHERE id = :id", {"id": job_id})
    runs = fetch_all(database_url, "SELECT id FROM runs WHERE id = :id", {"id": run_id})
    if expect_purged:
        assert report.purged_jobs == 1
        assert report.purged_runs == 1
        assert jobs == []
        assert runs == []
    else:
        assert report.purged_jobs == 0
        assert report.purged_runs == 0
        assert len(jobs) == 1
        assert len(runs) == 1


def test_purge_cascades_runs_and_pr_locks_without_double_count(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    job_id, run_id = _insert_terminal_job(
        database_url,
        finished_at=FROZEN_NOW - timedelta(days=40),
        run_status=RunStatus.PUBLISHED.value,
    )
    assert run_id is not None
    # A lock still pointing at the expired run leaves through the same cascade.
    _insert_lock(database_url, run_id, lease_expires_at=FROZEN_NOW + timedelta(minutes=5))

    scenario = _purge_scenario(tmp_path, database_url)
    report = _run_scenario(_settings(database_url, tmp_path), scenario)

    assert report.purged_jobs == 1
    assert report.purged_runs == 1
    # pr_locks purging is the pre-existing lease stage, not a purge counter.
    assert report.removed_locks == 0
    assert fetch_all(database_url, "SELECT run_id FROM pr_locks") == []
    assert fetch_all(database_url, "SELECT id FROM jobs WHERE id = :id", {"id": job_id}) == []


def test_purge_keeps_poll_cursors(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    execute(
        database_url,
        """
        INSERT INTO poll_cursors (repo_full_name, last_seen_updated_at, etag, last_polled_at)
        VALUES (:repo, :seen, 'etag-1', :polled)
        """,
        {
            "repo": REPO_FULL_NAME,
            "seen": FROZEN_NOW - timedelta(days=365),
            "polled": FROZEN_NOW - timedelta(days=365),
        },
    )

    scenario = _purge_scenario(tmp_path, database_url)
    report = _run_scenario(_settings(database_url, tmp_path), scenario)

    assert report.purged_jobs == 0
    rows = fetch_all(
        database_url,
        "SELECT repo_full_name, etag FROM poll_cursors WHERE repo_full_name = :repo",
        {"repo": REPO_FULL_NAME},
    )
    assert rows == [{"repo_full_name": REPO_FULL_NAME, "etag": "etag-1"}]


def test_purge_never_touches_non_terminal_jobs(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    # finished_at on a non-terminal job is inconsistent; never purge it.
    job_id, _ = _insert_terminal_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        finished_at=FROZEN_NOW - timedelta(days=90),
    )

    scenario = _purge_scenario(tmp_path, database_url)
    report = _run_scenario(_settings(database_url, tmp_path), scenario)

    assert report.purged_jobs == 0
    assert len(fetch_all(database_url, "SELECT id FROM jobs WHERE id = :id", {"id": job_id})) == 1


def test_purge_respects_batch_limit(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    for _ in range(3):
        _insert_terminal_job(
            database_url,
            finished_at=FROZEN_NOW - timedelta(days=40),
        )

    first = _run_scenario(
        _settings(database_url, tmp_path),
        _purge_scenario(tmp_path, database_url, purge_batch=2),
    )
    assert first.purged_jobs == 2
    assert len(fetch_all(database_url, "SELECT id FROM jobs")) == 1

    second = _run_scenario(
        _settings(database_url, tmp_path),
        _purge_scenario(tmp_path, database_url, purge_batch=2),
    )
    assert second.purged_jobs == 1
    assert fetch_all(database_url, "SELECT id FROM jobs") == []


@pytest.mark.parametrize(
    ("age_days", "expect_purged"),
    [(6, False), (7, False), (8, True)],
)
def test_purge_deliveries_retention_boundaries(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    age_days: int,
    expect_purged: bool,
) -> None:
    database_url = postgres_database()
    _insert_delivery(database_url, "delivery-old", FROZEN_NOW - timedelta(days=age_days))

    scenario = _purge_scenario(tmp_path, database_url)
    report = _run_scenario(_settings(database_url, tmp_path), scenario)

    rows = fetch_all(database_url, "SELECT delivery_id FROM webhook_deliveries")
    if expect_purged:
        assert report.purged_deliveries == 1
        assert rows == []
    else:
        assert report.purged_deliveries == 0
        assert rows == [{"delivery_id": "delivery-old"}]


def test_purge_deliveries_respects_batch_limit(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    for index in range(3):
        _insert_delivery(
            database_url,
            f"delivery-{index}",
            FROZEN_NOW - timedelta(days=10),
        )

    first = _run_scenario(
        _settings(database_url, tmp_path),
        _purge_scenario(tmp_path, database_url, purge_batch=2),
    )
    assert first.purged_deliveries == 2
    assert len(fetch_all(database_url, "SELECT delivery_id FROM webhook_deliveries")) == 1


def test_purge_removes_only_expired_uuid_artifacts(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir(parents=True)
    old_run = uuid4()
    fresh_run = uuid4()
    for run_id in (old_run, fresh_run):
        (artifact_root / str(run_id)).mkdir()
        (artifact_root / str(run_id) / "review_result.json").write_text("{}", encoding="utf-8")
    foreign = artifact_root / "not-a-run"
    foreign.mkdir()
    old_ts = (FROZEN_NOW - timedelta(hours=25)).timestamp()
    fresh_ts = (FROZEN_NOW - timedelta(hours=23)).timestamp()
    os.utime(artifact_root / str(old_run), (old_ts, old_ts))
    os.utime(artifact_root / str(fresh_run), (fresh_ts, fresh_ts))
    os.utime(foreign, (old_ts, old_ts))

    scenario = _purge_scenario(tmp_path, database_url, artifact_root=artifact_root)
    report = _run_scenario(_settings(database_url, tmp_path), scenario)

    assert report.purged_artifacts == 1
    assert not (artifact_root / str(old_run)).exists()
    assert (artifact_root / str(fresh_run) / "review_result.json").exists()
    assert foreign.is_dir()


@pytest.mark.parametrize(
    ("age_hours", "expect_purged"),
    [(23, False), (24, False), (25, True)],
)
def test_purge_artifact_retention_boundaries(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    age_hours: int,
    expect_purged: bool,
) -> None:
    database_url = postgres_database()
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir(parents=True)
    run_id = uuid4()
    (artifact_root / str(run_id)).mkdir()
    (artifact_root / str(run_id) / "review_result.json").write_text("{}", encoding="utf-8")
    timestamp = (FROZEN_NOW - timedelta(hours=age_hours)).timestamp()
    os.utime(artifact_root / str(run_id), (timestamp, timestamp))

    scenario = _purge_scenario(tmp_path, database_url, artifact_root=artifact_root)
    report = _run_scenario(_settings(database_url, tmp_path), scenario)

    assert report.purged_artifacts == (1 if expect_purged else 0)
    assert (artifact_root / str(run_id)).exists() is not expect_purged


def test_purge_artifacts_is_noop_without_directory(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    scenario = _purge_scenario(
        tmp_path,
        database_url,
        artifact_root=tmp_path / "missing-artifacts",
    )
    report = _run_scenario(_settings(database_url, tmp_path), scenario)
    assert report.purged_artifacts == 0


def test_purge_artifacts_respects_batch_limit(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    """F-6: artifact directories are batch-bounded like the SQL tables."""
    database_url = postgres_database()
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir(parents=True)
    run_ids = [uuid4() for _ in range(3)]
    for age_hours, run_id in zip((25, 26, 27), run_ids, strict=True):
        (artifact_root / str(run_id)).mkdir()
        timestamp = (FROZEN_NOW - timedelta(hours=age_hours)).timestamp()
        os.utime(artifact_root / str(run_id), (timestamp, timestamp))

    first = _run_scenario(
        _settings(database_url, tmp_path),
        _purge_scenario(tmp_path, database_url, artifact_root=artifact_root, purge_batch=2),
    )
    assert first.purged_artifacts == 2
    # Oldest first: the 27h and 26h directories are gone, the 25h one stays.
    assert not (artifact_root / str(run_ids[2])).exists()
    assert not (artifact_root / str(run_ids[1])).exists()
    assert (artifact_root / str(run_ids[0])).is_dir()

    second = _run_scenario(
        _settings(database_url, tmp_path),
        _purge_scenario(tmp_path, database_url, artifact_root=artifact_root, purge_batch=2),
    )
    assert second.purged_artifacts == 1
    assert not (artifact_root / str(run_ids[0])).exists()


# --- T-17 F-3: purge stages are isolated -----------------------------------


class _BrokenDeliveryPurge(Sweeper):
    async def _purge_expired_deliveries(self) -> int:
        raise RuntimeError("delivery table unavailable")


class _BrokenJobPurge(Sweeper):
    async def _purge_expired_jobs(self) -> tuple[int, int]:
        raise RuntimeError("jobs table unavailable")


def _isolation_fixture(
    database_url: str,
    tmp_path: Path,
) -> tuple[Settings, CheckoutManager, Path, Path, UUID]:
    """Seed an expired job, an expired artifact and a stale run directory."""
    _insert_terminal_job(
        database_url,
        finished_at=FROZEN_NOW - timedelta(days=40),
        run_status=RunStatus.PUBLISHED.value,
    )
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir(parents=True)
    artifact_run = uuid4()
    (artifact_root / str(artifact_run)).mkdir()
    stale_ts = (FROZEN_NOW - timedelta(hours=25)).timestamp()
    os.utime(artifact_root / str(artifact_run), (stale_ts, stale_ts))

    settings = _settings(database_url, tmp_path)
    bare = create_bare_repo(tmp_path / f"bare-{uuid4().hex[:8]}")
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    # The checkout sweeper uses the real clock, so age this dir in real time.
    stale_run = uuid4()
    settings.run_root.mkdir(parents=True, exist_ok=True)
    (settings.run_root / str(stale_run)).mkdir()
    old = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    os.utime(settings.run_root / str(stale_run), (old, old))
    return settings, checkout, artifact_root, settings.run_root, stale_run


def test_purge_delivery_failure_keeps_other_stages(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing stage is logged and skipped; jobs/artifacts/GC still run."""
    database_url = postgres_database()
    settings, checkout, artifact_root, run_root, stale_run = _isolation_fixture(
        database_url, tmp_path
    )
    caplog.set_level(logging.WARNING)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        sweeper = _BrokenDeliveryPurge(
            factory,
            settings,
            checkout,
            clock=lambda: FROZEN_NOW,
            artifact_root=artifact_root,
        )
        return await sweeper.run_once()

    report = _run_scenario(settings, scenario)

    assert report.purged_jobs == 1
    assert report.purged_runs == 1
    assert report.purged_deliveries == 0
    assert report.purged_artifacts == 1
    assert report.removed_run_dirs == 1
    assert not (run_root / str(stale_run)).exists()
    assert "sweeper_purge_failed stage=deliveries error_type=RuntimeError" in caplog.text


def test_purge_job_failure_keeps_deliveries_and_artifacts(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failure in the first purge stage does not stop the later ones either."""
    database_url = postgres_database()
    settings, checkout, artifact_root, _, _ = _isolation_fixture(database_url, tmp_path)
    _insert_delivery(database_url, "expired-delivery", FROZEN_NOW - timedelta(days=10))
    caplog.set_level(logging.WARNING)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        sweeper = _BrokenJobPurge(
            factory,
            settings,
            checkout,
            clock=lambda: FROZEN_NOW,
            artifact_root=artifact_root,
        )
        return await sweeper.run_once()

    report = _run_scenario(settings, scenario)

    assert report.purged_jobs == 0
    assert report.purged_runs == 0
    assert report.purged_deliveries == 1
    assert report.purged_artifacts == 1
    assert "sweeper_purge_failed stage=jobs error_type=RuntimeError" in caplog.text
