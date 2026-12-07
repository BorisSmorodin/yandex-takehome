from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.checkout import (
    CheckoutAuthError,
    CheckoutError,
    CheckoutManager,
    CheckoutShaNotFoundError,
    CheckoutSupersededError,
    RunPaths,
)
from app.config import Settings, load_settings
from app.db import create_engine, create_session_factory
from app.github import (
    GitHubAuthError,
    GitHubRateLimitError,
    GitHubResponseError,
    GitHubTransientError,
    PullRequestInfo,
    ReviewComment,
)
from app.models import JobStatus, RunStatus
from app.sweeper import Sweeper
from app.worker import (
    ExecutionResult,
    ExecutionStatus,
    RunContext,
    RunExecutor,
    RunStage,
    Worker,
    WorkerOutcome,
    verify_schema,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.db_helpers import DatabaseFactory, execute, fetch_all
from tests.git_fixtures import _git, create_bare_repo
from tests.helpers import structured_records
from tests.webhook_fixtures import (
    HEAD_SHA,
    NEW_HEAD_SHA,
    OLD_HEAD_SHA,
    PR_NUMBER,
    REPO_FULL_NAME,
)

TOKEN = "test-only-worker-token-1234567890"
PR_TITLE_MARKER = "untrusted-pr-title-marker"
DIFF_MARKER = b"untrusted-diff-marker-inside-patch"


def _settings(
    database_url: str,
    root: Path,
    **overrides: str,
) -> Settings:
    return load_settings(
        {
            "DATABASE_URL": database_url,
            "ALLOWLIST_REPOS": REPO_FULL_NAME,
            "RUN_ROOT": str(root / "runs"),
            "GITHUB_PAT": TOKEN,
            "HEARTBEAT_SECONDS": "1",
            **overrides,
        }
    )


def _run_scenario[T](
    settings: Settings,
    scenario: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]],
) -> T:
    async def wrapped() -> T:
        engine = create_engine(settings)
        try:
            factory = create_session_factory(engine)
            return await scenario(factory)
        finally:
            await engine.dispose()

    return asyncio.run(wrapped())


def _pr(
    *,
    head_sha: str = HEAD_SHA,
    state: str = "open",
    draft: bool = False,
    merged: bool = False,
) -> PullRequestInfo:
    return PullRequestInfo(
        repo_full_name=REPO_FULL_NAME,
        number=PR_NUMBER,
        head_sha=head_sha,
        head_ref="feature",
        base_ref="main",
        base_sha=OLD_HEAD_SHA,
        state=state,
        draft=draft,
        merged=merged,
        title=f"Add checkout {PR_TITLE_MARKER}",
        body="Please review.",
        author_login="borissmorodin",
        html_url="https://github.com/borissmorodin/yandex-takehome/pull/42",
        additions=3,
        deletions=1,
        changed_files=2,
    )


@dataclass
class FakeGitHub:
    pr: PullRequestInfo
    diff: bytes = b"diff --git a/src/app.py b/src/app.py\n"
    comments: list[ReviewComment] = field(default_factory=list)
    error: Exception | None = None
    diff_error: Exception | None = None
    calls: list[tuple[str, int]] = field(default_factory=list)

    async def get_pull_request(self, repo_full_name: str, pr_number: int) -> PullRequestInfo:
        self.calls.append(("pull_request", pr_number))
        if self.error is not None:
            raise self.error
        return self.pr

    async def get_pull_request_diff(self, repo_full_name: str, pr_number: int) -> bytes:
        self.calls.append(("diff", pr_number))
        if self.diff_error is not None:
            raise self.diff_error
        if self.error is not None:
            raise self.error
        return self.diff

    async def list_review_comments(
        self,
        repo_full_name: str,
        pr_number: int,
    ) -> list[ReviewComment]:
        self.calls.append(("comments", pr_number))
        if self.error is not None:
            raise self.error
        return self.comments


class FakeCheckout:
    def __init__(self, root: Path) -> None:
        self._root = root / "fake-runs"
        self.prepared: list[UUID] = []
        self.locked_down: list[UUID] = []
        self.cleaned: list[UUID] = []
        self.inputs: dict[UUID, dict[str, object]] = {}
        self.prepare_error: Exception | None = None
        self.status = ""

    def paths(self, run_id: UUID) -> RunPaths:
        run_dir = self._root / str(run_id)
        return RunPaths(
            run_dir=run_dir,
            repo_dir=run_dir / "repo",
            input_dir=run_dir / "input",
            tmp_dir=run_dir / "tmp",
            home_dir=run_dir / "home",
        )

    def free_bytes(self) -> int | None:
        return 10 * 1024 * 1024 * 1024

    async def prepare(
        self,
        *,
        run_id: UUID,
        repo_full_name: str,
        head_sha: str,
    ) -> RunPaths:
        self.prepared.append(run_id)
        if self.prepare_error is not None:
            raise self.prepare_error
        paths = self.paths(run_id)
        paths.repo_dir.mkdir(parents=True, exist_ok=True)
        paths.input_dir.mkdir(parents=True, exist_ok=True)
        return paths

    async def write_inputs(
        self,
        run_id: UUID,
        *,
        task: Mapping[str, object],
        pr: Mapping[str, object],
        diff: bytes,
        comments: Sequence[Mapping[str, object]],
    ) -> None:
        self.inputs[run_id] = {
            "task": dict(task),
            "pr": dict(pr),
            "diff": diff,
            "comments": list(comments),
        }
        # Mirror CheckoutManager: a real executor reads the files from disk, so a
        # fake that only kept them in memory would hide path bugs (D-138).
        paths = self.paths(run_id)
        paths.input_dir.mkdir(parents=True, exist_ok=True)
        for name, document in (
            ("task.json", dict(task)),
            ("pr.json", dict(pr)),
            ("comments.json", list(comments)),
        ):
            (paths.input_dir / name).write_text(
                json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
        (paths.input_dir / "diff.patch").write_bytes(diff)

    async def lock_down(self, run_id: UUID) -> None:
        self.locked_down.append(run_id)

    async def status_porcelain(self, run_id: UUID) -> str:
        return self.status

    async def local_diff(
        self,
        *,
        run_id: UUID,
        repo_full_name: str,
        base_sha: str,
        head_sha: str,
    ) -> bytes:
        return b""

    async def cleanup(self, run_id: UUID) -> None:
        self.cleaned.append(run_id)
        shutil.rmtree(self.paths(run_id).run_dir, ignore_errors=True)

    async def cleanup_stale(
        self,
        *,
        active_run_ids: frozenset[UUID],
        older_than: timedelta = timedelta(hours=24),
    ) -> list[UUID]:
        return []


class SuccessExecutor:
    def __init__(
        self,
        *,
        status: ExecutionStatus = ExecutionStatus.PUBLISHED,
        error: Exception | None = None,
    ) -> None:
        self.status = status
        self.error = error
        self.contexts: list[RunContext] = []

    async def execute(self, context: RunContext) -> ExecutionResult:
        self.contexts.append(context)
        if self.error is not None:
            raise self.error
        return ExecutionResult(
            status=self.status,
            review_id=555,
            review_url="https://github.com/borissmorodin/yandex-takehome/pull/42#pullrequestreview-555",
            opencode_session_id="session-1",
            opencode_exit_code=0,
            review_complete=True,
            suspected_injection=False,
        )


class BlockingExecutor:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def execute(self, context: RunContext) -> ExecutionResult:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return ExecutionResult(status=ExecutionStatus.PUBLISHED, review_id=1)


def _insert_job(
    database_url: str,
    *,
    head_sha: str = HEAD_SHA,
    status: str = JobStatus.QUEUED.value,
    available_at: datetime | None = None,
    transient_attempts: int = 0,
    pr_number: int = PR_NUMBER,
    locked_by: str | None = None,
    lease_expires_at: datetime | None = None,
    dedup_suffix: str | None = None,
) -> UUID:
    job_id = uuid4()
    now = datetime.now(UTC)
    available = available_at if available_at is not None else now - timedelta(seconds=1)
    execute(
        database_url,
        """
        INSERT INTO jobs (
            id, dedup_key, repo_full_name, pr_number, head_sha, purpose, trigger,
            status, available_at, transient_attempts, locked_by, locked_at,
            lease_expires_at, created_at, updated_at
        )
        VALUES (
            :id, :dedup_key, :repo, :pr_number, :head_sha, 'review', 'webhook',
            :status, :available_at, :attempts, :locked_by, :locked_at,
            :lease, :now, :now
        )
        """,
        {
            "id": job_id,
            "dedup_key": dedup_suffix or f"seed#{job_id}",
            "repo": REPO_FULL_NAME,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "status": status,
            "available_at": available,
            "attempts": transient_attempts,
            "locked_by": locked_by,
            "locked_at": now if locked_by is not None else None,
            "lease": lease_expires_at,
            "now": now,
        },
    )
    return job_id


def _insert_run(
    database_url: str,
    job_id: UUID,
    *,
    head_sha: str = HEAD_SHA,
    status: str = RunStatus.PREPARING.value,
    pr_number: int = PR_NUMBER,
) -> UUID:
    run_id = uuid4()
    now = datetime.now(UTC)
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
            "id": run_id,
            "job_id": job_id,
            "repo": REPO_FULL_NAME,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "status": status,
            "now": now,
        },
    )
    return run_id


