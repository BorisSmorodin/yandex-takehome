from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from app.checkout import RunPaths
from app.config import Settings, load_settings
from app.docker_client import DockerClientError
from app.jsonl import RunnerErrorKind
from app.runner import (
    B_CA_TARGET,
    B_CONFIG_TARGET,
    B_INPUT_TARGET,
    B_REPO_TARGET,
    B_USER,
    LABEL_PR,
    LABEL_RUN,
    REVIEW_PROMPT,
    OpenCodeRunner,
    RunnerRequest,
    RunnerResult,
)

from tests.docker_fakes import FakeContainer, FakeDockerClient

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "jsonl"
SUCCESS_STDOUT = (FIXTURES / "success.jsonl").read_bytes()
AUTH_STDOUT = (FIXTURES / "auth_error.jsonl").read_bytes()
RETRY_STDOUT = (FIXTURES / "retry_error.jsonl").read_bytes()
NO_TEXT_STDOUT = (FIXTURES / "no_text.jsonl").read_bytes()
MALFORMED_STDOUT = (FIXTURES / "malformed.jsonl").read_bytes()

API_KEY = "test-only-provider-key-123"
PAT = "test-only-github-pat-123"
WEBHOOK_SECRET = "test-only-webhook-secret-123"
DB_URL = "postgresql+asyncpg://reviewer:test-only-db-password@127.0.0.1:5432/reviewer"
BASE_URL = "https://alfagen.example.invalid/v1"
PR_TITLE_MARKER = "untrusted-pr-title-marker"
PR_BODY_MARKER = "untrusted-pr-body-marker"
DIFF_MARKER = "untrusted-diff-marker"


def _make_config(tmp_path: Path) -> Path:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "opencode.jsonc").write_text("{}\n", encoding="utf-8")
    return config_dir


def _settings(tmp_path: Path, config_dir: Path, **overrides: str) -> Settings:
    env = {
        "RUN_ROOT": str(tmp_path / "runs"),
        "OPENCODE_CONFIG_DIR": str(config_dir),
        "OPENCODE_IMAGE": "reviewer-b:2.4.2",
        "PROVIDER_BASE_URL": BASE_URL,
        "PROVIDER_API_KEY": API_KEY,
        "GITHUB_PAT": PAT,
        "GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "DATABASE_URL": DB_URL,
        "B_TIMEOUT_SECONDS": "5",
        "RUN_TIMEOUT_SECONDS": "10",
    }
    env.update(overrides)
    return load_settings(env)


def _request(
    tmp_path: Path,
    *,
    omit_input: str | None = None,
    repo_full_name: str = "Owner/Repo",
    pr_number: int = 42,
) -> RunnerRequest:
    run_id = uuid4()
    run_dir = tmp_path / "runs" / str(run_id)
    paths = RunPaths(
        run_dir=run_dir,
        repo_dir=run_dir / "repo",
        input_dir=run_dir / "input",
        tmp_dir=run_dir / "tmp",
        home_dir=run_dir / "home",
    )
    for directory in (paths.repo_dir, paths.input_dir, paths.tmp_dir, paths.home_dir):
        directory.mkdir(parents=True, exist_ok=True)
    inputs = {
        "task.json": f'{{"run_id":"{run_id}"}}\n',
        "pr.json": '{"title":"untrusted-pr-title-marker"}\n',
        "diff.patch": "diff --git a/a.py b/a.py\n",
        "comments.json": "[]\n",
    }
    for name, content in inputs.items():
        if name == omit_input:
            continue
        (paths.input_dir / name).write_text(content, encoding="utf-8")
    return RunnerRequest(
        run_id=run_id,
        repo_full_name=repo_full_name,
        pr_number=pr_number,
        paths=paths,
    )


def replace_deadline(request: RunnerRequest, deadline: datetime | None) -> RunnerRequest:
    return replace(request, deadline=deadline)


def _run(
    settings: Settings,
    fake: FakeDockerClient,
    request: RunnerRequest,
    *,
    timeout_seconds: float | None = None,
) -> RunnerResult:
    runner = OpenCodeRunner(settings, docker_client=fake)
    return asyncio.run(runner.run(request, timeout_seconds=timeout_seconds))


