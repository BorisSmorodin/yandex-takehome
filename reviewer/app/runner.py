"""Ephemeral B container runner and JSONL result (spec §7).

T-6 is a component, not the pipeline ``RunExecutor``: it starts exactly one
``reviewer-b`` container per :class:`RunnerRequest`, enforces the B timeout,
parses the OpenCode JSONL stream and returns the final assistant text plus
metadata. JSON extraction/validation/repair (T-7) and publication (T-8) stay
outside this module.

Security invariants implemented here:

* the container gets three read-only bind mounts (repo, input, config) plus an
  optional fourth read-only CA bundle mount, and a tmpfs ``/tmp`` only;
* the only environment values are the provider contract
  (``PROVIDER_NAME``/``PROVIDER_MODEL``/``PROVIDER_BASE_URL``/
  ``PROVIDER_API_KEY``) and, when an internal CA bundle is configured,
  ``NODE_EXTRA_CA_CERTS`` and ``SSL_CERT_FILE`` pointing at that mount;
* the CA bind source is the host path ``B_CA_CERT_HOST_PATH`` (resolved by the
  Docker daemon), while the preflight validates the worker-visible
  ``B_CA_CERT_CONTAINER_PATH``; reusing one value would fail when the worker is
  a container and the PEM is only bind-mounted into it;
* a daemon rejection of that bind source at create time is a configuration
  error (``runner_config_invalid``, not retryable) with a path-free message,
  but only when the daemon message names the CA host path; any other mount
  failure keeps the transient ``runner_create_failed`` classification (F-2),
  because the worker cannot stat a host path;
* no Docker socket, host FS, PAT, DB URL or webhook secret reaches B;
* the container is non-root, read-only, capability-dropped and attached to the
  dedicated provider network only;
* the static prompt contains no PR title/body/diff data;
* the container is removed on success, failure and timeout.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from uuid import UUID

from app.checkout import RunPaths, sanitize_message
from app.config import Settings
from app.docker_client import (
    ContainerMount,
    ContainerSpec,
    ContainerUsage,
    DockerClient,
    DockerClientError,
    DockerContainer,
    DockerImageMissingError,
    DockerSdkClient,
)
from app.jsonl import (
    JsonlCounts,
    RunnerErrorKind,
    classify_error,
    parse_jsonl,
)
from app.metrics import inc_counter, observe_histogram
from app.observability import log_event, sanitize_error_message
from app.tool_policy import FORBIDDEN_TOOL_ERROR_CODE, audit_tool_use

logger = logging.getLogger(__name__)

LABEL_RUN: Final[str] = "reviewer-run"
LABEL_PR: Final[str] = "reviewer-pr"
CONTAINER_NAME_PREFIX: Final[str] = "reviewer-b-"
B_USER: Final[str] = "10002:10002"
B_WORKING_DIR: Final[str] = "/workspace"
B_REPO_TARGET: Final[str] = "/workspace/repo"
B_INPUT_TARGET: Final[str] = "/workspace/input"
B_CONFIG_TARGET: Final[str] = "/opt/reviewer/config"
B_CA_TARGET: Final[str] = "/opt/reviewer/ca/ca.pem"
B_TMPFS_TARGET: Final[str] = "/tmp"  # noqa: S108 - container path, not host temp
B_STOP_GRACE_SECONDS: Final[int] = 10
_MAX_ERROR_CHARS: Final[int] = 500
_MAX_STDERR_CHARS: Final[int] = 2000
_MAX_PROMPT_CHARS: Final[int] = 8000
# Safe operator-facing message for an unusable CA bind source. The existence of
# a host path cannot be checked from the worker (F-2), so the create error is
# inspected instead of stat-ed; attribution is by the CA host path only.
_CA_MOUNT_MESSAGE: Final[str] = (
    "B_CA_CERT_HOST_PATH must point to a PEM file visible to the Docker daemon"
)

_REPO_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REQUIRED_INPUT_FILES: Final[tuple[str, ...]] = (
    "task.json",
    "pr.json",
    "diff.patch",
    "comments.json",
)

# Stable prefix of every fail-closed guard message emitted by
# ``containers/b-entrypoint.sh`` before OpenCode starts ("refusing to start B:
# ..."). A B that exits non-zero with this marker never reached the model: it is
# an environment/config error (forbidden secret, legacy ALFAGEN_*, inline
# config, missing product config or unreadable CA), not an OpenCode exit and
# must not be retried. ``_is_entrypoint_guard_failure`` maps the marker to
# ``runner_config_invalid`` before the generic exit-code classification.
ENTRYPOINT_GUARD_MARKER: Final[str] = "refusing to start B:"

# The prompt is intentionally static. PR title/body/diff are untrusted data and
# live only in the read-only input files; they never become argv.
REVIEW_PROMPT: Final[str] = (
    "Review the pull request using only the read-only files under "
    "/workspace/input (task.json, pr.json, diff.patch, comments.json) and the "
    "checkout under /workspace/repo. Follow the review-output skill contract "
    "exactly and finish with one BEGIN_REVIEW_JSON ... END_REVIEW_JSON block."
)


@dataclass(frozen=True)
class RunnerRequest:
    """Inputs the runner needs from the worker; contains no secrets."""

    run_id: UUID
    repo_full_name: str
    pr_number: int
    paths: RunPaths
    # Absolute UTC deadline for the whole run (claim + RUN_TIMEOUT_SECONDS).
    # T-9 passes it from the claimed job; T-6 still caps B by RUN_TIMEOUT_SECONDS
    # and B_TIMEOUT_SECONDS when the deadline is absent.
    deadline: datetime | None = None
    # T-9 repair passes a bounded validation prompt. The default static prompt
    # is used when absent; PR title/body/diff never become argv.
    prompt: str | None = None


@dataclass(frozen=True)
class RunnerResult:
    """One B execution; T-7 consumes ``final_text`` and metadata."""

    run_id: UUID
    ok: bool
    exit_code: int | None
    timed_out: bool
    final_text: str = ""
    session_id: str | None = None
    tokens_input: int | None = None
    tokens_output: int | None = None
    error_kind: RunnerErrorKind | None = None
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False
    stderr: str = ""
    tool_names: tuple[str, ...] = ()
    counts: JsonlCounts = field(default_factory=JsonlCounts)
    last_retry_attempt: int | None = None
    background_jobs: int = 0
    duration_ms: int = 0
    container_id: str | None = None
    # Docker-reported resource totals (spec §12.1); ``None`` when unavailable.
    cpu_ms: int | None = None
    peak_memory_mb: int | None = None

    @property
    def has_final_text(self) -> bool:
        return bool(self.final_text.strip())


class OpenCodeRunner:
    """Run one ephemeral B container and parse its OpenCode JSONL output."""

    def __init__(
        self,
        settings: Settings,
        *,
        docker_client: DockerClient | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings
        self._docker_client = docker_client
        self._owns_client = docker_client is None
        self._clock = clock if clock is not None else time.monotonic

    async def run(
        self,
        request: RunnerRequest,
        *,
        timeout_seconds: float | None = None,
    ) -> RunnerResult:
        """Start B, wait with the configured timeout, and always clean up."""
        started = self._clock()
        preflight = self._preflight(request)
        if isinstance(preflight, RunnerResult):
            return preflight
        spec = preflight

        deadline_remaining = self._deadline_remaining(request.deadline)
        if deadline_remaining is not None and deadline_remaining <= 0:
            return self._failure(
                request,
                started,
                "runner_run_timeout",
                RunnerErrorKind.TIMEOUT,
                "run deadline exceeded before B start",
                retryable=False,
            )

        client = await self._get_client(request)
        if isinstance(client, RunnerResult):
            return client

        try:
            image_exists = await asyncio.to_thread(
                client.image_exists,
                self._settings.opencode_image,
            )
        except DockerClientError as exc:
            return self._failure(
                request,
                started,
                "runner_docker_unavailable",
                RunnerErrorKind.DOCKER,
                self._sanitize(str(exc)),
                retryable=True,
            )
        if not image_exists:
            return self._failure(
                request,
                started,
                "runner_image_missing",
                RunnerErrorKind.CONFIG,
                f"B image {self._settings.opencode_image!r} is not present; "
                "build containers/Dockerfile.b first (no implicit pull)",
                retryable=False,
            )

        try:
            await asyncio.to_thread(
                client.ensure_network,
                self._settings.b_provider_network,
            )
        except DockerClientError as exc:
            # D-162: egress is no longer restricted, so a plain dedicated bridge
            # is accepted. A failure here means the network could not be
            # created/found at all; that is a transient daemon problem.
            return self._failure(
                request,
                started,
                "runner_network_unavailable",
                RunnerErrorKind.DOCKER,
                self._sanitize(str(exc)),
                retryable=True,
            )

        try:
            removed = await asyncio.to_thread(client.remove_run_containers, request.run_id)
        except DockerClientError as exc:
            # A stale container may still make create fail; keep going so the
            # stable create error is returned and the sweeper can retry.
            logger.warning(
                "runner_stale_cleanup_failed run=%s error=%s",
                request.run_id,
                self._sanitize(str(exc)),
            )
            removed = 0
        if removed:
            logger.info("runner_stale_containers_removed run=%s count=%s", request.run_id, removed)

        log_event(
            logger,
            logging.INFO,
            "b_started",
            "runner_started run=%s repo=%s pr=%s image=%s",
            request.run_id,
            request.repo_full_name,
            request.pr_number,
            self._settings.opencode_image,
            run_id=request.run_id,
            repo=request.repo_full_name,
            pr_number=request.pr_number,
            stage="b_started",
            opencode_version=self._settings.opencode_version,
            model=self._settings.opencode_model,
            provider_name=self._settings.provider_name,
        )

        container: DockerContainer | None = None
        try:
            try:
                container = await asyncio.to_thread(client.create_container, spec)
            except DockerImageMissingError as exc:
                return self._failure(
                    request,
                    started,
                    "runner_image_missing",
                    RunnerErrorKind.CONFIG,
                    self._sanitize(str(exc)),
                    retryable=False,
                )
            except DockerClientError as exc:
                if self._is_ca_mount_failure(str(exc), spec):
                    # The daemon named the CA host path as the failing bind
                    # source. That is a configuration error, not a transient
                    # docker hiccup: fail closed once with a message that
                    # carries neither the path nor the daemon text (F-2). Any
                    # other mount failure falls through to the transient branch.
                    return self._failure(
                        request,
                        started,
                        "runner_config_invalid",
                        RunnerErrorKind.CONFIG,
                        _CA_MOUNT_MESSAGE,
                        retryable=False,
                    )
                return self._failure(
                    request,
                    started,
                    "runner_create_failed",
                    RunnerErrorKind.DOCKER,
                    self._sanitize(str(exc)),
                    retryable=True,
                )

            logger.info(
                "runner_container_created run=%s container=%s",
                request.run_id,
                container.id,
            )
            try:
                await asyncio.to_thread(container.start)
            except DockerClientError as exc:
                return self._failure(
                    request,
                    started,
                    "runner_start_failed",
                    RunnerErrorKind.DOCKER,
                    self._sanitize(str(exc)),
                    retryable=True,
                    container_id=container.id,
                )

            effective_timeout = self._effective_timeout(timeout_seconds)
            remaining = self._deadline_remaining(request.deadline)
            if remaining is not None:
                effective_timeout = min(effective_timeout, max(remaining, 0.0))
            exit_code: int | None = None
            timed_out = False
            wait_error: DockerClientError | None = None
            try:
                exit_code = await asyncio.wait_for(
                    asyncio.to_thread(container.wait),
                    timeout=effective_timeout,
                )
            except TimeoutError:
                timed_out = True
                logger.warning(
                    "runner_timeout run=%s timeout_s=%s",
                    request.run_id,
                    effective_timeout,
                )
                try:
                    await asyncio.to_thread(
                        container.stop,
                        timeout=B_STOP_GRACE_SECONDS,
                    )
                except DockerClientError as exc:
                    logger.warning(
                        "runner_stop_failed run=%s error=%s",
                        request.run_id,
                        self._sanitize(str(exc)),
                    )
            except asyncio.CancelledError:
                raise
            except DockerClientError as exc:
                wait_error = exc

            stdout, stderr = await self._capture_logs(request, container)
            usage = await self._capture_usage(request, container)
            return self._build_result(
                request,
                started,
                spec,
                container,
                stdout=stdout,
                stderr=stderr,
                exit_code=exit_code,
                timed_out=timed_out,
                wait_error=wait_error,
                effective_timeout=effective_timeout,
                usage=usage,
            )
        finally:
            if container is not None:
                try:
                    await asyncio.to_thread(container.remove, force=True)
                except DockerClientError as exc:
                    # Cleanup failure must not mask the run result; the stale
                    # container sweeper (T-15) retries by label.
                    logger.warning(
                        "runner_cleanup_failed run=%s container=%s error=%s",
                        request.run_id,
                        container.id,
                        self._sanitize(str(exc)),
                    )

    async def aclose(self) -> None:
        """Close an internally created Docker client; injected clients are owned by caller."""
        if self._docker_client is None or not self._owns_client:
            return
        client = self._docker_client
        self._docker_client = None
        try:
            await asyncio.to_thread(client.close)
        except DockerClientError as exc:
            logger.warning("runner_docker_close_failed error=%s", self._sanitize(str(exc)))

    def _preflight(self, request: RunnerRequest) -> ContainerSpec | RunnerResult:
        started = self._clock()
        repo = request.repo_full_name.strip().lower()
        if _REPO_FULL_NAME_RE.fullmatch(repo) is None:
            return self._failure(
                request,
                started,
                "runner_request_invalid",
                RunnerErrorKind.CONFIG,
                "repo_full_name must be owner/name",
                retryable=False,
            )
        if request.pr_number < 1:
            return self._failure(
                request,
                started,
                "runner_request_invalid",
                RunnerErrorKind.CONFIG,
                "pr_number must be positive",
                retryable=False,
            )
        if request.deadline is not None and request.deadline.tzinfo is None:
            return self._failure(
                request,
                started,
                "runner_request_invalid",
                RunnerErrorKind.CONFIG,
                "deadline must be timezone-aware",
                retryable=False,
            )
        prompt = self._prompt_for(request)
        if len(prompt) > _MAX_PROMPT_CHARS:
            return self._failure(
                request,
                started,
                "runner_request_invalid",
                RunnerErrorKind.CONFIG,
                "prompt exceeds the bounded runner input",
                retryable=False,
            )

        config_dir = self._settings.opencode_config_dir
        config_file = config_dir / "opencode.jsonc"
        if not config_dir.is_absolute() or not config_dir.is_dir() or not config_file.is_file():
            return self._failure(
                request,
                started,
                "runner_config_invalid",
                RunnerErrorKind.CONFIG,
                "product OpenCode config is not mounted at OPENCODE_CONFIG_DIR",
                retryable=False,
            )

        paths = request.paths
        if not (
            paths.repo_dir.is_absolute()
            and paths.input_dir.is_absolute()
            and paths.repo_dir.is_dir()
            and paths.input_dir.is_dir()
            and all((paths.input_dir / name).is_file() for name in REQUIRED_INPUT_FILES)
        ):
            return self._failure(
                request,
                started,
                "runner_paths_missing",
                RunnerErrorKind.CONFIG,
                "run repo/input directories are incomplete",
                retryable=False,
            )

        base_url = self._settings.provider_base_url
        api_key = self._settings.provider_api_key
        if not base_url or api_key is None or not api_key.get_secret_value().strip():
            return self._failure(
                request,
                started,
                "runner_config_invalid",
                RunnerErrorKind.CONFIG,
                "PROVIDER_BASE_URL and PROVIDER_API_KEY are required to start B",
                retryable=False,
            )

        ca_container_path = self._settings.effective_b_ca_cert_container_path
        if ca_container_path is not None and not self._is_readable_file(ca_container_path):
            # Preflight runs in the worker process, so it checks the
            # worker-visible container path (B_CA_CERT_CONTAINER_PATH). The bind
            # source is the host path below; the Docker daemon resolves it on
            # the host. Neither path nor PEM content appears in the message.
            # The text names only variables the operator actually set (F-4):
            # a host-only setup must hear about the container path/overlay.
            if self._settings.b_ca_cert_container_path is None:
                message = (
                    "B_CA_CERT_HOST_PATH must be readable inside the worker; set "
                    "B_CA_CERT_CONTAINER_PATH and use containers/compose.ca.yaml "
                    "when running under Compose"
                )
            else:
                message = (
                    "B_CA_CERT_CONTAINER_PATH must point to a readable PEM file "
                    "inside the worker (host path is not visible there)"
                )
            return self._failure(
                request,
                started,
                "runner_config_invalid",
                RunnerErrorKind.CONFIG,
                message,
                retryable=False,
            )

        # Mount source must be host-visible: the Docker daemon resolves it on the
        # host. The worker-visible container path is only used by preflight.
        ca_host_path = self._settings.b_ca_cert_host_path
        if ca_host_path is None and self._settings.b_ca_cert_container_path is not None:
            # A container path without a host source would pass preflight for a
            # file the daemon can never bind; fail closed instead of guessing.
            return self._failure(
                request,
                started,
                "runner_config_invalid",
                RunnerErrorKind.CONFIG,
                "B_CA_CERT_CONTAINER_PATH requires B_CA_CERT_HOST_PATH for the bind source",
                retryable=False,
            )

        environment = {
            "PROVIDER_NAME": self._settings.provider_name,
            "PROVIDER_MODEL": self._settings.provider_model,
            "PROVIDER_BASE_URL": base_url,
            "PROVIDER_API_KEY": api_key.get_secret_value(),
        }
        labels = {
            LABEL_RUN: str(request.run_id),
            LABEL_PR: f"{repo}#{request.pr_number}",
        }
        host_paths = self._host_visible_paths(paths)
        mounts = [
            ContainerMount(source=host_paths.repo_dir, target=B_REPO_TARGET, read_only=True),
            ContainerMount(source=host_paths.input_dir, target=B_INPUT_TARGET, read_only=True),
            ContainerMount(
                source=self._settings.effective_reviewer_config_host_path,
                target=B_CONFIG_TARGET,
                read_only=True,
            ),
        ]
        if ca_host_path is not None:
            # Internal CA bundle (D-111): B already trusts public roots; the
            # extra PEM only adds the operator's CA. Both runtimes read the
            # same mounted file, so there is no duplicated trust path. The
            # mount source is the host path for the Docker daemon; the worker
            # preflight above checked the container path instead.
            mounts.append(ContainerMount(source=ca_host_path, target=B_CA_TARGET, read_only=True))
            environment["NODE_EXTRA_CA_CERTS"] = B_CA_TARGET
            environment["SSL_CERT_FILE"] = B_CA_TARGET
        tmpfs = {
            B_TMPFS_TARGET: f"rw,size={self._settings.b_tmpfs_size},mode=1777",
        }
        return ContainerSpec(
            image=self._settings.opencode_image,
            name=f"{CONTAINER_NAME_PREFIX}{request.run_id}",
            command=(prompt,),
            environment=environment,
            labels=labels,
            mounts=tuple(mounts),
            network=self._settings.b_provider_network,
            user=B_USER,
            working_dir=B_WORKING_DIR,
            read_only=True,
            tmpfs=tmpfs,
            cap_drop=("ALL",),
            security_opt=("no-new-privileges:true",),
            pids_limit=self._settings.b_pids_limit,
            mem_limit=self._settings.b_memory_limit,
            nano_cpus=int(self._settings.b_cpu_limit * 1_000_000_000),
            auto_remove=False,
        )

    async def _get_client(self, request: RunnerRequest) -> DockerClient | RunnerResult:
        if self._docker_client is not None:
            return self._docker_client
        try:
            self._docker_client = await asyncio.to_thread(DockerSdkClient)
        except DockerClientError as exc:
            return self._failure(
                request,
                self._clock(),
                "runner_docker_unavailable",
                RunnerErrorKind.DOCKER,
                self._sanitize(str(exc)),
                retryable=True,
            )
        return self._docker_client

    @staticmethod
    def _prompt_for(request: RunnerRequest) -> str:
        """Use the T-9 repair prompt when given, otherwise the static default."""
        prompt = request.prompt
        if prompt is None or not prompt.strip():
            return REVIEW_PROMPT
        return prompt.strip()

    @staticmethod
    def _is_readable_file(path: Path) -> bool:
        """Check the CA bundle exists, is a file and is readable.

        The content is never read here: only the mount and the two env vars
        carry it into B, and errors must not echo the path or the PEM.
        """
        try:
            if not path.is_file():
                return False
            with path.open("rb"):
                pass
        except OSError:
            return False
        return True

    @staticmethod
    def _is_entrypoint_guard_failure(stderr: str) -> bool:
        """True when B's entrypoint refused to start before OpenCode ran.

        The guard messages in ``containers/b-entrypoint.sh`` all start with the
        stable :data:`ENTRYPOINT_GUARD_MARKER`; a forbidden C secret, a legacy
        ``ALFAGEN_*`` variable, inline ``OPENCODE_CONFIG*``, a missing product
        config or an unreadable CA all end in ``exit 1``. They are one class of
        configuration error (spec §7.2/§13), never a retryable OpenCode exit.
        The stderr has already been sanitized before this runs, so no secret is
        echoed.
        """
        return ENTRYPOINT_GUARD_MARKER in stderr

    def _is_ca_mount_failure(self, message: str, spec: ContainerSpec) -> bool:
        """Tell an unusable CA bind source apart from other create errors.

        The worker cannot stat the host path the daemon resolves, so the create
        error is inspected instead. Attribution is strict: only an occurrence of
        the configured CA host path in the daemon message counts (the daemon
        quotes the failing bind source). Generic mount phrases are *not* treated
        as CA failures — they are shared by every bind source, so a repo/input/
        config mount failure must keep the transient ``runner_create_failed``
        classification (DOCKER, retryable). When the message carries no path the
        previous transient behaviour is kept: no guessing (F-2).

        The check only applies when the spec actually carries the CA mount.
        """
        ca_host_path = self._settings.b_ca_cert_host_path
        if ca_host_path is None:
            return False
        if not any(mount.target == B_CA_TARGET for mount in spec.mounts):
            return False
        # The daemon may quote or prefix the source (``bind source path does not
        # exist: "/srv/x.pem"``), so a normalized substring match is enough;
        # ``Path`` normalizes redundant separators and a trailing slash.
        for candidate in {Path(str(ca_host_path)), ca_host_path.expanduser()}:
            normalized = str(candidate)
            if normalized and normalized in message:
                return True
        return False

    def _host_visible_paths(self, paths: RunPaths) -> RunPaths:
        """Map worker-local run paths to the host paths Docker daemon resolves.

        The worker writes checkout/input under ``RUN_ROOT`` (container path). A
        B bind mount is resolved by the Docker daemon on the host, so the source
        must be the host-visible path that is bind-mounted at ``RUN_ROOT``
        (F-1). When no host override is configured (local non-Compose), the
        paths are identical.
        """
        host_root = self._settings.effective_run_root_host_path
        try:
            container_root = self._settings.run_root.expanduser().resolve()
            relative = paths.run_dir.resolve().relative_to(container_root)
            if host_root.resolve() == container_root:
                return paths
        except (OSError, RuntimeError, ValueError):
            # Not under RUN_ROOT (tests/fakes) or a path edge case: keep the
            # supplied container paths rather than guessing.
            return paths
        host_run_dir = host_root / relative
        return RunPaths(
            run_dir=host_run_dir,
            repo_dir=host_run_dir / "repo",
            input_dir=host_run_dir / "input",
            tmp_dir=host_run_dir / "tmp",
            home_dir=host_run_dir / "home",
        )

    def _effective_timeout(self, override: float | None) -> float:
        configured = float(override if override is not None else self._settings.b_timeout_seconds)
        if configured <= 0:
            raise ValueError("timeout_seconds must be positive")
        # The B limit is a hard cap even when a caller passes a larger
        # override; the run deadline is applied separately before wait.
        return min(
            configured,
            float(self._settings.b_timeout_seconds),
            float(self._settings.run_timeout_seconds),
        )

    @staticmethod
    def _deadline_remaining(deadline: datetime | None) -> float | None:
        if deadline is None:
            return None
        return (deadline - datetime.now(UTC)).total_seconds()

    async def _capture_logs(
        self,
        request: RunnerRequest,
        container: DockerContainer,
    ) -> tuple[str, str]:
        stdout = ""
        stderr = ""
        try:
            stdout = _decode(await asyncio.to_thread(container.logs, stdout=True, stderr=False))
        except DockerClientError as exc:
            logger.warning(
                "runner_stdout_capture_failed run=%s error=%s",
                request.run_id,
                self._sanitize(str(exc)),
            )
        try:
            stderr = _decode(await asyncio.to_thread(container.logs, stdout=False, stderr=True))
        except DockerClientError as exc:
            logger.warning(
                "runner_stderr_capture_failed run=%s error=%s",
                request.run_id,
                self._sanitize(str(exc)),
            )
        return stdout, stderr

    async def _capture_usage(
        self,
        request: RunnerRequest,
        container: DockerContainer,
    ) -> ContainerUsage | None:
        """Read Docker usage once, before the container is removed.

        Usage is observability only: a daemon without ``stats`` support must not
        fail a completed run, so every error maps to ``None`` and ``cpu_ms`` /
        ``peak_memory_mb`` stay unset rather than guessed.
        """
        try:
            return await asyncio.to_thread(container.usage)
        except Exception as exc:  # usage must never fail the run
            logger.warning(
                "runner_usage_unavailable run=%s error_type=%s",
                request.run_id,
                type(exc).__name__,
            )
            return None

    def _build_result(
        self,
        request: RunnerRequest,
        started: float,
        spec: ContainerSpec,
        container: DockerContainer,
        *,
        stdout: str,
        stderr: str,
        exit_code: int | None,
        timed_out: bool,
        wait_error: DockerClientError | None,
        effective_timeout: float,
        usage: ContainerUsage | None = None,
    ) -> RunnerResult:
        parsed = parse_jsonl(stdout.splitlines())
        safe_stderr = self._sanitize_stderr(stderr)
        container_id = container.id
        if safe_stderr:
            logger.info(
                "runner_stderr run=%s stderr=%s",
                request.run_id,
                self._sanitize(safe_stderr),
            )
        if parsed.counts.malformed:
            logger.warning(
                "runner_jsonl_malformed run=%s count=%s lines=%s",
                request.run_id,
                parsed.counts.malformed,
                parsed.malformed_line_numbers,
            )
        if parsed.counts.unknown:
            logger.info(
                "runner_jsonl_unknown_events run=%s count=%s",
                request.run_id,
                parsed.counts.unknown,
            )

        base = RunnerResult(
            run_id=request.run_id,
            ok=False,
            exit_code=exit_code,
            timed_out=timed_out,
            final_text=parsed.final_text,
            session_id=parsed.session_id,
            tokens_input=parsed.tokens_input,
            tokens_output=parsed.tokens_output,
            stderr=safe_stderr,
            tool_names=parsed.tool_names,
            counts=parsed.counts,
            last_retry_attempt=parsed.last_retry_attempt,
            background_jobs=parsed.background_jobs,
            duration_ms=int((self._clock() - started) * 1000),
            container_id=container_id,
            cpu_ms=usage.cpu_ms if usage is not None else None,
            peak_memory_mb=usage.peak_memory_mb if usage is not None else None,
        )

        # T-12 runtime tool audit: the deny-all OpenCode permissions are the
        # first line of defence, this is the second. The check runs before
        # every other classification so a forbidden tool can never be masked
        # by a retryable error code (a retry would re-run the same container
        # configuration and could publish the result later).
        forbidden = audit_tool_use(parsed.tool_names, parsed.counts.tool_use)
        if forbidden:
            log_event(
                logger,
                logging.ERROR,
                "failed",
                "runner_forbidden_tool run=%s tools=%s container=%s",
                request.run_id,
                ",".join(forbidden),
                container_id,
                run_id=request.run_id,
                stage="b_failed",
                status="failed",
                error_code=FORBIDDEN_TOOL_ERROR_CODE,
                reason=FORBIDDEN_TOOL_ERROR_CODE,
            )
            return self._finish_build(
                replace(
                    base,
                    error_kind=RunnerErrorKind.SECURITY,
                    error_code=FORBIDDEN_TOOL_ERROR_CODE,
                    error_message=self._sanitize(
                        "B used a tool outside the read-only allowlist: " + ", ".join(forbidden)
                    ),
                    retryable=False,
                ),
                spec,
            )

        if timed_out:
            return self._finish_build(
                replace(
                    base,
                    error_kind=RunnerErrorKind.TIMEOUT,
                    error_code="runner_timeout",
                    error_message=f"B container exceeded {effective_timeout:g}s and was stopped",
                    retryable=False,
                ),
                spec,
            )

        if wait_error is not None:
            return self._finish_build(
                replace(
                    base,
                    error_kind=RunnerErrorKind.DOCKER,
                    error_code="runner_wait_failed",
                    error_message=self._sanitize(str(wait_error)),
                    retryable=True,
                ),
                spec,
            )

        if parsed.errors:
            classification = classify_error(parsed.errors[-1])
            message = self._sanitize(parsed.errors[-1].message) or (
                f"opencode error event ({parsed.errors[-1].type})"
            )
            return self._finish_build(
                replace(
                    base,
                    error_kind=classification.kind,
                    error_code=classification.code,
                    error_message=message,
                    retryable=classification.retryable,
                ),
                spec,
            )

        if exit_code is None:
            return self._finish_build(
                replace(
                    base,
                    error_kind=RunnerErrorKind.INTERNAL,
                    error_code="runner_exit_unknown",
                    error_message="container exit code is unavailable",
                    retryable=False,
                ),
                spec,
            )

        # The B entrypoint fails closed before OpenCode starts for every
        # forbidden/invalid environment (C secrets, legacy ALFAGEN_*, inline
        # config, missing product config, unreadable CA). That is a
        # configuration error (spec §7.2/§13: ``runner_config_invalid``,
        # CONFIG, no retry), not an OpenCode exit. Check the stable marker
        # BEFORE the generic non-zero exit classification so a stale
        # ``ALFAGEN_*`` or a leaked PAT never becomes a retryable
        # ``opencode_exit``.
        if exit_code != 0 and self._is_entrypoint_guard_failure(safe_stderr):
            return self._finish_build(
                replace(
                    base,
                    error_kind=RunnerErrorKind.CONFIG,
                    error_code="runner_config_invalid",
                    error_message=self._sanitize(
                        "B entrypoint refused to start: forbidden or invalid "
                        "environment (see B stderr)"
                    ),
                    retryable=False,
                ),
                spec,
            )

        if exit_code != 0:
            return self._finish_build(
                replace(
                    base,
                    error_kind=RunnerErrorKind.EXIT,
                    error_code="opencode_exit",
                    error_message=f"opencode exited with code {exit_code}",
                    retryable=True,
                ),
                spec,
            )

        if not parsed.has_final_text:
            return self._finish_build(
                replace(
                    base,
                    error_kind=RunnerErrorKind.PROTOCOL,
                    error_code="no_final_text",
                    error_message="opencode produced no assistant text",
                    retryable=False,
                ),
                spec,
            )

        return self._finish_build(replace(base, ok=True), spec)

    def _finish_build(self, result: RunnerResult, spec: ContainerSpec) -> RunnerResult:
        self._log_finished(result, spec)
        return result

    def _log_finished(self, result: RunnerResult, spec: ContainerSpec) -> None:
        observe_histogram("opencode_duration_seconds", max(result.duration_ms, 0) / 1000.0)
        if result.counts.retry:
            for _ in range(result.counts.retry):
                inc_counter("retries_total", {"reason": "opencode"})
        log_event(
            logger,
            logging.INFO,
            None if result.ok else "failed",
            "runner_finished run=%s ok=%s exit_code=%s timed_out=%s error_code=%s "
            "text_chars=%s tools=%s retries=%s background_waits=%s malformed=%s "
            "duration_ms=%s image=%s",
            result.run_id,
            result.ok,
            result.exit_code,
            result.timed_out,
            result.error_code,
            len(result.final_text),
            ",".join(result.tool_names)[:200],
            result.counts.retry,
            result.counts.background_wait,
            result.counts.malformed,
            result.duration_ms,
            spec.image,
            run_id=result.run_id,
            stage="b_finished",
            opencode_ms=result.duration_ms,
            tokens_input=result.tokens_input,
            tokens_output=result.tokens_output,
            cpu_ms=result.cpu_ms,
            peak_memory_mb=result.peak_memory_mb,
            opencode_version=self._settings.opencode_version,
            model=self._settings.opencode_model,
            provider_name=self._settings.provider_name,
            error_code=result.error_code,
        )

    def _failure(
        self,
        request: RunnerRequest,
        started: float,
        code: str,
        kind: RunnerErrorKind,
        message: str,
        *,
        retryable: bool,
        container_id: str | None = None,
    ) -> RunnerResult:
        result = RunnerResult(
            run_id=request.run_id,
            ok=False,
            exit_code=None,
            timed_out=False,
            error_kind=kind,
            error_code=code,
            error_message=self._sanitize(message),
            retryable=retryable,
            duration_ms=int((self._clock() - started) * 1000),
            container_id=container_id,
        )
        log_event(
            logger,
            logging.WARNING,
            "failed",
            "runner_failed run=%s error_code=%s retryable=%s error=%s",
            request.run_id,
            code,
            retryable,
            result.error_message,
            run_id=request.run_id,
            stage="b_failed",
            error_code=code,
            error_class=kind.value,
            # Defence in depth (F-4b): ``result.error_message`` already went
            # through ``self._sanitize`` above with the same secret set, so this
            # second pass is redundant by construction. It is kept as a cheap
            # guard so a future ``_failure`` message cannot reach the JSON field
            # unsanitized; the real scrub is proven in
            # ``test_publisher_response_error_text_is_scrubbed_by_secret_values``.
            error_message=sanitize_error_message(
                result.error_message,
                self._secret_values(),
            ),
            reason=code,
        )
        return result

    def _secret_values(self) -> tuple[str, ...]:
        values: list[str] = []
        for secret in (
            self._settings.provider_api_key,
            self._settings.github_pat,
            self._settings.github_webhook_secret,
            self._settings.database_url,
        ):
            if secret is None:
                continue
            value = secret.get_secret_value()
            if value:
                values.append(value)
        if self._settings.provider_base_url:
            values.append(self._settings.provider_base_url)
        # CA paths are not secrets, but the daemon quotes the host bind source
        # in create errors; redact both sides so a path never lands in
        # runs.error_message or logs (F-2). The values stay local to redaction
        # and are never logged themselves.
        ca_host_path = self._settings.b_ca_cert_host_path
        if ca_host_path is not None:
            values.append(str(ca_host_path))
        ca_container_path = self._settings.b_ca_cert_container_path
        if ca_container_path is not None:
            values.append(str(ca_container_path))
        return tuple(values)

    def _sanitize(self, message: str) -> str:
        return sanitize_message(message, secrets=self._secret_values())[:_MAX_ERROR_CHARS]

    def _sanitize_stderr(self, stderr: str) -> str:
        sanitized = stderr
        for secret in self._secret_values():
            sanitized = sanitized.replace(secret, "***")
        sanitized = re.sub(r"(?i)(://)[^/@\s]+@", r"\1***@", sanitized)
        sanitized = " ".join(sanitized.split())
        return sanitized[:_MAX_STDERR_CHARS]


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


__all__ = [
    "B_CA_TARGET",
    "B_CONFIG_TARGET",
    "B_INPUT_TARGET",
    "B_REPO_TARGET",
    "B_USER",
    "CONTAINER_NAME_PREFIX",
    "ENTRYPOINT_GUARD_MARKER",
    "LABEL_PR",
    "LABEL_RUN",
    "REVIEW_PROMPT",
    "OpenCodeRunner",
    "RunnerRequest",
    "RunnerResult",
]