def _insert_lock(
    database_url: str,
    run_id: UUID,
    *,
    lease_expires_at: datetime,
    pr_number: int = PR_NUMBER,
) -> None:
    now = datetime.now(UTC)
    execute(
        database_url,
        """
        INSERT INTO pr_locks (
            repo_full_name, pr_number, run_id, locked_at, lease_expires_at
        )
        VALUES (:repo, :pr_number, :run_id, :now, :lease)
        """,
        {
            "repo": REPO_FULL_NAME,
            "pr_number": pr_number,
            "run_id": run_id,
            "now": now,
            "lease": lease_expires_at,
        },
    )


def _job(database_url: str, job_id: UUID) -> dict[str, Any]:
    rows = fetch_all(
        database_url,
        """
        SELECT status, dead_letter, transient_attempts, repair_attempts,
               last_error_code, last_error_message, locked_by,
               lease_expires_at, available_at, finished_at
        FROM jobs WHERE id = :id
        """,
        {"id": job_id},
    )
    assert len(rows) == 1
    return rows[0]


def _runs(database_url: str, job_id: UUID) -> list[dict[str, Any]]:
    return fetch_all(
        database_url,
        """
        SELECT id, status, error_code, error_message, checkout_ms, review_id,
               review_url, published_at, review_complete, incomplete_reason,
               suspected_injection, tokens_input, tokens_output, opencode_ms,
               validation_ms, publication_ms, wall_time_ms,
               opencode_session_id, cpu_ms, peak_memory_mb, finished_at
        FROM runs WHERE job_id = :id ORDER BY created_at
        """,
        {"id": job_id},
    )


def _locks(database_url: str) -> list[dict[str, Any]]:
    return fetch_all(
        database_url,
        "SELECT repo_full_name, pr_number, run_id, lease_expires_at FROM pr_locks",
    )