def test_expired_run_deadline_fails_closed(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    request = replace_deadline(request, datetime.now(UTC) - timedelta(seconds=1))
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == "runner_run_timeout"
    assert result.error_kind is RunnerErrorKind.TIMEOUT
    assert result.retryable is False
    assert fake.image_calls == []
    assert fake.created == 0


def test_naive_run_deadline_is_invalid(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    request = replace_deadline(request, datetime.now())
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.error_code == "runner_request_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert fake.created == 0


def test_success_builds_the_hardened_container_spec(tmp_path: Path) -> None:
    config_dir = _make_config(tmp_path)
    settings = _settings(tmp_path, config_dir)
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0),
    )

    result = _run(settings, fake, request)

    assert result.ok is True
    assert result.exit_code == 0
    assert result.timed_out is False
    assert result.final_text == "Hello world"
    assert result.session_id == "ses_test"
    assert result.tokens_input == 30
    assert result.tokens_output == 12
    assert result.tool_names == ("read",)
    assert result.counts.background_wait == 1
    assert result.background_jobs == 1
    assert result.error_code is None
    assert result.retryable is False
    assert result.container_id == "container-1"
    assert fake.image_calls == ["reviewer-b:2.4.2"]
    assert fake.network_calls == ["reviewer-provider"]
    assert fake.stale_run_ids == [request.run_id]
    assert fake.created == 1
    assert fake.container.started is True
    assert fake.container.removed is True
    assert fake.container.logs_calls == [(True, False), (False, True)]

    spec = fake.specs[0]
    assert spec.image == "reviewer-b:2.4.2"
    assert spec.name == f"reviewer-b-{request.run_id}"
    assert spec.command == (REVIEW_PROMPT,)
    assert spec.environment == {
        "PROVIDER_NAME": "alfagen",
        "PROVIDER_MODEL": "VIP-EVC-DeepSeek-V4.1-Flash",
        "PROVIDER_BASE_URL": BASE_URL,
        "PROVIDER_API_KEY": API_KEY,
    }
    assert spec.labels == {
        LABEL_RUN: str(request.run_id),
        LABEL_PR: "owner/repo#42",
    }
    assert spec.network == "reviewer-provider"
    assert spec.user == B_USER
    assert spec.working_dir == "/workspace"
    assert spec.read_only is True
    assert spec.tmpfs == {"/tmp": "rw,size=512m,mode=1777"}  # noqa: S108
    assert spec.cap_drop == ("ALL",)
    assert spec.security_opt == ("no-new-privileges:true",)
    assert spec.pids_limit == 256
    assert spec.mem_limit == "2g"
    assert spec.nano_cpus == 2_000_000_000
    assert spec.auto_remove is False

    mounts = {mount.target: mount for mount in spec.mounts}
    assert set(mounts) == {B_REPO_TARGET, B_INPUT_TARGET, B_CONFIG_TARGET}
    assert all(mount.read_only for mount in spec.mounts)
    assert mounts[B_REPO_TARGET].source == request.paths.repo_dir
    assert mounts[B_INPUT_TARGET].source == request.paths.input_dir
    assert mounts[B_CONFIG_TARGET].source == config_dir
    assert all("docker.sock" not in str(mount.source) for mount in spec.mounts)

    rendered_args = " ".join(spec.command)
    for marker in (PR_TITLE_MARKER, PR_BODY_MARKER, DIFF_MARKER):
        assert marker not in rendered_args
    assert "/workspace/input" in rendered_args
    assert "review-output" in rendered_args

    for forbidden in (
        "GITHUB_PAT",
        "GITHUB_WEBHOOK_SECRET",
        "DATABASE_URL",
        "OPENCODE_CONFIG",
        "OPENCODE_CONFIG_CONTENT",
        "HOME",
    ):
        assert forbidden not in spec.environment


def test_repair_prompt_replaces_the_static_prompt(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    prompt = (
        "The previous assistant response did not satisfy the review JSON contract. "
        "Return one BEGIN_REVIEW_JSON ... END_REVIEW_JSON block."
    )
    request = replace(_request(tmp_path), prompt=prompt)
    fake = FakeDockerClient(container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0))

    result = _run(settings, fake, request)

    assert result.ok is True
    assert fake.specs[0].command == (prompt,)


def test_blank_prompt_falls_back_to_the_static_prompt(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = replace(_request(tmp_path), prompt="   ")
    fake = FakeDockerClient(container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0))

    result = _run(settings, fake, request)

    assert result.ok is True
    assert fake.specs[0].command == (REVIEW_PROMPT,)


def test_oversized_prompt_fails_closed_before_create(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = replace(_request(tmp_path), prompt="x" * 8001)
    fake = FakeDockerClient(container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0))

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == "runner_request_invalid"
    assert fake.created == 0


