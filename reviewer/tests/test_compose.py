from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REVIEWER_ROOT = Path(__file__).resolve().parents[1]
CONTAINERS = REVIEWER_ROOT / "containers"
COMPOSE = CONTAINERS / "compose.yaml"
COMPOSE_TEST = CONTAINERS / "compose.test.yaml"
COMPOSE_CA = CONTAINERS / "compose.ca.yaml"
DOCKERFILE = CONTAINERS / "Dockerfile"
ENV_EXAMPLE = CONTAINERS / ".env.example"


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _compose_env() -> dict[str, str]:
    env = os.environ.copy()
    env["POSTGRES_PASSWORD"] = "test-only-password"
    env["RUN_ROOT_HOST_PATH"] = str(REVIEWER_ROOT / "runs")
    env["REVIEWER_CONFIG_HOST_PATH"] = str(REVIEWER_ROOT / "agent")
    env["DOCKER_GID"] = "0"
    return env


def _run_compose_config(
    files: list[Path], env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    command = ["docker", "compose"]
    for path in files:
        command.extend(["-f", str(path)])
    command.extend(["config", "--format", "json"])
    return subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        env=env if env is not None else _compose_env(),
    )


def _require_docker_compose() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed; Compose validation skipped")


def test_compose_config_is_valid() -> None:
    _require_docker_compose()
    result = _run_compose_config([COMPOSE])
    assert result.returncode == 0, result.stderr
    rendered = json.loads(result.stdout)
    assert set(rendered["services"]) == {"postgres", "migrate", "app", "worker", "poller"}


def test_test_overlay_only_adds_loopback_postgres_port() -> None:
    _require_docker_compose()
    base = json.loads(_run_compose_config([COMPOSE]).stdout)
    overlay = json.loads(_run_compose_config([COMPOSE, COMPOSE_TEST]).stdout)

    assert "ports" not in base["services"]["postgres"]
    ports = overlay["services"]["postgres"]["ports"]
    assert len(ports) == 1
    assert ports[0]["host_ip"] == "127.0.0.1"
    assert ports[0]["target"] == 5432


def test_compose_fails_closed_without_postgres_password() -> None:
    _require_docker_compose()
    env = os.environ.copy()
    # An empty shell value overrides a password from containers/.env and is
    # rejected by the `${POSTGRES_PASSWORD:?}` guard, so the test is stable
    # even when a developer's local .env exists.
    env["POSTGRES_PASSWORD"] = ""
    result = _run_compose_config([COMPOSE], env=env)

    assert result.returncode != 0
    assert "POSTGRES_PASSWORD" in result.stderr


def test_images_are_pinned() -> None:
    compose = _load_yaml(COMPOSE)
    postgres_image = compose["services"]["postgres"]["image"]
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")

    assert "postgres:16-alpine@sha256:" in postgres_image
    assert postgres_image.startswith("${POSTGRES_IMAGE:-postgres:16")
    assert "@sha256:" in postgres_image
    assert dockerfile.startswith("# syntax=")
    assert "python:3.13-slim@sha256:" in dockerfile
    assert "uv==0.12.5" in dockerfile


def test_postgres_is_not_published_by_base_compose() -> None:
    compose = _load_yaml(COMPOSE)
    postgres = compose["services"]["postgres"]
    app = compose["services"]["app"]

    assert "ports" not in postgres
    assert app["ports"] == ["127.0.0.1:${APP_PORT:-8000}:8000"]


def test_app_is_hardened_and_has_no_docker_socket() -> None:
    compose = _load_yaml(COMPOSE)
    app = compose["services"]["app"]

    assert app["read_only"] is True
    assert app["cap_drop"] == ["ALL"]
    assert app["security_opt"] == ["no-new-privileges:true"]
    assert "volumes" not in app
    assert "D-079" in COMPOSE.read_text(encoding="utf-8")

    environment = app["environment"]
    assert "DATABASE_URL" in environment
    assert not any(key.startswith("OPENCODE_") for key in environment)
    assert not any(key.startswith("B_") for key in environment)
    assert "RUN_ROOT" not in environment
    assert "RUN_ROOT_HOST_PATH" not in environment
    assert "REVIEWER_CONFIG_HOST_PATH" not in environment
    assert "PROVIDER_API_KEY" not in environment