def test_processes_job_with_real_checkout_and_inputs(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    bare = create_bare_repo(tmp_path)
    settings = _settings(database_url, tmp_path)

    class InspectingExecutor:
        def __init__(self) -> None:
            self.task: dict[str, Any] | None = None
            self.repo_head: str | None = None
            self.repo_status: str | None = None
            self.input_mode: int | None = None
            self.context: RunContext | None = None

        async def execute(self, context: RunContext) -> ExecutionResult:
            import json

            self.context = context
            input_dir = context.paths.input_dir
            self.task = json.loads((input_dir / "task.json").read_text(encoding="utf-8"))
            self.repo_head = _git("rev-parse", "HEAD", cwd=context.paths.repo_dir)
            self.repo_status = _git("status", "--porcelain", cwd=context.paths.repo_dir)
            self.input_mode = (input_dir / "task.json").stat().st_mode
            return ExecutionResult(
                status=ExecutionStatus.PUBLISHED,
                review_id=555,
                review_complete=True,
                opencode_session_id="session-1",
            )

    executor = InspectingExecutor()
    github = FakeGitHub(
        pr=_pr(head_sha=bare.head_sha),
        diff=b"diff --git a/src/app.py b/src/app.py\n",
    )
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    job_id = _insert_job(database_url, head_sha=bare.head_sha)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
            worker_id="worker-a",
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.COMPLETED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.DONE.value
    assert job["dead_letter"] is False
    assert job["locked_by"] is None
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    run = runs[0]
    assert run["status"] == RunStatus.PUBLISHED.value
    assert run["review_id"] == 555
    assert run["checkout_ms"] is not None
    assert run["opencode_session_id"] == "session-1"
    assert _locks(database_url) == []
    assert not checkout.paths(run["id"]).run_dir.exists()

    assert executor.task is not None
    assert executor.task["run_id"] == str(run["id"])
    assert executor.task["head_sha"] == bare.head_sha
    assert executor.task["repo"] == REPO_FULL_NAME
    # C resolves ``auto`` from pr.json title/body before B runs (D-130).
    assert executor.task["review_language"] == "en"
    assert executor.repo_head == bare.head_sha
    assert executor.repo_status == ""
    assert executor.input_mode is not None
    assert executor.input_mode & 0o222 == 0
    assert executor.context is not None
    assert executor.context.started_at is not None
    assert executor.context.deadline is not None
    assert 3500 <= (executor.context.deadline - executor.context.started_at).total_seconds() <= 3600
    assert executor.context.repair_attempts == 0
    assert executor.context.review_id is None


def test_no_executor_fails_closed(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.FAILED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.FAILED.value
    assert job["dead_letter"] is True
    assert job["last_error_code"] == "runner_not_configured"
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["status"] == RunStatus.FAILED.value
    assert runs[0]["error_code"] == "runner_not_configured"
    assert checkout.cleaned == [runs[0]["id"]]
    assert _locks(database_url) == []


def test_not_available_job_is_not_claimed(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(
        database_url,
        available_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.IDLE
    assert _job(database_url, job_id)["status"] == JobStatus.QUEUED.value
    assert github.calls == []


def test_concurrent_workers_claim_one_job(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        executor = BlockingExecutor()
        worker_a = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
            worker_id="worker-a",
        )
        worker_b = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
            worker_id="worker-b",
        )
        task_a = asyncio.create_task(worker_a.process_next())
        await asyncio.wait_for(executor.started.wait(), timeout=5)
        result_b = await worker_b.process_next()
        executor.release.set()
        result_a = await asyncio.wait_for(task_a, timeout=5)
        return result_a, result_b, executor.calls

    result_a, result_b, calls = _run_scenario(settings, scenario)

    assert result_a.outcome is WorkerOutcome.COMPLETED
    assert result_b.outcome is WorkerOutcome.IDLE
    assert calls == 1
    assert len(_runs(database_url, job_id)) == 1


def test_per_pr_lock_requeues_second_job(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    first_job = _insert_job(database_url, dedup_suffix="seed#one")
    second_job = _insert_job(database_url, dedup_suffix="seed#two")

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        executor = BlockingExecutor()
        worker_a = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
            worker_id="worker-a",
        )
        worker_b = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
            worker_id="worker-b",
        )
        task_a = asyncio.create_task(worker_a.process_next())
        await asyncio.wait_for(executor.started.wait(), timeout=5)
        result_b = await worker_b.process_next()
        jobs_during = await asyncio.to_thread(
            fetch_all,
            database_url,
            "SELECT id, status, available_at FROM jobs ORDER BY dedup_key",
        )
        locks_during = await asyncio.to_thread(_locks, database_url)
        executor.release.set()
        result_a = await asyncio.wait_for(task_a, timeout=5)
        return result_a, result_b, jobs_during, locks_during

    result_a, result_b, jobs_during, locks_during = _run_scenario(settings, scenario)

    assert result_a.outcome is WorkerOutcome.COMPLETED
    assert result_b.outcome is WorkerOutcome.PR_LOCKED
    assert len(locks_during) == 1
    statuses = {row["id"]: row for row in jobs_during}
    busy = statuses[second_job]
    assert busy["status"] == JobStatus.QUEUED.value
    delta = busy["available_at"] - datetime.now(UTC)
    assert timedelta(seconds=20) < delta < timedelta(seconds=40)
    assert first_job not in statuses or statuses[first_job]["status"] == JobStatus.CLAIMED.value
    assert len(_runs(database_url, second_job)) == 0


def test_per_pr_lock_does_not_block_other_pr(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    first_job = _insert_job(database_url, pr_number=PR_NUMBER, dedup_suffix="seed#pr42")
    second_job = _insert_job(database_url, pr_number=PR_NUMBER + 1, dedup_suffix="seed#pr43")

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        blocking = BlockingExecutor()
        worker_a = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=blocking,
            worker_id="worker-a",
        )
        worker_b = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(),
            worker_id="worker-b",
        )
        task_a = asyncio.create_task(worker_a.process_next())
        await asyncio.wait_for(blocking.started.wait(), timeout=5)
        result_b = await worker_b.process_next()
        locks_during = await asyncio.to_thread(_locks, database_url)
        blocking.release.set()
        result_a = await asyncio.wait_for(task_a, timeout=5)
        return result_a, result_b, locks_during

    result_a, result_b, locks_during = _run_scenario(settings, scenario)

    assert result_a.outcome is WorkerOutcome.COMPLETED
    assert result_b.outcome is WorkerOutcome.COMPLETED
    assert len(locks_during) == 1
    assert len(_runs(database_url, first_job)) == 1
    assert len(_runs(database_url, second_job)) == 1


def test_heartbeat_extends_job_and_pr_lock(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path, HEARTBEAT_SECONDS="1")
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        executor = BlockingExecutor()
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
            worker_id="worker-heartbeat",
        )
        task = asyncio.create_task(worker.process_next())
        await asyncio.wait_for(executor.started.wait(), timeout=5)
        first = await asyncio.to_thread(
            fetch_all,
            database_url,
            """
            SELECT j.lease_expires_at AS job_lease, l.lease_expires_at AS lock_lease
            FROM jobs j JOIN pr_locks l ON l.pr_number = j.pr_number
            """,
        )
        await asyncio.sleep(1.3)
        second = await asyncio.to_thread(
            fetch_all,
            database_url,
            """
            SELECT j.lease_expires_at AS job_lease, l.lease_expires_at AS lock_lease
            FROM jobs j JOIN pr_locks l ON l.pr_number = j.pr_number
            """,
        )
        executor.release.set()
        await asyncio.wait_for(task, timeout=5)
        return first, second

    first, second = _run_scenario(settings, scenario)

    assert len(first) == 1
    assert len(second) == 1
    assert second[0]["job_lease"] > first[0]["job_lease"]
    assert second[0]["lock_lease"] > first[0]["lock_lease"]


def test_lease_recovery_requeues_then_worker_completes(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    now = datetime.now(UTC)
    job_id = _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        locked_by="dead-worker",
        lease_expires_at=now - timedelta(seconds=5),
        transient_attempts=0,
    )
    run_id = _insert_run(database_url, job_id)
    _insert_lock(database_url, run_id, lease_expires_at=now - timedelta(seconds=5))
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        sweep = await Sweeper(factory, settings, checkout).run_once()
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(),
            worker_id="worker-recovered",
        )
        result = await worker.process_next()
        return sweep, result

    sweep, result = _run_scenario(settings, scenario)

    assert sweep.requeued_jobs == 1
    assert sweep.failed_jobs == 0
    assert sweep.recovered_runs == 1
    assert sweep.removed_locks == 0  # the recovery deleted the lock explicitly
    assert result.outcome is WorkerOutcome.COMPLETED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.DONE.value
    assert job["transient_attempts"] == 1
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["id"] == run_id
    assert runs[0]["status"] == RunStatus.PUBLISHED.value
    assert _locks(database_url) == []


def test_lease_recovery_exhausted_fails_dead_letter(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    now = datetime.now(UTC)
    job_id = _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        locked_by="dead-worker",
        lease_expires_at=now - timedelta(seconds=5),
        transient_attempts=2,
    )
    run_id = _insert_run(database_url, job_id, status=RunStatus.RUNNING.value)
    _insert_lock(database_url, run_id, lease_expires_at=now - timedelta(seconds=5))
    checkout = FakeCheckout(tmp_path)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        return await Sweeper(factory, settings, checkout).run_once()

    sweep = _run_scenario(settings, scenario)

    assert sweep.failed_jobs == 1
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.FAILED.value
    assert job["dead_letter"] is True
    assert job["last_error_code"] == "worker_lease_expired"
    runs = _runs(database_url, job_id)
    assert runs[0]["status"] == RunStatus.FAILED.value
    assert runs[0]["error_code"] == "worker_lease_expired"
    assert _locks(database_url) == []


def test_stale_head_sha_is_superseded(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr(head_sha=NEW_HEAD_SHA))
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url, head_sha=HEAD_SHA)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SUPERSEDED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.SUPERSEDED.value
    assert job["last_error_code"] == "head_sha_changed"
    assert _runs(database_url, job_id) == []
    assert checkout.prepared == []


def test_stale_head_sha_supersedes_existing_run(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr(head_sha=NEW_HEAD_SHA))
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url, head_sha=HEAD_SHA)
    run_id = _insert_run(database_url, job_id)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SUPERSEDED
    assert result.run_id == run_id
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["status"] == RunStatus.SUPERSEDED.value
    assert checkout.cleaned == [run_id]
    assert _locks(database_url) == []


@pytest.mark.parametrize(
    ("state", "draft", "merged", "reason"),
    [
        ("closed", False, False, "pr_not_open"),
        ("open", True, False, "pr_draft"),
        ("open", False, True, "pr_merged"),
    ],
)
def test_pr_state_filters_skip(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    state: str,
    draft: bool,
    merged: bool,
    reason: str,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr(state=state, draft=draft, merged=merged))
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SKIPPED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.SKIPPED.value
    assert job["last_error_code"] == reason
    assert _runs(database_url, job_id) == []
    assert checkout.prepared == []


def test_repo_removed_from_allowlist_is_skipped(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path, ALLOWLIST_REPOS="someone/else")
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SKIPPED
    assert _job(database_url, job_id)["last_error_code"] == "repo_not_allowlisted"
    assert github.calls == []
    assert checkout.prepared == []