def test_b_mounts_use_host_visible_paths_when_configured(tmp_path: Path) -> None:
    config_dir = _make_config(tmp_path)
    settings = _settings(
        tmp_path,
        config_dir,
        RUN_ROOT_HOST_PATH="/srv/reviewer/runs",
        REVIEWER_CONFIG_HOST_PATH="/srv/reviewer/agent",
    )
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0))

    result = _run(settings, fake, request)

    assert result.ok is True
    mounts = {mount.target: mount for mount in fake.specs[0].mounts}
    host_run_dir = Path("/srv/reviewer/runs") / str(request.run_id)
    assert mounts[B_REPO_TARGET].source == host_run_dir / "repo"
    assert mounts[B_INPUT_TARGET].source == host_run_dir / "input"
    assert mounts[B_CONFIG_TARGET].source == Path("/srv/reviewer/agent")
    # Preflight still validates the worker-visible config directory.
    assert (config_dir / "opencode.jsonc").is_file()


def _ca_pem(tmp_path: Path) -> Path:
    """Dummy PEM path outside the repo; content is irrelevant to the runner."""
    path = tmp_path / "reviewer-ca" / "alfa-ca.pem"
    path.parent.mkdir(parents=True)
    path.write_text("-----BEGIN CERTIFICATE-----\ntest-only\n-----END CERTIFICATE-----\n")
    return path


def test_internal_ca_adds_read_only_mount_and_tls_env(tmp_path: Path) -> None:
    config_dir = _make_config(tmp_path)
    ca_cert = _ca_pem(tmp_path)
    settings = _settings(tmp_path, config_dir, B_CA_CERT_HOST_PATH=str(ca_cert))
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0))

    result = _run(settings, fake, request)

    assert result.ok is True
    spec = fake.specs[0]
    assert spec.environment == {
        "PROVIDER_NAME": "alfagen",
        "PROVIDER_MODEL": "VIP-EVC-DeepSeek-V4.1-Flash",
        "PROVIDER_BASE_URL": BASE_URL,
        "PROVIDER_API_KEY": API_KEY,
        "NODE_EXTRA_CA_CERTS": B_CA_TARGET,
        "SSL_CERT_FILE": B_CA_TARGET,
    }
    mounts = {mount.target: mount for mount in spec.mounts}
    assert set(mounts) == {B_REPO_TARGET, B_INPUT_TARGET, B_CONFIG_TARGET, B_CA_TARGET}
    assert len(spec.mounts) == 4
    assert all(mount.read_only for mount in spec.mounts)
    assert mounts[B_CA_TARGET].source == ca_cert
    # The PEM content never becomes a container command or env value.
    assert ca_cert.read_text() not in " ".join(spec.command)
    assert ca_cert.read_text() not in " ".join(spec.environment.values())


def test_internal_ca_host_mount_failure_is_a_config_error(tmp_path: Path) -> None:
    # Compose layout: the PEM is host-only (not readable in the worker) and is
    # bind-mounted into the worker at a container path. Preflight passes on the
    # container path, but the daemon rejects the host bind source; that is a
    # configuration error, not a transient docker failure (F-2).
    config_dir = _make_config(tmp_path)
    worker_ca = _ca_pem(tmp_path)
    host_ca = Path("/srv/reviewer/secrets/alfa-ca.pem")
    settings = _settings(
        tmp_path,
        config_dir,
        B_CA_CERT_HOST_PATH=str(host_ca),
        B_CA_CERT_CONTAINER_PATH=str(worker_ca),
    )
    request = _request(tmp_path)
    fake = FakeDockerClient(
        create_error=DockerClientError(
            "APIError: 400 Client Error for http+docker://localhost/v1.45/containers/create: "
            'Bad Request ("invalid mount config for type \\"bind\\": '
            f'bind source path does not exist: {host_ca}")'
        ),
    )

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == "runner_config_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert result.retryable is False
    assert result.error_message == (
        "B_CA_CERT_HOST_PATH must point to a PEM file visible to the Docker daemon"
    )
    assert str(host_ca) not in (result.error_message or "")
    assert "alfa-ca.pem" not in (result.error_message or "")
    assert fake.created == 0
    # The preflight passed and the container spec still used the host path.
    spec = fake.specs[0]
    mounts = {mount.target: mount for mount in spec.mounts}
    assert mounts[B_CA_TARGET].source == host_ca
    assert mounts[B_CA_TARGET].read_only is True
    assert spec.environment["NODE_EXTRA_CA_CERTS"] == B_CA_TARGET
    assert spec.environment["SSL_CERT_FILE"] == B_CA_TARGET


def test_internal_ca_generic_create_error_stays_transient(tmp_path: Path) -> None:
    # A docker error that says nothing about the CA mount must keep the
    # pre-existing create classification.
    config_dir = _make_config(tmp_path)
    ca_cert = _ca_pem(tmp_path)
    settings = _settings(tmp_path, config_dir, B_CA_CERT_HOST_PATH=str(ca_cert))
    request = _request(tmp_path)
    fake = FakeDockerClient(create_error=DockerClientError("create failed"))

    result = _run(settings, fake, request)

    assert result.error_code == "runner_create_failed"
    assert result.error_kind is RunnerErrorKind.DOCKER
    assert result.retryable is True