def test_worker_is_wired_with_docker_socket_and_b_only_environment() -> None:
    compose = _load_yaml(COMPOSE)
    worker = compose["services"]["worker"]
    app = compose["services"]["app"]

    assert worker["command"] == ["python", "-m", "app.worker_entry"]
    assert worker["restart"] == "unless-stopped"
    assert worker["init"] is True
    assert worker["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert worker["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert "ports" not in worker
    assert worker["group_add"] == ["${DOCKER_GID:-0}"]
    volumes = worker["volumes"]
    assert any("/var/run/docker.sock:/var/run/docker.sock" in volume for volume in volumes)
    assert any(
        "${RUN_ROOT_HOST_PATH:-${PWD}/runs}:/var/lib/reviewer/runs" in volume for volume in volumes
    )
    assert any(
        "${REVIEWER_CONFIG_HOST_PATH:-${PWD}/agent}:/opt/reviewer/config:ro" in volume
        for volume in volumes
    )
    assert not any(volume.startswith("runs:") for volume in volumes)

    environment = worker["environment"]
    assert environment["PROVIDER_API_KEY"] == "${PROVIDER_API_KEY:-}"
    assert "PROVIDER_BASE_URL" in environment
    assert "DATABASE_URL" in environment
    assert "GITHUB_PAT" in environment
    assert environment["GITHUB_WEBHOOK_SECRET"] == ""
    assert "OPENCODE_IMAGE" in environment
    assert "B_PROVIDER_NETWORK" in environment
    assert environment["B_TIMEOUT_SECONDS"] == "${B_TIMEOUT_SECONDS:-3300}"
    assert environment["RUN_ROOT"] == "/var/lib/reviewer/runs"
    assert environment["RUN_ROOT_HOST_PATH"] == "${RUN_ROOT_HOST_PATH:-${PWD}/runs}"
    assert environment["REVIEWER_CONFIG_HOST_PATH"] == "${REVIEWER_CONFIG_HOST_PATH:-${PWD}/agent}"
    assert environment["B_CA_CERT_HOST_PATH"] == "${B_CA_CERT_HOST_PATH:-}"
    assert environment["SWEEPER_INTERVAL_SECONDS"] == "${SWEEPER_INTERVAL_SECONDS:-300}"
    assert "PROVIDER_API_KEY" not in app["environment"]
    assert "SWEEPER_INTERVAL_SECONDS" not in app["environment"]

    healthcheck = " ".join(worker["healthcheck"]["test"])
    assert "docker.sock" in healthcheck
    assert "postgres" in healthcheck


def test_run_root_uses_host_bind_not_a_named_volume() -> None:
    compose = _load_yaml(COMPOSE)

    assert set(compose["volumes"]) == {"postgres-data"}


def test_poller_is_least_privilege_and_has_no_b_environment() -> None:
    compose = _load_yaml(COMPOSE)
    poller = compose["services"]["poller"]
    app = compose["services"]["app"]
    worker = compose["services"]["worker"]

    assert poller["command"] == ["python", "-m", "app.poller_entry"]
    assert poller["restart"] == "unless-stopped"
    assert poller["read_only"] is True
    assert poller["cap_drop"] == ["ALL"]
    assert poller["security_opt"] == ["no-new-privileges:true"]
    assert poller["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert poller["depends_on"]["postgres"]["condition"] == "service_healthy"
    # Polling only enqueues: no Docker socket, no run-root/config mounts.
    assert "volumes" not in poller
    assert "ports" not in poller
    assert "group_add" not in poller

    healthcheck = " ".join(poller["healthcheck"]["test"])
    assert "postgres" in healthcheck
    assert "docker.sock" not in healthcheck

    environment = poller["environment"]
    assert environment["GITHUB_WEBHOOK_SECRET"] == ""
    assert environment["PROCESSING_ENABLED"] == "${PROCESSING_ENABLED:-true}"
    assert "GITHUB_PAT" in environment
    assert "DATABASE_URL" in environment
    assert "ALLOWLIST_REPOS" in environment
    assert not any(key.startswith("OPENCODE_") for key in environment)
    assert not any(key.startswith("B_") for key in environment)
    assert "PROVIDER_API_KEY" not in environment
    assert "RUN_ROOT" not in environment
    assert "RUN_ROOT_HOST_PATH" not in environment
    assert "REVIEWER_CONFIG_HOST_PATH" not in environment
    # Worker still owns B and the socket; the poller must not inherit them.
    assert any("/var/run/docker.sock" in volume for volume in worker["volumes"])
    assert "PROVIDER_API_KEY" in worker["environment"]
    assert "docker.sock" not in json.dumps(poller)
    assert "PROVIDER_API_KEY" not in app["environment"]


def test_worker_and_poller_start_via_package_entrypoints() -> None:
    """T-10: package modules must never run as ``__main__`` (duplicate enums)."""
    _require_docker_compose()
    env = _ca_compose_env("/srv/reviewer/secrets/alfa-ca.pem")
    for files in ([COMPOSE], [COMPOSE, COMPOSE_CA]):
        result = _run_compose_config(files, env=env)
        assert result.returncode == 0, result.stderr
        rendered = json.loads(result.stdout)
        all_commands = json.dumps(rendered)
        assert "app.worker_entry" in rendered["services"]["worker"]["command"]
        assert "app.poller_entry" in rendered["services"]["poller"]["command"]
        assert '-m app.worker"' not in all_commands
        assert '-m app.poller"' not in all_commands
        assert rendered["services"]["worker"]["command"] == [
            "python",
            "-m",
            "app.worker_entry",
        ]
        assert rendered["services"]["poller"]["command"] == [
            "python",
            "-m",
            "app.poller_entry",
        ]


def test_compose_resolves_absolute_host_run_root_and_config_binds() -> None:
    _require_docker_compose()
    rendered = json.loads(_run_compose_config([COMPOSE]).stdout)
    worker_volumes = rendered["services"]["worker"]["volumes"]
    by_target = {volume["target"]: volume["source"] for volume in worker_volumes}

    assert Path(by_target["/var/lib/reviewer/runs"]).is_absolute()
    assert Path(by_target["/opt/reviewer/config"]).is_absolute()
    assert by_target["/var/lib/reviewer/runs"] == str(REVIEWER_ROOT / "runs")
    assert by_target["/opt/reviewer/config"] == str(REVIEWER_ROOT / "agent")
    assert "runs" not in rendered.get("volumes", {})


def _ca_compose_env(ca_host_path: str) -> dict[str, str]:
    env = _compose_env()
    env["B_CA_CERT_HOST_PATH"] = ca_host_path
    return env


def test_ca_override_is_optional_and_does_not_change_base_compose() -> None:
    ca_compose = _load_yaml(COMPOSE_CA)
    worker = ca_compose["services"]["worker"]

    # Only the worker is touched by the override; no new services/volumes.
    assert set(ca_compose["services"]) == {"worker"}
    assert "volumes" not in ca_compose
    assert worker["volumes"] == [
        "${B_CA_CERT_HOST_PATH:?set B_CA_CERT_HOST_PATH to an absolute host path"
        " to the PEM bundle}:${B_CA_CERT_CONTAINER_PATH:-/opt/reviewer/ca/ca.pem}:ro"
    ]
    assert worker["environment"] == {
        "B_CA_CERT_CONTAINER_PATH": "${B_CA_CERT_CONTAINER_PATH:-/opt/reviewer/ca/ca.pem}"
    }
    # No secret or PEM content is embedded in the override file.
    ca_text = COMPOSE_CA.read_text(encoding="utf-8")
    assert "BEGIN CERTIFICATE" not in ca_text
    assert "PRIVATE KEY" not in ca_text


def test_ca_override_adds_worker_volume_and_env_only() -> None:
    _require_docker_compose()
    env = _ca_compose_env("/srv/reviewer/secrets/alfa-ca.pem")
    base = json.loads(_run_compose_config([COMPOSE], env=env).stdout)
    overlay = json.loads(_run_compose_config([COMPOSE, COMPOSE_CA], env=env).stdout)

    for service in ("app", "poller", "postgres", "migrate"):
        assert overlay["services"][service] == base["services"][service]

    base_worker_volumes = base["services"]["worker"]["volumes"]
    overlay_worker_volumes = overlay["services"]["worker"]["volumes"]
    assert len(overlay_worker_volumes) == len(base_worker_volumes) + 1
    ca_volume = next(
        volume for volume in overlay_worker_volumes if volume["target"] == "/opt/reviewer/ca/ca.pem"
    )
    assert ca_volume["source"] == "/srv/reviewer/secrets/alfa-ca.pem"
    assert ca_volume["read_only"] is True

    base_worker_env = base["services"]["worker"]["environment"]
    overlay_worker_env = overlay["services"]["worker"]["environment"]
    assert overlay_worker_env["B_CA_CERT_CONTAINER_PATH"] == "/opt/reviewer/ca/ca.pem"
    assert overlay_worker_env["B_CA_CERT_HOST_PATH"] == "/srv/reviewer/secrets/alfa-ca.pem"
    assert {
        key: value for key, value in overlay_worker_env.items() if key != "B_CA_CERT_CONTAINER_PATH"
    } == base_worker_env


def test_ca_override_requires_host_ca_path() -> None:
    _require_docker_compose()
    env = _compose_env()
    env.pop("B_CA_CERT_HOST_PATH", None)
    env["B_CA_CERT_HOST_PATH"] = ""
    result = _run_compose_config([COMPOSE, COMPOSE_CA], env=env)

    assert result.returncode != 0
    assert "B_CA_CERT_HOST_PATH" in result.stderr


def test_app_environment_uses_full_lowercase_allowlist() -> None:
    compose = _load_yaml(COMPOSE)
    allowlist = compose["services"]["app"]["environment"]["ALLOWLIST_REPOS"]

    assert allowlist == "${ALLOWLIST_REPOS:-borissmorodin/yandex-takehome}"
    default = allowlist.removeprefix("${ALLOWLIST_REPOS:-").removesuffix("}")
    assert default == default.lower()
    assert default.count("/") == 1


def test_migrations_run_before_app_and_healthchecks_are_defined() -> None:
    compose = _load_yaml(COMPOSE)
    app = compose["services"]["app"]
    migrate = compose["services"]["migrate"]
    postgres = compose["services"]["postgres"]

    assert migrate["command"] == ["alembic", "upgrade", "head"]
    assert app["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert app["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert migrate["depends_on"]["postgres"]["condition"] == "service_healthy"

    app_healthcheck = " ".join(app["healthcheck"]["test"])
    assert "/readyz" in app_healthcheck
    assert "pg_isready" in " ".join(postgres["healthcheck"]["test"])


def test_image_build_context_excludes_secrets() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    dockerignore = (REVIEWER_ROOT / ".dockerignore").read_text(encoding="utf-8")

    assert "COPY . ." not in dockerfile
    assert ".env" in dockerignore.splitlines()
    assert ".venv" in dockerignore.splitlines()

    env_values: dict[str, str] = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, _, value = stripped.partition("=")
        env_values[key] = value

    assert env_values["POSTGRES_PASSWORD"] == ""
    assert env_values["POSTGRES_USER"] == "reviewer"


def test_observability_settings_are_wired_for_all_processes() -> None:
    compose = _load_yaml(COMPOSE)
    for service in ("app", "worker", "poller"):
        environment = compose["services"][service]["environment"]
        assert environment["LOG_FORMAT"] == "${LOG_FORMAT:-json}"
        assert environment["METRICS_PORT"] == "${METRICS_PORT:-9100}"


def test_metrics_port_is_internal_and_not_published() -> None:
    compose = _load_yaml(COMPOSE)
    for service in ("worker", "poller"):
        # Spec §12.2: internal network only, no auth. Publishing the scrape port
        # would expose it publicly, so the services must stay portless.
        assert "ports" not in compose["services"][service]
    # The API keeps only its loopback port; /metrics rides the same listener.
    assert compose["services"]["app"]["ports"] == ["127.0.0.1:${APP_PORT:-8000}:8000"]