def test_transient_github_error_uses_spec_backoff(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr(), error=GitHubTransientError())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        first = await worker.process_next()
        first_row = await asyncio.to_thread(_job, database_url, job_id)
        await asyncio.to_thread(
            execute,
            database_url,
            "UPDATE jobs SET available_at = :now WHERE id = :id",
            {"now": datetime.now(UTC), "id": job_id},
        )
        second = await worker.process_next()
        second_row = await asyncio.to_thread(_job, database_url, job_id)
        await asyncio.to_thread(
            execute,
            database_url,
            "UPDATE jobs SET available_at = :now WHERE id = :id",
            {"now": datetime.now(UTC), "id": job_id},
        )
        third = await worker.process_next()
        return first, first_row, second, second_row, third

    first, first_row, second, second_row, third = _run_scenario(settings, scenario)

    assert first.outcome is WorkerOutcome.REQUEUED
    assert first_row["status"] == JobStatus.QUEUED.value
    assert first_row["transient_attempts"] == 1
    delay = first_row["available_at"] - datetime.now(UTC)
    assert timedelta(seconds=25) < delay < timedelta(seconds=35)
    assert second.outcome is WorkerOutcome.REQUEUED
    assert second_row["transient_attempts"] == 2
    delay = second_row["available_at"] - datetime.now(UTC)
    assert timedelta(seconds=100) < delay < timedelta(seconds=140)
    assert third.outcome is WorkerOutcome.FAILED
    final = _job(database_url, job_id)
    assert final["status"] == JobStatus.FAILED.value
    assert final["dead_letter"] is True


def test_rate_limit_uses_retry_after(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr(), error=GitHubRateLimitError(7.0))
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.REQUEUED
    available = _job(database_url, job_id)["available_at"]
    delta = available - datetime.now(UTC)
    assert timedelta(seconds=5) < delta < timedelta(seconds=9)


def test_github_auth_error_fails_job(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr(), error=GitHubAuthError())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.FAILED
    job = _job(database_url, job_id)
    assert job["last_error_code"] == "auth_failed"
    assert job["dead_letter"] is True
    assert _runs(database_url, job_id) == []