def test_internal_ca_does_not_claim_a_repo_bind_failure(tmp_path: Path) -> None:
    # The daemon uses the same "invalid mount config / bind source path does not
    # exist" text for every bind source. Here the failing source is the repo
    # directory, not the CA host path, so the error must keep the transient
    # classification and must not blame the CA (F-2).
    config_dir = _make_config(tmp_path)
    ca_cert = _ca_pem(tmp_path)
    settings = _settings(tmp_path, config_dir, B_CA_CERT_HOST_PATH=str(ca_cert))
    request = _request(tmp_path)
    repo_source = request.paths.repo_dir
    assert str(ca_cert) not in str(repo_source)
    fake = FakeDockerClient(
        create_error=DockerClientError(
            "APIError: 400 Client Error for http+docker://localhost/v1.45/containers/create: "
            'Bad Request ("invalid mount config for type \\"bind\\": '
            f'bind source path does not exist: {repo_source}")'
        ),
    )

    result = _run(settings, fake, request)

    assert result.error_code == "runner_create_failed"
    assert result.error_kind is RunnerErrorKind.DOCKER
    assert result.retryable is True
    # The CA message must not be used for a repo mount failure.
    assert result.error_message != (
        "B_CA_CERT_HOST_PATH must point to a PEM file visible to the Docker daemon"
    )
    assert fake.created == 0


def test_internal_ca_host_path_is_attributed_in_quoted_daemon_text(tmp_path: Path) -> None:
    # The daemon may quote the failing source; the normalized CA host path in
    # the message is the only signal that makes this a configuration error.
    config_dir = _make_config(tmp_path)
    worker_ca = _ca_pem(tmp_path)
    host_ca = Path("/srv/reviewer/secrets/alfa-ca.pem")
    settings = _settings(
        tmp_path,
        config_dir,
        B_CA_CERT_HOST_PATH=str(host_ca),
        B_CA_CERT_CONTAINER_PATH=str(worker_ca),
    )
    request = _request(tmp_path)
    fake = FakeDockerClient(
        create_error=DockerClientError(
            f'invalid mount config for type "bind": bind source path does not exist: "{host_ca}"'
        ),
    )

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == "runner_config_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert result.retryable is False
    assert result.error_message == (
        "B_CA_CERT_HOST_PATH must point to a PEM file visible to the Docker daemon"
    )
    assert str(host_ca) not in (result.error_message or "")
    assert "alfa-ca.pem" not in (result.error_message or "")
    assert fake.created == 0


def test_internal_ca_mount_error_without_paths_stays_transient(tmp_path: Path) -> None:
    # Fail-safe: a mount phrase that names no source cannot be attributed to the
    # CA, so the previous transient behaviour is kept instead of guessing.
    config_dir = _make_config(tmp_path)
    ca_cert = _ca_pem(tmp_path)
    settings = _settings(tmp_path, config_dir, B_CA_CERT_HOST_PATH=str(ca_cert))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        create_error=DockerClientError(
            'invalid mount config for type "bind": bind source path does not exist'
        ),
    )

    result = _run(settings, fake, request)

    assert result.error_code == "runner_create_failed"
    assert result.error_kind is RunnerErrorKind.DOCKER
    assert result.retryable is True
    assert fake.created == 0


def test_generic_bind_mount_failure_without_ca_stays_transient(tmp_path: Path) -> None:
    # Without a CA bundle the classification is unchanged: any create error is a
    # transient docker failure.
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        create_error=DockerClientError(
            'invalid mount config for type "bind": '
            f"bind source path does not exist: {request.paths.repo_dir}"
        ),
    )

    result = _run(settings, fake, request)

    assert result.error_code == "runner_create_failed"
    assert result.error_kind is RunnerErrorKind.DOCKER
    assert result.retryable is True
    assert fake.created == 0


def test_internal_ca_path_is_redacted_from_stderr(tmp_path: Path) -> None:
    # The CA host path is redacted like other sensitive values so it never
    # survives in persisted diagnostics (F-2).
    config_dir = _make_config(tmp_path)
    ca_cert = _ca_pem(tmp_path)
    settings = _settings(tmp_path, config_dir, B_CA_CERT_HOST_PATH=str(ca_cert))
    request = _request(tmp_path)
    stderr = f"mount warning for {ca_cert}".encode()
    fake = FakeDockerClient(
        container=FakeContainer(stdout=SUCCESS_STDOUT, stderr=stderr),
    )

    result = _run(settings, fake, request)

    assert result.ok is True
    assert str(ca_cert) not in (result.stderr or "")
    assert "alfa-ca.pem" not in (result.stderr or "")


