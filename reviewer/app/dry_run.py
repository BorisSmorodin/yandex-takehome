"""Reproducible local dry-run pipeline (T-9).

The command creates (or accepts) a local git repository, prepares a per-run
checkout and the spec §5.8 input files, runs B through the same
:class:`~app.executor.ReviewExecutor` as production, validates the review JSON
and writes ``review_result.json``. It never calls the GitHub API or the
database.

By default a local bare-repo fixture and a deterministic fixture B response are
used, so the command works without Docker, a provider key or a PAT::

    cd reviewer
    uv run python -m app.dry_run

``--runner real`` starts the real ephemeral B container through
:class:`~app.runner.OpenCodeRunner`; it needs Docker, the built B image and
``PROVIDER_BASE_URL``/``PROVIDER_API_KEY``. ``--repo``/``--base-sha``/``--head-sha``
point the pipeline at an existing local repository. ``--final-text`` injects an
exact B response (for invalid/secret fixtures).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal
from uuid import UUID, uuid4

from app.checkout import CheckoutManager, RunPaths
from app.config import Settings, load_settings
from app.diff_paths import changed_paths_from_diff
from app.executor import ReviewExecutor
from app.github import PullRequestInfo
from app.inputs import build_comments_payload, build_pr_payload, build_task_payload
from app.observability import configure_logging_from_env
from app.review_validation import ReviewContext
from app.runner import OpenCodeRunner, RunnerRequest, RunnerResult
from app.worker import ExecutionResult, ExecutionStatus, RunContext

logger = logging.getLogger(__name__)

DRY_RUN_REPO: Final[str] = "dry-run/local"
DRY_RUN_PR_NUMBER: Final[int] = 1
# Default synthetic PR text: English, so ``auto`` resolves to ``DEFAULT_REVIEW_LANGUAGE``.
DRY_RUN_PR_TITLE: Final[str] = "Local dry-run fixture"
DRY_RUN_PR_BODY: Final[str] = ""
DEFAULT_ARTIFACT_DIR: Final[str] = "dry-run-artifacts"
_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$")

_GIT_ENV: Final[dict[str, str]] = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


class DryRunError(Exception):
    """A local dry-run setup problem; the message is safe to print."""


@dataclass(frozen=True)
class DryRunOptions:
    """All local dry-run inputs; no secret is accepted here."""

    repo: Path | None = None
    repo_name: str = DRY_RUN_REPO
    # Synthetic PR title/body for the fixture ``pr.json``. They only affect the
    # C-side language decision (spec §6.4); the fixture B response is injected
    # with ``final_text``.
    pr_title: str = DRY_RUN_PR_TITLE
    pr_body: str = DRY_RUN_PR_BODY
    base_sha: str | None = None
    head_sha: str | None = None
    runner: Literal["fixture", "real"] = "fixture"
    final_text: Path | None = None
    artifact_dir: Path = Path(DEFAULT_ARTIFACT_DIR)
    run_root: Path | None = None
    keep_run_dir: bool = False


@dataclass(frozen=True)
class FixtureRepo:
    """A local bare origin with a base and a head commit."""

    bare_dir: Path
    base_sha: str
    head_sha: str

    @property
    def uri(self) -> str:
        return self.bare_dir.resolve().as_uri()


@dataclass(frozen=True)
class DryRunReport:
    """What the command executed and where the evidence lives."""

    result: ExecutionResult
    artifact: Path | None
    run_dir: Path


@dataclass
class FixtureRunner:
    """Deterministic B double for local evidence without Docker/provider access.

    It reads ``task.json``/``diff.patch`` exactly like a real B response would:
    identity comes from the task file and the finding path from the changed
    files in the diff. No GitHub call is involved.
    """

    final_text: str | None = None
    requests: list[RunnerRequest] = field(default_factory=list)

    async def run(self, request: RunnerRequest) -> RunnerResult:
        self.requests.append(request)
        text = self.final_text if self.final_text is not None else self._response(request)
        return RunnerResult(
            run_id=request.run_id,
            ok=True,
            exit_code=0,
            timed_out=False,
            final_text=text,
            session_id=f"dry-run-{request.run_id}",
            tokens_input=1,
            tokens_output=1,
            duration_ms=0,
        )

    def _response(self, request: RunnerRequest) -> str:
        task = json.loads((request.paths.input_dir / "task.json").read_text(encoding="utf-8"))
        diff = (request.paths.input_dir / "diff.patch").read_bytes()
        paths = sorted(changed_paths_from_diff(diff))
        findings: list[dict[str, object]] = []
        if paths:
            findings.append(
                {
                    "id": "dry-run-1",
                    "severity": "minor",
                    "path": paths[0],
                    "line": 1,
                    "side": "RIGHT",
                    "start_line": None,
                    "start_side": None,
                    "title": "Dry-run fixture finding",
                    "message": "Fixture finding produced by the local dry-run runner.",
                }
            )
        payload = {
            "schema_version": "1.0",
            "purpose": "review",
            "repo": task["repo"],
            "pr_number": task["pr_number"],
            "head_sha": task["head_sha"],
            "event": "COMMENT",
            "summary": (
                "Local dry-run fixture review. The pipeline ran on a local git "
                "fixture; no GitHub API call was made."
            ),
            "review_complete": True,
            "incomplete_reason": None,
            "suspected_injection": False,
            "findings": findings,
        }
        return (
            "Dry-run fixture response.\n\n"
            "BEGIN_REVIEW_JSON\n"
            f"{json.dumps(payload, ensure_ascii=False)}\n"
            "END_REVIEW_JSON\n"
        )


async def _run_git(args: tuple[str, ...], cwd: Path) -> bytes:
    env = {**os.environ, **_GIT_ENV}
    process = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        message = " ".join(stderr.decode("utf-8", errors="replace").split())[:200]
        raise DryRunError(f"git {args[0] if args else ''} failed: {message}")
    return stdout


def _write_files(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


async def create_fixture_repo(root: Path) -> FixtureRepo:
    """Create a deterministic local fixture: base commit + PR head commit."""
    work = root / "work"
    work.mkdir(parents=True)
    await _run_git(("init", "--quiet", "--initial-branch=main"), cwd=work)
    await _run_git(("config", "user.email", "reviewer-dry-run@example.invalid"), cwd=work)
    await _run_git(("config", "user.name", "Reviewer Dry Run"), cwd=work)
    _write_files(work, {"src/app.py": "value = 1\n", "README.md": "base\n"})
    await _run_git(("add", "--all"), cwd=work)
    await _run_git(("commit", "--quiet", "--message", "base commit"), cwd=work)
    base_sha = (await _run_git(("rev-parse", "HEAD"), cwd=work)).decode().strip()

    _write_files(
        work,
        {
            "src/app.py": "value = 2\n",
            "src/new_module.py": "print('new')\n",
        },
    )
    await _run_git(("add", "--all"), cwd=work)
    await _run_git(("commit", "--quiet", "--message", "head commit"), cwd=work)
    head_sha = (await _run_git(("rev-parse", "HEAD"), cwd=work)).decode().strip()

    bare = root / "origin.git"
    await _run_git(("clone", "--quiet", "--bare", str(work), str(bare)), cwd=root)
    await _run_git(("config", "uploadpack.allowAnySHA1InWant", "true"), cwd=bare)
    return FixtureRepo(bare_dir=bare, base_sha=base_sha, head_sha=head_sha)


def _validate_sha(value: str, label: str) -> str:
    normalized = value.strip().lower()
    if _SHA_RE.fullmatch(normalized) is None:
        raise DryRunError(f"{label} must be a 40-character hex SHA")
    return normalized


async def _resolve_shas(options: DryRunOptions, repo: Path) -> tuple[str, str]:
    if options.head_sha is not None:
        head_sha = _validate_sha(options.head_sha, "--head-sha")
    else:
        head_sha = (await _run_git(("rev-parse", "HEAD"), cwd=repo)).decode().strip().lower()
    if options.base_sha is not None:
        base_sha = _validate_sha(options.base_sha, "--base-sha")
    else:
        try:
            base_sha = (
                (await _run_git(("rev-parse", f"{head_sha}^"), cwd=repo)).decode().strip().lower()
            )
        except DryRunError as exc:
            raise DryRunError("--base-sha is required when the head commit has no parent") from exc
    return base_sha, head_sha


def _dry_run_settings(
    options: DryRunOptions,
    run_root: Path,
) -> Settings:
    overrides = {
        "RUN_ROOT": str(run_root),
        "DRY_RUN": "true",
        "ALLOWLIST_REPOS": options.repo_name,
    }
    return load_settings({**os.environ, **overrides})


def _fixture_pr(
    *,
    repo_name: str,
    base_sha: str,
    head_sha: str,
    title: str = DRY_RUN_PR_TITLE,
    body: str = DRY_RUN_PR_BODY,
) -> PullRequestInfo:
    return PullRequestInfo(
        repo_full_name=repo_name,
        number=DRY_RUN_PR_NUMBER,
        head_sha=head_sha,
        head_ref="dry-run-head",
        base_ref="main",
        base_sha=base_sha,
        state="open",
        draft=False,
        merged=False,
        title=title,
        body=body,
        author_login="dry-run",
        html_url="",
        additions=0,
        deletions=0,
        changed_files=0,
    )


async def _prepare_inputs(
    checkout: CheckoutManager,
    *,
    settings: Settings,
    run_id: UUID,
    repo_name: str,
    repo_path: Path,
    base_sha: str,
    head_sha: str,
    pr_title: str,
    pr_body: str,
) -> RunPaths:
    paths = await checkout.prepare(
        run_id=run_id,
        repo_full_name=repo_name,
        head_sha=head_sha,
    )
    diff = await _run_git(
        ("diff", "--no-color", "--no-ext-diff", base_sha, head_sha),
        cwd=repo_path,
    )
    pr = _fixture_pr(
        repo_name=repo_name,
        base_sha=base_sha,
        head_sha=head_sha,
        title=pr_title,
        body=pr_body,
    )
    pr_payload = build_pr_payload(pr)
    await checkout.write_inputs(
        run_id,
        task=build_task_payload(
            settings,
            run_id=run_id,
            repo_full_name=repo_name,
            pr_number=DRY_RUN_PR_NUMBER,
            head_sha=head_sha,
            dry_run=True,
            pr_payload=pr_payload,
        ),
        pr=pr_payload,
        diff=diff,
        comments=build_comments_payload(()),
    )
    await checkout.lock_down(run_id)
    status = await checkout.status_porcelain(run_id)
    if status:
        raise DryRunError("fixture checkout changed while writing inputs")
    return paths


async def run_dry_run(
    options: DryRunOptions,
    *,
    settings: Settings | None = None,
) -> DryRunReport:
    """Execute the full local pipeline; raises :class:`DryRunError` on setup errors."""
    if options.runner == "real":
        logger.info("dry_run_runner mode=real")
    temporary_workspace: tempfile.TemporaryDirectory[str] | None = None
    own_run_root: Path | None = None
    fixture: FixtureRepo | None = None
    repo_path: Path
    if options.repo is None:
        temporary_workspace = tempfile.TemporaryDirectory(prefix="reviewer-dry-run-")
        fixture = await create_fixture_repo(Path(temporary_workspace.name))
        repo_path = fixture.bare_dir
        if options.head_sha is not None and options.head_sha.strip().lower() != fixture.head_sha:
            raise DryRunError("--head-sha does not match the generated fixture")
        if options.base_sha is not None and options.base_sha.strip().lower() != fixture.base_sha:
            raise DryRunError("--base-sha does not match the generated fixture")
        base_sha, head_sha = fixture.base_sha, fixture.head_sha
    else:
        repo_path = options.repo.expanduser().resolve()
        if not repo_path.exists():
            raise DryRunError(f"repository path does not exist: {repo_path}")
        base_sha, head_sha = await _resolve_shas(options, repo_path)

    if fixture is not None and options.runner == "real":
        # A real B run needs the product config directory; never read secrets
        # from the fixture.
        logger.info("dry_run_fixture_repo=%s", fixture.bare_dir)

    if settings is None:
        own_run_root = options.run_root
        if own_run_root is None:
            own_run_root = Path(tempfile.mkdtemp(prefix="reviewer-dry-run-runs-"))
        settings = _dry_run_settings(options, own_run_root)
        created_run_root = options.run_root is None
    else:
        created_run_root = False
    run_id = uuid4()
    checkout = CheckoutManager(
        settings,
        remote_url_factory=lambda _repo: repo_path.resolve().as_uri(),
    )
    runner: FixtureRunner | OpenCodeRunner
    final_text = (
        options.final_text.read_text(encoding="utf-8") if options.final_text is not None else None
    )
    runner = (
        FixtureRunner(final_text=final_text)
        if options.runner == "fixture"
        else OpenCodeRunner(settings)
    )
    executor = ReviewExecutor(settings, runner, None, artifact_dir=options.artifact_dir)
    report: DryRunReport | None = None
    try:
        try:
            ReviewContext(repo=options.repo_name, pr_number=DRY_RUN_PR_NUMBER, head_sha=head_sha)
        except ValueError as exc:
            raise DryRunError("repo_name must be a lowercase owner/name") from exc
        paths = await _prepare_inputs(
            checkout,
            settings=settings,
            run_id=run_id,
            repo_name=options.repo_name.strip().lower(),
            repo_path=repo_path,
            base_sha=base_sha,
            head_sha=head_sha,
            pr_title=options.pr_title,
            pr_body=options.pr_body,
        )
        now = datetime.now(UTC)
        context = RunContext(
            run_id=run_id,
            job_id=uuid4(),
            repo_full_name=options.repo_name.strip().lower(),
            pr_number=DRY_RUN_PR_NUMBER,
            head_sha=head_sha,
            base_ref="main",
            base_sha=base_sha,
            paths=paths,
            dry_run=True,
            deadline=now + timedelta(seconds=settings.run_timeout_seconds),
            started_at=now,
            repair_attempts=0,
            review_id=None,
        )
        result = await executor.execute(context)
        artifact = Path(result.artifact_path) if result.artifact_path else None
        report = DryRunReport(result=result, artifact=artifact, run_dir=paths.run_dir)
        if result.status != ExecutionStatus.SKIPPED:
            logger.error(
                "dry_run_failed status=%s reason=%s",
                result.status.value,
                result.reason,
            )
        return report
    finally:
        if not options.keep_run_dir:
            await checkout.cleanup(run_id)
        if isinstance(runner, OpenCodeRunner):
            await runner.aclose()
        if temporary_workspace is not None:
            temporary_workspace.cleanup()
        if created_run_root and own_run_root is not None and not options.keep_run_dir:
            shutil.rmtree(own_run_root, ignore_errors=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the reviewer pipeline on a local git fixture (no GitHub/DB).",
    )
    parser.add_argument("--repo", type=Path, help="existing local repository path")
    parser.add_argument("--repo-name", default=DRY_RUN_REPO, help="owner/name used in the review")
    parser.add_argument(
        "--pr-title",
        default=DRY_RUN_PR_TITLE,
        help="synthetic PR title for the language decision (spec §6.4)",
    )
    parser.add_argument(
        "--pr-body",
        default=DRY_RUN_PR_BODY,
        help="synthetic PR body for the language decision (spec §6.4)",
    )
    parser.add_argument("--base-sha", help="base commit SHA (default: head^)")
    parser.add_argument("--head-sha", help="PR head SHA (default: repo HEAD)")
    parser.add_argument(
        "--runner",
        choices=("fixture", "real"),
        default="fixture",
        help="fixture B response (default) or the real OpenCode runner",
    )
    parser.add_argument(
        "--final-text",
        type=Path,
        help="exact B response file (overrides the fixture response)",
    )
    parser.add_argument(
        "--artifact-dir",
        type=Path,
        default=Path(DEFAULT_ARTIFACT_DIR),
        help=f"evidence directory (default: ./{DEFAULT_ARTIFACT_DIR})",
    )
    parser.add_argument(
        "--run-root",
        type=Path,
        help="checkout root (default: a temporary directory)",
    )
    parser.add_argument(
        "--keep-run-dir",
        action="store_true",
        help="keep the prepared checkout/input directories for inspection",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging_from_env("worker")
    arguments = _parser().parse_args(argv)
    options = DryRunOptions(
        repo=arguments.repo,
        repo_name=arguments.repo_name,
        pr_title=arguments.pr_title,
        pr_body=arguments.pr_body,
        base_sha=arguments.base_sha,
        head_sha=arguments.head_sha,
        runner=arguments.runner,
        final_text=arguments.final_text,
        artifact_dir=arguments.artifact_dir,
        run_root=arguments.run_root,
        keep_run_dir=arguments.keep_run_dir,
    )
    try:
        report = asyncio.run(run_dry_run(options))
    except DryRunError as exc:
        print(f"dry-run setup error: {exc}", file=sys.stderr)
        return 2
    result = report.result
    print(
        f"dry-run status={result.status.value} reason={result.reason} "
        f"repair={result.repair_attempted} artifact={report.artifact}"
    )
    if report.artifact is not None:
        print(f"artifact: {report.artifact}")
    if report.run_dir.exists():
        print(f"run_dir: {report.run_dir}")
    return 0 if result.status == ExecutionStatus.SKIPPED else 1


if __name__ == "__main__":
    raise SystemExit(main())