def test_checkout_auth_error_fails_run(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    checkout.prepare_error = CheckoutAuthError("auth_failed")
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.FAILED
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["status"] == RunStatus.FAILED.value
    assert runs[0]["error_code"] == "auth_failed"
    assert checkout.cleaned == [runs[0]["id"]]
    assert _locks(database_url) == []


def test_checkout_sha_not_found_supersedes_run(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    checkout.prepare_error = CheckoutShaNotFoundError()
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SUPERSEDED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.SUPERSEDED.value
    runs = _runs(database_url, job_id)
    assert runs[0]["status"] == RunStatus.SUPERSEDED.value
    assert _locks(database_url) == []


def test_head_sha_mismatch_is_superseded(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    checkout.prepare_error = CheckoutSupersededError()
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SUPERSEDED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.SUPERSEDED.value
    assert job["last_error_code"] == "head_sha_mismatch"
    runs = _runs(database_url, job_id)
    assert runs[0]["status"] == RunStatus.SUPERSEDED.value
    assert _locks(database_url) == []


def test_checkout_transient_requeues_and_reuses_run(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    checkout.prepare_error = CheckoutError("checkout_failed")
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(),
        )
        first = await worker.process_next()
        first_runs = await asyncio.to_thread(_runs, database_url, job_id)
        checkout.prepare_error = None
        await asyncio.to_thread(
            execute,
            database_url,
            "UPDATE jobs SET available_at = :now WHERE id = :id",
            {"now": datetime.now(UTC), "id": job_id},
        )
        second = await worker.process_next()
        return first, first_runs, second

    first, first_runs, second = _run_scenario(settings, scenario)

    assert first.outcome is WorkerOutcome.REQUEUED
    assert len(first_runs) == 1
    assert first_runs[0]["status"] == RunStatus.PREPARING.value
    assert first_runs[0]["id"] in checkout.cleaned
    assert _job(database_url, job_id)["transient_attempts"] == 1
    assert second.outcome is WorkerOutcome.COMPLETED
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["id"] == first_runs[0]["id"]
    assert runs[0]["status"] == RunStatus.PUBLISHED.value


def test_requeue_does_not_cleanup_before_next_claim(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    bare = create_bare_repo(tmp_path)
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr(head_sha=bare.head_sha))
    checkout = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    job_id = _insert_job(database_url, head_sha=bare.head_sha)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker_a = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(status=ExecutionStatus.RETRY),
            worker_id="worker-a",
        )
        result_a = await worker_a.process_next()
        runs_a = await asyncio.to_thread(_runs, database_url, job_id)
        run_id = runs_a[0]["id"]
        run_dir_exists_after_requeue = checkout.paths(run_id).run_dir.exists()
        await asyncio.to_thread(
            execute,
            database_url,
            "UPDATE jobs SET available_at = :now WHERE id = :id",
            {"now": datetime.now(UTC), "id": job_id},
        )
        worker_b = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(),
            worker_id="worker-b",
        )
        result_b = await worker_b.process_next()
        return result_a, result_b, run_id, run_dir_exists_after_requeue

    result_a, result_b, run_id, run_dir_exists_after_requeue = _run_scenario(settings, scenario)

    # The old worker must leave the checkout for the next owner; the next
    # prepare() resets it safely (including read-only bits from lock_down).
    assert result_a.outcome is WorkerOutcome.REQUEUED
    assert run_dir_exists_after_requeue is True
    assert result_b.outcome is WorkerOutcome.COMPLETED
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["id"] == run_id
    assert runs[0]["status"] == RunStatus.PUBLISHED.value
    assert not checkout.paths(run_id).run_dir.exists()


def test_dirty_checkout_fails_closed(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    checkout.status = "?? injected.py\n"
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(),
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.FAILED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.FAILED.value
    assert job["last_error_code"] == "checkout_modified"
    assert _runs(database_url, job_id)[0]["error_code"] == "checkout_modified"


def test_worker_does_not_log_secrets_or_pr_text(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr(), diff=DIFF_MARKER)
    checkout = FakeCheckout(tmp_path)
    _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(),
        )
        return await worker.process_next()

    caplog.set_level(logging.DEBUG)
    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.COMPLETED
    assert TOKEN not in caplog.text
    assert PR_TITLE_MARKER not in caplog.text
    assert DIFF_MARKER.decode() not in caplog.text


def test_low_disk_does_not_claim(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            free_space_provider=lambda: 1024,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.IDLE
    assert result.reason == "disk_low"
    assert _job(database_url, job_id)["status"] == JobStatus.QUEUED.value
    assert github.calls == []


def test_processing_disabled_does_not_claim(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path, PROCESSING_ENABLED="false")
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.IDLE
    assert _job(database_url, job_id)["status"] == JobStatus.QUEUED.value


def test_stop_request_prevents_claim(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(factory, settings, github=github, checkout=checkout)
        worker.request_stop()
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.IDLE
    assert result.reason == "stopped"
    assert _job(database_url, job_id)["status"] == JobStatus.QUEUED.value


def test_executor_error_fails_closed(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(error=RuntimeError("boom")),
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.FAILED
    assert _job(database_url, job_id)["last_error_code"] == "runner_error"
    assert _runs(database_url, job_id)[0]["status"] == RunStatus.FAILED.value


def test_execution_retry_requeues_job(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(status=ExecutionStatus.RETRY),
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.REQUEUED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.QUEUED.value
    assert job["transient_attempts"] == 1
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["status"] == RunStatus.PREPARING.value
    assert _locks(database_url) == []


def test_execution_skipped_updates_job_and_run(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=SuccessExecutor(status=ExecutionStatus.SKIPPED),
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SKIPPED
    assert _job(database_url, job_id)["status"] == JobStatus.SKIPPED.value
    assert _runs(database_url, job_id)[0]["status"] == RunStatus.SKIPPED.value
    assert _runs(database_url, job_id)[0]["review_id"] is None
    assert _locks(database_url) == []


def test_job_superseded_before_executor_skips_executor(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    job_id = _insert_job(database_url)

    class SupersedingCheckout(FakeCheckout):
        async def prepare(
            self,
            *,
            run_id: UUID,
            repo_full_name: str,
            head_sha: str,
        ) -> RunPaths:
            paths = await super().prepare(
                run_id=run_id,
                repo_full_name=repo_full_name,
                head_sha=head_sha,
            )
            await asyncio.to_thread(
                execute,
                database_url,
                "UPDATE jobs SET status='superseded', finished_at=:now WHERE id=:id",
                {"now": datetime.now(UTC), "id": job_id},
            )
            return paths

    checkout = SupersedingCheckout(tmp_path)
    executor = SuccessExecutor()

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SUPERSEDED
    assert executor.contexts == []
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.SUPERSEDED.value
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    # F-1: the stale worker must not touch the run, lock or directory of a job
    # it no longer owns.
    assert runs[0]["status"] == RunStatus.PREPARING.value
    assert runs[0]["review_id"] is None
    assert len(_locks(database_url)) == 1
    assert checkout.cleaned == []


def test_job_superseded_during_executor_does_not_publish(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        executor = BlockingExecutor()
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
        )
        task = asyncio.create_task(worker.process_next())
        await asyncio.wait_for(executor.started.wait(), timeout=5)
        await asyncio.to_thread(
            execute,
            database_url,
            "UPDATE jobs SET status='superseded', finished_at=:now WHERE id=:id",
            {"now": datetime.now(UTC), "id": job_id},
        )
        executor.release.set()
        return await asyncio.wait_for(task, timeout=5)

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SUPERSEDED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.SUPERSEDED.value
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    # F-1: B was running (started_at set, status running), but the stale
    # worker must leave the run, lock and directory untouched.
    assert runs[0]["status"] == RunStatus.RUNNING.value
    assert runs[0]["review_id"] is None
    assert len(_locks(database_url)) == 1
    assert checkout.cleaned == []


def test_worker_startup_requires_migrated_schema(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    unmigrated = postgres_database(migrate=False)
    migrated = postgres_database()
    for database_url, should_fail in ((unmigrated, True), (migrated, False)):
        engine = create_engine(_settings(database_url, tmp_path))
        try:
            if should_fail:
                with pytest.raises(RuntimeError, match="schema is not at head"):
                    asyncio.run(verify_schema(engine))
            else:
                asyncio.run(verify_schema(engine))
        finally:
            asyncio.run(engine.dispose())


def test_lease_loss_during_executor_leaves_new_owner_state(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(pr=_pr())
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        executor = BlockingExecutor()
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
            worker_id="worker-old",
        )
        task = asyncio.create_task(worker.process_next())
        await asyncio.wait_for(executor.started.wait(), timeout=5)
        await asyncio.to_thread(
            execute,
            database_url,
            """
            UPDATE jobs
            SET locked_by = 'worker-new', lease_expires_at = :lease
            WHERE id = :id
            """,
            {"lease": datetime.now(UTC) + timedelta(minutes=5), "id": job_id},
        )
        executor.release.set()
        return await asyncio.wait_for(task, timeout=5)

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.REQUEUED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.CLAIMED.value
    assert job["locked_by"] == "worker-new"
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["status"] == RunStatus.RUNNING.value
    assert len(_locks(database_url)) == 1
    assert checkout.cleaned == []


def test_terminal_job_with_active_pr_lock_is_not_requeued(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    now = datetime.now(UTC)
    job_id = _insert_job(
        database_url,
        dedup_suffix="seed#target",
        available_at=now - timedelta(seconds=10),
    )
    other_job = _insert_job(database_url, dedup_suffix="seed#other")
    other_run = _insert_run(database_url, other_job)
    _insert_lock(database_url, other_run, lease_expires_at=now + timedelta(minutes=5))

    class SupersedingGitHub(FakeGitHub):
        async def get_pull_request(self, repo_full_name: str, pr_number: int) -> Any:
            await asyncio.to_thread(
                execute,
                database_url,
                "UPDATE jobs SET status='superseded', finished_at=:now WHERE id=:id",
                {"now": datetime.now(UTC), "id": job_id},
            )
            return await super().get_pull_request(repo_full_name, pr_number)

    checkout = FakeCheckout(tmp_path)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=SupersedingGitHub(pr=_pr()),
            checkout=checkout,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SUPERSEDED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.SUPERSEDED.value
    assert _runs(database_url, job_id) == []
    locks = _locks(database_url)
    assert len(locks) == 1
    assert locks[0]["run_id"] == other_run
    assert checkout.prepared == []


def test_worker_implements_executor_protocol() -> None:
    executor: RunExecutor = SuccessExecutor()
    assert executor is not None


class FixedExecutor:
    def __init__(self, result: ExecutionResult) -> None:
        self.result = result
        self.contexts: list[RunContext] = []

    async def execute(self, context: RunContext) -> ExecutionResult:
        self.contexts.append(context)
        return self.result


def test_execution_result_persists_review_and_timing_fields(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    published_at = datetime.now(UTC)
    executor = FixedExecutor(
        ExecutionResult(
            status=ExecutionStatus.PUBLISHED,
            reason="published",
            review_id=777,
            review_url="https://github.com/owner/repo/pull/42#pullrequestreview-777",
            published_at=published_at,
            review_complete=False,
            incomplete_reason="inline_position_invalid",
            suspected_injection=True,
            tokens_input=11,
            tokens_output=7,
            opencode_session_id="session-persist",
            opencode_exit_code=0,
            opencode_ms=1200,
            validation_ms=34,
            publication_ms=56,
            wall_time_ms=1300,
            cpu_ms=4200,
            peak_memory_mb=300,
            repair_attempted=True,
        )
    )

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.COMPLETED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.DONE.value
    assert job["repair_attempts"] == 1
    run = _runs(database_url, job_id)[0]
    assert run["review_id"] == 777
    assert run["review_url"].endswith("#pullrequestreview-777")
    assert run["published_at"] is not None
    assert run["review_complete"] is False
    assert run["incomplete_reason"] == "inline_position_invalid"
    assert run["suspected_injection"] is True
    assert run["tokens_input"] == 11
    assert run["tokens_output"] == 7
    assert run["opencode_ms"] == 1200
    assert run["validation_ms"] == 34
    assert run["publication_ms"] == 56
    assert run["wall_time_ms"] == 1300
    assert run["cpu_ms"] == 4200
    assert run["peak_memory_mb"] == 300
    assert run["opencode_session_id"] == "session-persist"


def test_dry_run_result_persists_skipped_state_and_artifact_path(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    artifact = tmp_path / "artifacts" / "review_result.json"
    executor = FixedExecutor(
        ExecutionResult(
            status=ExecutionStatus.SKIPPED,
            reason="dry_run",
            artifact_path=str(artifact),
            review_complete=True,
            dead_letter=False,
        )
    )

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SKIPPED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.SKIPPED.value
    assert job["dead_letter"] is False
    assert job["last_error_code"] == "dry_run"
    assert str(artifact) in job["last_error_message"]
    run = _runs(database_url, job_id)[0]
    assert run["status"] == RunStatus.SKIPPED.value
    assert run["error_code"] == "dry_run"
    assert str(artifact) in run["error_message"]
    assert _locks(database_url) == []


def test_retry_result_propagates_retry_after_and_repair_attempt(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    executor = FixedExecutor(
        ExecutionResult(
            status=ExecutionStatus.RETRY,
            reason="provider_network",
            retry_after_seconds=0.0,
            repair_attempted=True,
        )
    )

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.REQUEUED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.QUEUED.value
    assert job["transient_attempts"] == 1
    assert job["repair_attempts"] == 1
    run = _runs(database_url, job_id)[0]
    assert run["status"] == RunStatus.PREPARING.value
    assert _locks(database_url) == []


def test_published_without_review_id_fails_closed(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    executor = FixedExecutor(ExecutionResult(status=ExecutionStatus.PUBLISHED, review_id=None))

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.FAILED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.FAILED.value
    assert job["last_error_code"] == "review_id_missing"
    assert job["dead_letter"] is True
    run = _runs(database_url, job_id)[0]
    assert run["status"] == RunStatus.FAILED.value
    assert run["review_id"] is None


def test_unique_review_per_head_sha_is_enforced(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    _insert_job(database_url)
    executor = FixedExecutor(ExecutionResult(status=ExecutionStatus.PUBLISHED, review_id=555))

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    assert _run_scenario(settings, scenario).outcome is WorkerOutcome.COMPLETED

    second_job_id = _insert_job(database_url, dedup_suffix="second-job")
    now = datetime.now(UTC)
    with pytest.raises(IntegrityError):
        execute(
            database_url,
            """
            INSERT INTO runs (
                id, job_id, repo_full_name, pr_number, head_sha, status,
                review_id, started_at, created_at, updated_at
            )
            VALUES (
                :id, :job_id, :repo, :pr_number, :head_sha, 'published',
                556, :now, :now, :now
            )
            """,
            {
                "id": uuid4(),
                "job_id": second_job_id,
                "repo": REPO_FULL_NAME,
                "pr_number": PR_NUMBER,
                "head_sha": HEAD_SHA,
                "now": now,
            },
        )


def test_build_worker_wires_executor_with_publication_timeout(tmp_path: Path) -> None:
    from app.executor import ReviewExecutor
    from app.github import GitHubClient
    from app.publisher import Publisher
    from app.worker import _build_worker

    settings = _settings(
        "postgresql+asyncpg://reviewer:test-only@127.0.0.1:1/reviewer",
        tmp_path,
        PUBLICATION_TIMEOUT_SECONDS="60",
    )

    runtime = _build_worker(settings)

    executor = runtime.worker._executor
    assert isinstance(executor, ReviewExecutor)
    publisher = executor._publisher
    assert isinstance(publisher, Publisher)
    client = publisher._github
    assert isinstance(client, GitHubClient)
    assert client._client.timeout.read == 60.0
    assert runtime.publisher_github is client

    async def close() -> None:
        await runtime.runner.aclose()
        await runtime.publisher_github.aclose()
        await runtime.github.aclose()
        await runtime.engine.dispose()

    asyncio.run(close())


def _load_duplicate_worker_module() -> Any:
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[1] / "app" / "worker.py"
    spec = importlib.util.spec_from_file_location("app_worker_duplicate_t10", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["app_worker_duplicate_t10"] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop("app_worker_duplicate_t10", None)
    return module


def test_published_result_from_duplicate_module_persists_review_fields(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    """Regression for the live-run ``python -m app.worker`` double import (T-10).

    A second copy of ``app.worker`` exists in the process (as it did when the
    module ran as ``__main__`` and was imported again by ``app.executor``), so
    ``ExecutionResult.status`` is a member of the *other* ``ExecutionStatus``
    class. Equality by value must still persist ``review_id``.
    """
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    published_at = datetime.now(UTC)

    duplicate = _load_duplicate_worker_module()
    assert duplicate.ExecutionStatus is not ExecutionStatus
    foreign_result = duplicate.ExecutionResult(
        status=duplicate.ExecutionStatus.PUBLISHED,
        reason="published",
        review_id=123,
        review_url="https://github.com/owner/repo/pull/42#pullrequestreview-123",
        published_at=published_at,
        dead_letter=False,
    )
    executor = FixedExecutor(foreign_result)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.COMPLETED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.DONE.value
    run = _runs(database_url, job_id)[0]
    assert run["status"] == RunStatus.PUBLISHED.value
    assert run["review_id"] == 123
    assert run["review_url"].endswith("#pullrequestreview-123")
    assert run["published_at"] is not None
    assert run["error_code"] is None
    assert run["error_message"] is None


def test_foreign_retry_status_requeues_instead_of_key_error(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    """A duplicate-class RETRY must requeue, not raise ``KeyError`` (T-10)."""
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)

    duplicate = _load_duplicate_worker_module()
    executor = FixedExecutor(
        duplicate.ExecutionResult(
            status=duplicate.ExecutionStatus.RETRY,
            reason="provider_network",
            retry_after_seconds=0.0,
        )
    )

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.REQUEUED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.QUEUED.value
    assert job["transient_attempts"] == 1


def test_non_published_result_with_review_id_logs_unexpected_review_id(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    executor = FixedExecutor(
        ExecutionResult(
            status=ExecutionStatus.SKIPPED,
            reason="dry_run",
            review_id=999,
            dead_letter=False,
        )
    )

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    with caplog.at_level(logging.ERROR, logger="app.worker"):
        result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SKIPPED
    assert "worker_unexpected_review_id" in caplog.text
    run = _runs(database_url, job_id)[0]
    assert run["review_id"] is None


def _run_status_by_id(database_url: str, run_id: UUID) -> str:
    rows = fetch_all(database_url, "SELECT status FROM runs WHERE id = :id", {"id": run_id})
    assert len(rows) == 1
    return str(rows[0]["status"])


class StageRecorderExecutor:
    """Fake executor that reports spec §2.2 stages and records run status."""

    def __init__(self, database_url: str, stages: Sequence[RunStage]) -> None:
        self._database_url = database_url
        self._stages = stages
        self.observed: list[tuple[str, str]] = []

    async def execute(self, context: RunContext) -> ExecutionResult:
        assert context.stage_reporter is not None
        self.observed.append(
            (
                "start",
                await asyncio.to_thread(_run_status_by_id, self._database_url, context.run_id),
            )
        )
        for stage in self._stages:
            await context.stage_reporter(stage)
            self.observed.append(
                (
                    stage.value,
                    await asyncio.to_thread(_run_status_by_id, self._database_url, context.run_id),
                )
            )
        return ExecutionResult(
            status=ExecutionStatus.PUBLISHED,
            reason="published",
            review_id=919,
            review_complete=True,
        )


def test_worker_reports_validating_and_publishing_stages(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    executor = StageRecorderExecutor(
        database_url,
        [RunStage.VALIDATING, RunStage.PUBLISHING],
    )

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        result = await worker.process_next()
        return result, await asyncio.to_thread(_runs, database_url, job_id)

    result, runs = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.COMPLETED
    assert executor.observed == [
        ("start", RunStatus.RUNNING.value),
        (RunStage.VALIDATING.value, RunStatus.VALIDATING.value),
        (RunStage.PUBLISHING.value, RunStatus.PUBLISHING.value),
    ]
    assert runs[0]["status"] == RunStatus.PUBLISHED.value


def test_worker_reports_repairing_stage(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    _insert_job(database_url)
    executor = StageRecorderExecutor(
        database_url,
        [
            RunStage.VALIDATING,
            RunStage.REPAIRING,
            RunStage.RUNNING,
            RunStage.VALIDATING,
            RunStage.PUBLISHING,
        ],
    )

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.COMPLETED
    assert [stage for stage, _ in executor.observed] == [
        "start",
        RunStage.VALIDATING.value,
        RunStage.REPAIRING.value,
        RunStage.RUNNING.value,
        RunStage.VALIDATING.value,
        RunStage.PUBLISHING.value,
    ]
    assert executor.observed[2][1] == RunStatus.REPAIRING.value
    # spec §2.2: repairing -> running once the repair B call starts (F-3).
    assert executor.observed[3][1] == RunStatus.RUNNING.value


class OwnershipLossExecutor:
    """Simulates a worker that lost the job while the executor was running."""

    def __init__(self, database_url: str, job_id: UUID) -> None:
        self._database_url = database_url
        self._job_id = job_id
        self.error: Exception | None = None

    async def execute(self, context: RunContext) -> ExecutionResult:
        assert context.stage_reporter is not None
        await asyncio.to_thread(
            execute,
            self._database_url,
            "UPDATE jobs SET locked_by = 'worker-new' WHERE id = :id",
            {"id": self._job_id},
        )
        try:
            await context.stage_reporter(RunStage.VALIDATING)
        except Exception as exc:  # pragma: no cover - the regression under test
            self.error = exc
            raise
        return ExecutionResult(
            status=ExecutionStatus.PUBLISHED,
            reason="published",
            review_id=920,
        )


def test_stage_reporter_ignores_lost_ownership(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    executor = OwnershipLossExecutor(database_url, job_id)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
            worker_id="worker-old",
        )
        result = await worker.process_next()
        return result, await asyncio.to_thread(_runs, database_url, job_id)

    result, runs = _run_scenario(settings, scenario)

    assert executor.error is None
    # The stale worker wrote nothing for a job it no longer owns; the final
    # result is likewise discarded (run_not_owned / job_not_owned).
    assert result.outcome is WorkerOutcome.REQUEUED
    assert runs[0]["status"] == RunStatus.RUNNING.value


def test_dry_run_does_not_report_stages(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path, DRY_RUN="true")
    checkout = FakeCheckout(tmp_path)
    _insert_job(database_url)

    class NoStageExecutor:
        def __init__(self) -> None:
            self.context: RunContext | None = None

        async def execute(self, context: RunContext) -> ExecutionResult:
            self.context = context
            return ExecutionResult(
                status=ExecutionStatus.SKIPPED,
                reason="dry_run",
                dead_letter=False,
            )

    executor = NoStageExecutor()

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.SKIPPED
    assert executor.context is not None
    assert executor.context.stage_reporter is None


class CountingSweeper:
    def __init__(self, *, stop_after: int | None = None) -> None:
        self.calls = 0
        self._stop_after = stop_after
        self.on_call: Callable[[], None] | None = None

    async def run_once(self) -> object:
        self.calls += 1
        if self.on_call is not None:
            self.on_call()
        return None


def test_worker_runs_periodic_sweeper_and_cancels_on_stop(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    monkeypatch.setattr("app.worker.WORKER_IDLE_SLEEP_SECONDS", 0.01)
    sweeper = CountingSweeper()
    calls_at_stop: list[int] = []

    async def instant_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            sweeper=sweeper,
            executor=SuccessExecutor(),
            sweep_sleep=instant_sleep,
        )

        def request_stop() -> None:
            if sweeper.calls >= 3 and not calls_at_stop:
                calls_at_stop.append(sweeper.calls)
                worker.request_stop()

        sweeper.on_call = request_stop
        await asyncio.wait_for(worker.run_forever(), timeout=10)
        return worker

    _run_scenario(settings, scenario)

    # One startup pass plus at least two periodic passes before cancellation.
    assert calls_at_stop == [3]
    assert sweeper.calls == 3


def test_periodic_sweeper_errors_do_not_stop_the_worker(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    monkeypatch.setattr("app.worker.WORKER_IDLE_SLEEP_SECONDS", 0.01)

    class FailingSweeper:
        def __init__(self) -> None:
            self.calls = 0
            self.worker: Worker | None = None

        async def run_once(self) -> object:
            self.calls += 1
            if self.calls == 1:
                return None
            if self.calls >= 3 and self.worker is not None:
                self.worker.request_stop()
            raise RuntimeError("sweeper boom")

    sweeper = FailingSweeper()

    async def instant_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            sweeper=sweeper,
            executor=SuccessExecutor(),
            sweep_sleep=instant_sleep,
        )
        sweeper.worker = worker
        await asyncio.wait_for(worker.run_forever(), timeout=10)
        return worker

    _run_scenario(settings, scenario)

    assert sweeper.calls >= 3


def test_startup_sweeper_records_failure_without_crashing(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)

    class BrokenSweeper:
        async def run_once(self) -> object:
            raise RuntimeError("startup boom")

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            sweeper=BrokenSweeper(),
            executor=SuccessExecutor(),
        )
        worker.request_stop()
        await asyncio.wait_for(worker.run_forever(), timeout=10)

    with caplog.at_level(logging.ERROR, logger="app.worker"):
        _run_scenario(settings, scenario)

    assert "sweeper_startup_failed" in caplog.text


def test_recovery_after_restart_does_not_run_b_again(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    """A started run recovered by the sweeper must not get a second B run."""
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    now = datetime.now(UTC)
    job_id = _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        locked_by="dead-worker",
        lease_expires_at=now - timedelta(seconds=5),
    )
    run_id = _insert_run(database_url, job_id, status=RunStatus.RUNNING.value)
    _insert_lock(database_url, run_id, lease_expires_at=now - timedelta(seconds=5))
    checkout = FakeCheckout(tmp_path)
    executor = SuccessExecutor()

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        sweep = await Sweeper(factory, settings, checkout).run_once()
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
            worker_id="worker-restarted",
        )
        result = await worker.process_next()
        return sweep, result

    sweep, result = _run_scenario(settings, scenario)

    assert sweep.failed_jobs == 1
    assert result.outcome is WorkerOutcome.IDLE
    assert executor.contexts == []
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.FAILED.value
    assert job["dead_letter"] is True
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["id"] == run_id
    assert runs[0]["status"] == RunStatus.FAILED.value
    assert _locks(database_url) == []


class _ValidatingThenWaitExecutor:
    def __init__(self) -> None:
        self.reported = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(self, context: RunContext) -> ExecutionResult:
        assert context.stage_reporter is not None
        await context.stage_reporter(RunStage.VALIDATING)
        self.reported.set()
        await self.release.wait()
        return ExecutionResult(status=ExecutionStatus.PUBLISHED, review_id=921)


def test_sweeper_fails_run_that_reached_validating_stage(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    """STARTED_RUN_STATUSES fires for a status the executor really set (D-136)."""
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    executor = _ValidatingThenWaitExecutor()

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=checkout,
            executor=executor,
            worker_id="worker-validating",
        )
        task = asyncio.create_task(worker.process_next())
        await asyncio.wait_for(executor.reported.wait(), timeout=5)
        status_during = await asyncio.to_thread(_runs, database_url, job_id)
        # Simulate a crash: the lease expires and another actor currently holds
        # the job; the sweeper must fail the started run, never requeue it.
        await asyncio.to_thread(
            execute,
            database_url,
            "UPDATE jobs SET locked_by='dead-worker', lease_expires_at=:lease WHERE id=:id",
            {"lease": datetime.now(UTC) - timedelta(seconds=5), "id": job_id},
        )
        sweep = await Sweeper(factory, settings, checkout).run_once()
        executor.release.set()
        result = await asyncio.wait_for(task, timeout=5)
        return status_during, sweep, result

    status_during, sweep, result = _run_scenario(settings, scenario)

    assert status_during[0]["status"] == RunStatus.VALIDATING.value
    assert sweep.failed_jobs == 1
    assert sweep.requeued_jobs == 0
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.FAILED.value
    assert job["dead_letter"] is True
    runs = _runs(database_url, job_id)
    assert len(runs) == 1
    assert runs[0]["status"] == RunStatus.FAILED.value
    assert runs[0]["error_code"] == "worker_lease_expired"
    # The stale worker lost ownership and wrote nothing; the terminal job makes
    # the lost-outcome mapping return FAILED (the sweeper's verdict).
    assert result.outcome is WorkerOutcome.FAILED
    assert result.reason == "job_not_owned"
    assert checkout.cleaned == []


def test_build_worker_wires_lazy_container_gc() -> None:
    from app.worker import _build_worker, _LazySweeperContainerGc

    settings = _settings(
        "postgresql+asyncpg://reviewer:test-only@127.0.0.1:1/reviewer",
        Path("/tmp"),  # noqa: S108 - dummy build only, no files touched
    )

    runtime = _build_worker(settings)

    assert isinstance(runtime.sweeper_containers, _LazySweeperContainerGc)
    from app.sweeper import Sweeper

    sweeper = runtime.worker._sweeper
    assert isinstance(sweeper, Sweeper)
    assert sweeper._containers is runtime.sweeper_containers

    async def close() -> None:
        await runtime.runner.aclose()
        await asyncio.to_thread(runtime.sweeper_containers.close)
        await runtime.publisher_github.aclose()
        await runtime.github.aclose()
        await runtime.engine.dispose()

    asyncio.run(close())


def test_lazy_container_gc_degrades_when_docker_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.docker_client import DockerClientError
    from app.worker import _LazySweeperContainerGc

    def broken() -> None:
        raise DockerClientError("DockerException: socket missing")

    monkeypatch.setattr("app.worker.DockerSdkClient", broken)
    gc = _LazySweeperContainerGc()

    with caplog.at_level(logging.WARNING, logger="app.worker"):
        assert gc.list_run_containers() == ()
        assert gc.remove_container("anything") is False
        gc.close()

    assert caplog.text.count("worker_container_gc_disabled") == 1


def test_stage_reporter_does_not_reopen_terminal_run(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    now = datetime.now(UTC)
    job_id = _insert_job(
        database_url,
        status=JobStatus.CLAIMED.value,
        locked_by="worker-terminal",
        lease_expires_at=now + timedelta(minutes=5),
    )
    run_id = _insert_run(database_url, job_id, status=RunStatus.FAILED.value)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=FakeGitHub(pr=_pr()),
            checkout=FakeCheckout(tmp_path),
            worker_id="worker-terminal",
        )
        await worker._report_stage(job_id, run_id, RunStage.PUBLISHING)
        return await asyncio.to_thread(_runs, database_url, job_id)

    runs = _run_scenario(settings, scenario)

    assert runs[0]["status"] == RunStatus.FAILED.value


# --- AC-12: diff_too_large is not a terminal failure (F-A) -------------------


class RecordingPublisher:
    """Minimal ReviewPublisher double recording the request it receives."""

    def __init__(self) -> None:
        from app.publisher import PublicationResult, PublicationStatus

        self._result = PublicationResult(
            status=PublicationStatus.PUBLISHED,
            review_id=987,
            review_url=f"https://github.com/{REPO_FULL_NAME}/pull/{PR_NUMBER}#pullrequestreview-987",
            published_at=datetime.now(UTC),
            review_complete=False,
            incomplete_reason=None,
            summary_only=True,
        )
        self.requests: list[Any] = []

    async def publish(self, request: Any) -> Any:
        from dataclasses import replace as _replace

        self.requests.append(request)
        return _replace(
            self._result,
            incomplete_reason=request.review.incomplete_reason,
        )


def _executor_with_publisher(settings: Settings, tmp_path: Path, publisher: Any) -> Any:
    from app.executor import ReviewExecutor

    class _ForbiddenRunner:
        async def run(self, request: Any) -> Any:
            raise AssertionError("B must not run when the diff is too large")

    return ReviewExecutor(
        settings,
        _ForbiddenRunner(),
        publisher,
        artifact_dir=tmp_path / "artifacts",
    )


def test_diff_too_large_publishes_partial_review_and_skips_b(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(
        pr=_pr(),
        diff_error=GitHubResponseError("diff_too_large"),
    )
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    publisher = RecordingPublisher()
    executor = _executor_with_publisher(settings, tmp_path, publisher)
    caplog.set_level(logging.INFO, logger="app.worker")

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.COMPLETED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.DONE.value
    assert job["dead_letter"] is False
    run = _runs(database_url, job_id)[0]
    assert run["status"] == RunStatus.PUBLISHED.value
    assert run["review_id"] == 987
    assert run["review_complete"] is False
    assert run["incomplete_reason"] == "diff_too_large"
    assert run["error_code"] is None
    # B never started: ``runs.started_at`` stays NULL, so this run does not
    # consume the per-PR daily B budget (spec §4.7, D-088).
    started_at_rows = fetch_all(
        database_url,
        "SELECT started_at FROM runs WHERE job_id = :id",
        {"id": job_id},
    )
    assert started_at_rows[0]["started_at"] is None

    # The publisher saw a summary-only partial review, not invented findings.
    assert len(publisher.requests) == 1
    review = publisher.requests[0].review
    assert review.findings == ()
    assert review.review_complete is False
    assert review.incomplete_reason.value == "diff_too_large"
    # Comments were not fetched (no B path), and the diff endpoint was tried.
    assert ("comments", PR_NUMBER) not in github.calls
    assert ("diff", PR_NUMBER) in github.calls

    events = [record["message"] for record in structured_records(caplog)]
    assert any("worker_diff_too_large" in message for message in events)
    assert DIFF_MARKER.decode() not in caplog.text
    assert TOKEN not in caplog.text


def test_diff_too_large_truncates_previous_terminal_not_a_failure(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    """A GitHubResponseError other than diff_too_large still fails closed."""
    database_url = postgres_database()
    settings = _settings(database_url, tmp_path)
    github = FakeGitHub(
        pr=_pr(),
        diff_error=GitHubResponseError("github_bad_response"),
    )
    checkout = FakeCheckout(tmp_path)
    job_id = _insert_job(database_url)
    publisher = RecordingPublisher()
    executor = _executor_with_publisher(settings, tmp_path, publisher)

    async def scenario(factory: async_sessionmaker[AsyncSession]) -> Any:
        worker = Worker(
            factory,
            settings,
            github=github,
            checkout=checkout,
            executor=executor,
        )
        return await worker.process_next()

    result = _run_scenario(settings, scenario)

    assert result.outcome is WorkerOutcome.FAILED
    job = _job(database_url, job_id)
    assert job["status"] == JobStatus.FAILED.value
    assert job["last_error_code"] == "github_bad_response"
    assert _runs(database_url, job_id)[0]["status"] == RunStatus.FAILED.value
    assert publisher.requests == []