def test_internal_ca_fails_closed_when_container_path_is_missing(tmp_path: Path) -> None:
    # Host path exists here, but the worker cannot see it: preflight must use
    # the container path and fail closed rather than pass on the host path.
    config_dir = _make_config(tmp_path)
    host_ca = _ca_pem(tmp_path)
    missing_container_ca = tmp_path / "worker-ca" / "absent.pem"
    settings = _settings(
        tmp_path,
        config_dir,
        B_CA_CERT_HOST_PATH=str(host_ca),
        B_CA_CERT_CONTAINER_PATH=str(missing_container_ca),
    )
    request = _request(tmp_path)
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == "runner_config_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert result.retryable is False
    assert fake.created == 0
    assert fake.image_calls == []
    assert str(missing_container_ca) not in (result.error_message or "")
    assert "absent.pem" not in (result.error_message or "")
    # Here the operator did set the container path, so the message names it.
    assert "B_CA_CERT_CONTAINER_PATH" in (result.error_message or "")


def test_container_ca_path_without_host_path_fails_closed(tmp_path: Path) -> None:
    # A worker-visible path without a host bind source cannot be mounted by the
    # Docker daemon; fail closed instead of guessing a source.
    config_dir = _make_config(tmp_path)
    worker_ca = _ca_pem(tmp_path)
    settings = _settings(
        tmp_path,
        config_dir,
        B_CA_CERT_CONTAINER_PATH=str(worker_ca),
    )
    request = _request(tmp_path)
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == "runner_config_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert result.retryable is False
    assert fake.created == 0


def test_without_internal_ca_keeps_three_mounts_and_two_env(tmp_path: Path) -> None:
    config_dir = _make_config(tmp_path)
    settings = _settings(tmp_path, config_dir)
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0))

    result = _run(settings, fake, request)

    assert result.ok is True
    spec = fake.specs[0]
    assert len(spec.mounts) == 3
    assert [mount.target for mount in spec.mounts] == [
        B_REPO_TARGET,
        B_INPUT_TARGET,
        B_CONFIG_TARGET,
    ]
    assert spec.environment == {
        "PROVIDER_NAME": "alfagen",
        "PROVIDER_MODEL": "VIP-EVC-DeepSeek-V4.1-Flash",
        "PROVIDER_BASE_URL": BASE_URL,
        "PROVIDER_API_KEY": API_KEY,
    }


def test_missing_ca_bundle_fails_closed_before_create(tmp_path: Path) -> None:
    config_dir = _make_config(tmp_path)
    missing = tmp_path / "reviewer-ca" / "absent.pem"
    settings = _settings(tmp_path, config_dir, B_CA_CERT_HOST_PATH=str(missing))
    request = _request(tmp_path)
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == "runner_config_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert result.retryable is False
    assert fake.created == 0
    assert fake.image_calls == []
    # The message is safe: no host path, no PEM content.
    assert str(missing) not in (result.error_message or "")
    assert "absent.pem" not in (result.error_message or "")
    # With only the host path set, the message must name B_CA_CERT_HOST_PATH
    # first and point at the Compose overlay instead of implying the operator
    # already set the container variable (F-4).
    message = result.error_message or ""
    assert message.startswith("B_CA_CERT_HOST_PATH must be readable inside the worker")
    assert "containers/compose.ca.yaml" in message


def test_ca_bundle_directory_fails_closed(tmp_path: Path) -> None:
    config_dir = _make_config(tmp_path)
    ca_dir = tmp_path / "reviewer-ca"
    ca_dir.mkdir()
    settings = _settings(tmp_path, config_dir, B_CA_CERT_HOST_PATH=str(ca_dir))
    request = _request(tmp_path)
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.error_code == "runner_config_invalid"
    assert result.retryable is False
    assert fake.created == 0


def test_unreadable_ca_bundle_fails_closed(tmp_path: Path) -> None:
    config_dir = _make_config(tmp_path)
    ca_cert = _ca_pem(tmp_path)
    ca_cert.chmod(0o000)
    settings = _settings(tmp_path, config_dir, B_CA_CERT_HOST_PATH=str(ca_cert))
    request = _request(tmp_path)
    fake = FakeDockerClient()
    try:
        if os.access(ca_cert, os.R_OK):
            pytest.skip("running as a user that can read mode-000 files")
        result = _run(settings, fake, request)
    finally:
        ca_cert.chmod(0o644)

    assert result.error_code == "runner_config_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert result.retryable is False
    assert fake.created == 0
    assert str(ca_cert) not in (result.error_message or "")


def test_image_missing_fails_closed_before_create(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(image_present=False)

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.error_code == "runner_image_missing"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert result.retryable is False
    assert fake.image_calls == ["reviewer-b:2.4.2"]
    assert fake.network_calls == []
    assert fake.stale_run_ids == []
    assert fake.created == 0
    assert fake.specs == []


def test_docker_unavailable_on_image_check_fails_closed(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(image_error=DockerClientError("daemon is down"))

    result = _run(settings, fake, request)

    assert result.error_code == "runner_docker_unavailable"
    assert result.error_kind is RunnerErrorKind.DOCKER
    assert result.retryable is True
    assert fake.created == 0


def test_network_failure_keeps_b_off_a_missing_network(tmp_path: Path) -> None:
    """D-162: a plain bridge is fine; a network that cannot be ensured is transient.

    The egress restriction was removed, so there is no ``internal`` check any
    more. A failure to create/find the network at all is a transient Docker
    problem, not a policy rejection: B is still never created.
    """
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(network_error=DockerClientError("network missing"))

    result = _run(settings, fake, request)

    assert result.error_code == "runner_network_unavailable"
    assert result.error_kind is RunnerErrorKind.DOCKER
    assert result.retryable is True
    assert fake.created == 0


@pytest.mark.parametrize("missing", ["PROVIDER_BASE_URL", "PROVIDER_API_KEY"])
def test_missing_provider_credentials_fail_closed(tmp_path: Path, missing: str) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path), **{missing: ""})
    request = _request(tmp_path)
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.error_code == "runner_config_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert result.retryable is False
    assert fake.image_calls == []
    assert fake.created == 0


def test_runner_attaches_b_to_a_plain_dedicated_bridge(tmp_path: Path) -> None:
    """D-162: B is attached to a dedicated bridge; ``internal`` is not required.

    The runner only ensures the configured network name and hands B a spec on
    that network; the removed egress restriction is covered in
    ``test_docker_client``.
    """
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0))

    result = _run(settings, fake, request)

    assert result.ok is True
    assert fake.network_calls == [settings.b_provider_network]
    assert fake.specs[0].network == settings.b_provider_network
    assert fake.specs[0].network not in {"bridge", "host", "none"}


def test_provider_switch_changes_b_environment_and_model(tmp_path: Path) -> None:
    """D-163: switching provider changes B's env and the derived model only."""
    settings = _settings(
        tmp_path,
        _make_config(tmp_path),
        PROVIDER_NAME="acme",
        PROVIDER_MODEL="acme-chat-9",
        PROVIDER_BASE_URL="https://acme.example.invalid/v1",
        PROVIDER_API_KEY="test-only-acme-key",
    )
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0))

    result = _run(settings, fake, request)

    assert result.ok is True
    spec = fake.specs[0]
    assert spec.environment == {
        "PROVIDER_NAME": "acme",
        "PROVIDER_MODEL": "acme-chat-9",
        "PROVIDER_BASE_URL": "https://acme.example.invalid/v1",
        "PROVIDER_API_KEY": "test-only-acme-key",
    }
    assert settings.opencode_model == "acme/acme-chat-9"
    # No key or base URL ever becomes argv.
    rendered = " ".join(spec.command)
    assert "test-only-acme-key" not in rendered
    assert "acme.example.invalid" not in rendered


def test_provider_api_key_is_not_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    key = "test-only-provider-secret-do-not-log"
    settings = _settings(tmp_path, _make_config(tmp_path), PROVIDER_API_KEY=key)
    request = _request(tmp_path)
    stderr = f"auth failed for key {key}".encode()
    fake = FakeDockerClient(container=FakeContainer(stdout=AUTH_STDOUT, stderr=stderr, exit_code=1))
    caplog.set_level(logging.DEBUG)

    result = _run(settings, fake, request)

    assert result.error_code == "provider_auth"
    assert key not in caplog.text
    assert key not in (result.stderr or "")
    assert key not in (result.error_message or "")


@pytest.mark.parametrize(
    "forbidden_var",
    ["ALFAGEN_BASE_URL", "ALFAGEN_API_KEY", "GITHUB_PAT", "DATABASE_URL"],
)
def test_entrypoint_guard_failure_is_a_config_error_without_retry(
    tmp_path: Path,
    forbidden_var: str,
) -> None:
    """D-166 (MAJOR): the B guard exits non-zero with a stable marker.

    A forbidden/legacy variable makes ``b-entrypoint.sh`` print
    ``refusing to start B: ...`` and ``exit 1`` before OpenCode starts. That is
    a configuration error (spec §7.2/§13): ``runner_config_invalid``, CONFIG,
    ``retryable=False`` — never a retryable ``opencode_exit``. The same marker
    covers every guarded variable, not only the legacy ``ALFAGEN_*``.
    """
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    stderr = (
        f"refusing to start B: forbidden environment variable {forbidden_var} is set\n"
    ).encode()
    fake = FakeDockerClient(container=FakeContainer(stdout=b"", stderr=stderr, exit_code=1))

    result = _run(settings, fake, request)

    assert result.error_code == "runner_config_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert result.retryable is False
    # No retry loop: the container was created/started exactly once.
    assert fake.created == 1
    # The guard details never leak the value and the message stays path-free.
    assert forbidden_var not in (result.error_message or "")
    assert "refusing to start B" not in (result.error_message or "")


def test_guard_marker_is_recognized_only_on_nonzero_exit(tmp_path: Path) -> None:
    """A successful run whose stderr merely mentions the marker is not a failure."""
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(
            stdout=SUCCESS_STDOUT,
            stderr=b"not refusing to start B: review log\n",
            exit_code=0,
        )
    )

    result = _run(settings, fake, request)

    assert result.ok is True


def test_missing_product_config_fails_closed(tmp_path: Path) -> None:
    missing_config = tmp_path / "missing-config"
    settings = _settings(tmp_path, missing_config)
    request = _request(tmp_path)
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.error_code == "runner_config_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert fake.created == 0


@pytest.mark.parametrize("missing", ["task.json", "pr.json", "diff.patch", "comments.json"])
def test_missing_input_files_fail_closed(tmp_path: Path, missing: str) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path, omit_input=missing)
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.error_code == "runner_paths_missing"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert fake.created == 0


def test_invalid_request_fails_closed(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path, repo_full_name="not a repo")
    fake = FakeDockerClient()

    result = _run(settings, fake, request)

    assert result.error_code == "runner_request_invalid"
    assert result.error_kind is RunnerErrorKind.CONFIG
    assert fake.created == 0


def test_start_failure_removes_container(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(start_error=DockerClientError("start failed")),
    )

    result = _run(settings, fake, request)

    assert result.error_code == "runner_start_failed"
    assert result.error_kind is RunnerErrorKind.DOCKER
    assert result.retryable is True
    assert fake.container.started is False
    assert fake.container.removed is True
    assert result.container_id == "container-1"


def test_wait_failure_removes_container(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(wait_error=DockerClientError("wait failed")),
    )

    result = _run(settings, fake, request)

    assert result.error_code == "runner_wait_failed"
    assert result.error_kind is RunnerErrorKind.DOCKER
    assert result.retryable is True
    assert fake.container.removed is True


def test_create_failure_returns_create_failed(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(create_error=DockerClientError("create failed"))

    result = _run(settings, fake, request)

    assert result.error_code == "runner_create_failed"
    assert result.error_kind is RunnerErrorKind.DOCKER
    assert result.retryable is True
    assert fake.container.removed is False


def test_timeout_stops_and_removes_container(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(stdout=SUCCESS_STDOUT, block_wait=True),
    )

    result = _run(settings, fake, request, timeout_seconds=0.05)

    assert result.ok is False
    assert result.timed_out is True
    assert result.error_code == "runner_timeout"
    assert result.error_kind is RunnerErrorKind.TIMEOUT
    assert result.retryable is False
    assert "0.05s" in (result.error_message or "")
    assert fake.container.stopped is True
    assert fake.container.stop_timeouts == [10]
    assert fake.container.removed is True
    # The partial stream is still parsed for diagnostics only.
    assert result.final_text == "Hello world"
    assert result.duration_ms < 2_000


def test_timeout_override_cannot_exceed_b_timeout(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        _make_config(tmp_path),
        B_TIMEOUT_SECONDS="1",
        RUN_TIMEOUT_SECONDS="10",
    )
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(stdout=SUCCESS_STDOUT, block_wait=True),
    )

    result = _run(settings, fake, request, timeout_seconds=3600)

    assert result.timed_out is True
    assert result.error_code == "runner_timeout"
    assert result.retryable is False
    assert "1s" in (result.error_message or "")
    assert fake.container.stopped is True
    assert fake.container.removed is True
    assert result.duration_ms < 3_000


def test_exit_one_is_a_transient_exit_error(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(stdout=SUCCESS_STDOUT, exit_code=1),
    )

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.exit_code == 1
    assert result.error_code == "opencode_exit"
    assert result.error_kind is RunnerErrorKind.EXIT
    assert result.retryable is True
    assert result.final_text == "Hello world"
    assert fake.container.removed is True


def test_error_event_with_exit_zero_is_an_auth_failure(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=AUTH_STDOUT, exit_code=0))

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.exit_code == 0
    assert result.error_code == "provider_auth"
    assert result.error_kind is RunnerErrorKind.AUTH
    assert result.retryable is False
    assert result.error_message == "invalid api key"


def test_retry_and_background_events_are_metadata(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=RETRY_STDOUT, exit_code=1))

    result = _run(settings, fake, request)

    assert result.counts.retry == 2
    assert result.last_retry_attempt == 3
    assert result.counts.error == 1
    assert result.error_code == "provider_error"
    assert result.retryable is True


def test_malformed_jsonl_is_tolerated_when_final_text_exists(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=MALFORMED_STDOUT))
    caplog.set_level(logging.DEBUG)

    result = _run(settings, fake, request)

    assert result.ok is True
    assert result.final_text == "ok"
    assert result.counts.malformed == 3
    assert "runner_jsonl_malformed" in caplog.text
    assert "this is not json" not in caplog.text


def test_missing_final_text_is_a_protocol_failure(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=NO_TEXT_STDOUT))

    result = _run(settings, fake, request)

    assert result.ok is False
    assert result.has_final_text is False
    assert result.error_code == "no_final_text"
    assert result.error_kind is RunnerErrorKind.PROTOCOL
    assert result.retryable is False


def test_stderr_and_error_messages_are_sanitized(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    stderr = (
        f"key={API_KEY} pat={PAT} db={DB_URL} webhook={WEBHOOK_SECRET} base={BASE_URL}"
    ).encode()
    error_stdout = (
        '{"type":"error","sessionID":"ses_x","error":'
        '{"type":"provider.internal","message":"boom ' + API_KEY + '","status":500}}'
    ).encode()
    fake = FakeDockerClient(
        container=FakeContainer(stdout=error_stdout, stderr=stderr, exit_code=1),
    )
    caplog.set_level(logging.DEBUG)

    result = _run(settings, fake, request)

    assert result.error_code == "provider_error"
    assert result.retryable is True
    for secret in (API_KEY, PAT, WEBHOOK_SECRET, DB_URL, BASE_URL):
        assert secret not in (result.stderr or "")
        assert secret not in (result.error_message or "")
        assert secret not in caplog.text


def test_stdout_final_text_is_not_logged(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(container=FakeContainer(stdout=SUCCESS_STDOUT))
    caplog.set_level(logging.DEBUG)

    result = _run(settings, fake, request)

    assert result.ok is True
    assert "Hello world" not in caplog.text


def test_cleanup_failure_does_not_mask_success(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(
            stdout=SUCCESS_STDOUT,
            remove_error=DockerClientError("remove failed"),
        ),
    )
    caplog.set_level(logging.DEBUG)

    result = _run(settings, fake, request)

    assert result.ok is True
    assert "runner_cleanup_failed" in caplog.text


def test_stale_container_cleanup_failure_does_not_block_run(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(stdout=SUCCESS_STDOUT),
        stale_error=DockerClientError("list failed"),
    )
    caplog.set_level(logging.DEBUG)

    result = _run(settings, fake, request)

    assert result.ok is True
    assert "runner_stale_cleanup_failed" in caplog.text


def test_cancellation_removes_the_container(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    request = _request(tmp_path)
    fake = FakeDockerClient(
        container=FakeContainer(stdout=SUCCESS_STDOUT, block_wait=True),
    )
    runner = OpenCodeRunner(settings, docker_client=fake)

    async def scenario() -> None:
        task = asyncio.create_task(runner.run(request))
        for _ in range(200):
            if fake.container.started:
                break
            await asyncio.sleep(0.01)
        assert fake.container.started is True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert fake.container.removed is True


def test_runner_copies_container_usage_into_the_result(tmp_path: Path) -> None:
    from app.docker_client import ContainerUsage

    settings = _settings(tmp_path, _make_config(tmp_path))
    container = FakeContainer(
        stdout=SUCCESS_STDOUT,
        exit_code=0,
        usage=ContainerUsage(cpu_ms=4200, peak_memory_mb=300),
    )
    fake = FakeDockerClient(container=container)

    result = _run(settings, fake, _request(tmp_path))

    assert result.ok is True
    assert result.cpu_ms == 4200
    assert result.peak_memory_mb == 300
    assert container.usage_calls == 1


def test_runner_leaves_usage_none_when_daemon_reports_nothing(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    container = FakeContainer(stdout=SUCCESS_STDOUT, exit_code=0, usage=None)

    result = _run(settings, FakeDockerClient(container=container), _request(tmp_path))

    # No invented values: spec §12.1 fields stay unset when unavailable.
    assert result.cpu_ms is None
    assert result.peak_memory_mb is None


def test_runner_survives_usage_error(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _make_config(tmp_path))
    container = FakeContainer(
        stdout=SUCCESS_STDOUT,
        exit_code=0,
        usage_error=RuntimeError("stats exploded"),
    )

    result = _run(settings, FakeDockerClient(container=container), _request(tmp_path))

    assert result.ok is True
    assert result.cpu_ms is None
