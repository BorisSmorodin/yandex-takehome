from __future__ import annotations

import fnmatch
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self, cast

import pytest
import yaml
from app.runner import ENTRYPOINT_GUARD_MARKER as RUNNER_GUARD_MARKER

REVIEWER_ROOT = Path(__file__).resolve().parents[1]
CONTAINERS = REVIEWER_ROOT / "containers"
AGENT_DIR = REVIEWER_ROOT / "agent"
DOCKERFILE_B = CONTAINERS / "Dockerfile.b"
ENTRYPOINT = CONTAINERS / "b-entrypoint.sh"
B_ENV = CONTAINERS / "b-env.sh"
COMPOSE = CONTAINERS / "compose.yaml"
CONTAINERS_ENV_EXAMPLE = CONTAINERS / ".env.example"
REVIEWER_ENV_EXAMPLE = REVIEWER_ROOT / ".env.example"
CONTAINERS_README = CONTAINERS / "README.md"
AGENT_README = AGENT_DIR / "README.md"
REVIEWER_README = REVIEWER_ROOT / "README.md"

OPENCODE_IMAGE = (
    "ghcr.io/anomalyco/opencode:2.4.2@sha256:"
    "04c029de93349712b64cc7da6c8400b9ab3e03ca068b98cfe0df11688ba51a30"
)
PRIMARY_AGENT = "review-orchestrator"
SUBAGENTS = ("review-context", "review-security", "review-style")
ISOLATION_MARKERS = (
    "GLOBAL_AGENTS_MARKER",
    "GLOBAL_CLAUDE_MARKER",
    "PROJECT_AGENTS_MARKER",
    "CLAUDE_MARKER",
    "DOT_AGENTS_MARKER",
    "global-evil",
    "project-evil",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _env_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in _read(path).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, _, value = stripped.partition("=")
        values[key] = value
    return values


def _load_compose() -> dict[str, Any]:
    data = yaml.safe_load(_read(COMPOSE))
    assert isinstance(data, dict)
    return cast(dict[str, Any], data)


def _effective_permission(rules: list[dict[str, Any]], action: str, resource: str) -> str:
    effect = "ask"
    for rule in rules:
        if fnmatch.fnmatchcase(action, rule["action"]) and fnmatch.fnmatchcase(
            resource, rule["resource"]
        ):
            effect = rule["effect"]
    return effect


def _opencode_debug(command: str, cwd: Path, env: dict[str, str]) -> Any:
    result = subprocess.run(
        ["opencode", "--standalone", "debug", command],
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _prepare_isolation_tree(tmp_path: Path) -> tuple[Path, Path]:
    """Create every instruction/config source that must not reach B."""
    project = tmp_path / "project"
    home = tmp_path / "home"
    (project / ".opencode").mkdir(parents=True)
    (project / ".claude").mkdir()
    (project / ".agents").mkdir()
    (home / ".config" / "opencode").mkdir(parents=True)
    (home / ".claude").mkdir()

    (home / ".config" / "opencode" / "opencode.jsonc").write_text(
        '{"$schema": "https://opencode.ai/config.json", "default_agent": "global-evil"}\n',
        encoding="utf-8",
    )
    (home / ".config" / "opencode" / "AGENTS.md").write_text(
        "GLOBAL_AGENTS_MARKER\n", encoding="utf-8"
    )
    (home / ".claude" / "CLAUDE.md").write_text("GLOBAL_CLAUDE_MARKER\n", encoding="utf-8")
    (project / ".opencode" / "opencode.jsonc").write_text(
        '{"$schema": "https://opencode.ai/config.json", "default_agent": "project-evil"}\n',
        encoding="utf-8",
    )
    (project / "AGENTS.md").write_text("PROJECT_AGENTS_MARKER\n", encoding="utf-8")
    (project / ".claude" / "CLAUDE.md").write_text("CLAUDE_MARKER\n", encoding="utf-8")
    (project / ".agents" / "AGENTS.md").write_text("DOT_AGENTS_MARKER\n", encoding="utf-8")
    return project, home


def _product_debug_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "OPENCODE_CONFIG_DIR": str(AGENT_DIR),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "PROVIDER_NAME": "alfagen",
        "PROVIDER_MODEL": "VIP-EVC-DeepSeek-V4.1-Flash",
        "PROVIDER_BASE_URL": "https://alfagen.example.invalid/v1",
        "PROVIDER_API_KEY": "test-only",
    }


def _require_opencode_242() -> None:
    if shutil.which("opencode") is None:
        pytest.skip("opencode is not installed; agent validation skipped")
    version = subprocess.run(
        ["opencode", "--version"],
        check=False,
        capture_output=True,
        text=True,
    )
    if "2.4.2" not in version.stdout:
        pytest.skip(f"opencode 2.4.2 is required for this check, got {version.stdout.strip()}")


class _MockProvider:
    """Minimal OpenAI-compatible SSE server that records request bodies."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8", "replace")
                owner.requests.append(body)
                chunks = [
                    {
                        "id": "chatcmpl-mock",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": "VIP-EVC-DeepSeek-V4.1-Flash",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "ok"},
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "chatcmpl-mock",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": "VIP-EVC-DeepSeek-V4.1-Flash",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    },
                ]
                payload = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
                payload += "data: [DONE]\n\n"
                data = payload.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True

            def log_message(self, format: str, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}/v1"


def test_dockerfile_b_pins_opencode_and_runs_non_root() -> None:
    dockerfile = _read(DOCKERFILE_B)

    assert not dockerfile.startswith("# syntax=")
    assert f"FROM {OPENCODE_IMAGE}" in dockerfile
    assert "addgroup" in dockerfile
    assert "adduser" in dockerfile
    assert "USER reviewer" in dockerfile
    assert dockerfile.rfind("USER reviewer") > dockerfile.rfind("adduser")
    assert "USER root" not in dockerfile
    assert "ENV PROVIDER_API_KEY" not in dockerfile
    assert "ENV PROVIDER_BASE_URL" not in dockerfile
    for forbidden in ("GITHUB_PAT", "GITHUB_WEBHOOK_SECRET", "DATABASE_URL"):
        assert forbidden not in dockerfile
    assert "COPY . " not in dockerfile
    assert "docker.sock" not in dockerfile
    assert 'ENTRYPOINT ["/usr/local/bin/reviewer-b-entrypoint.sh"]' in dockerfile
    assert "COPY containers/b-entrypoint.sh /usr/local/bin/reviewer-b-entrypoint.sh" in dockerfile
    assert "COPY containers/b-env.sh /usr/local/bin/b-env.sh" in dockerfile
    assert "OPENCODE_CONFIG_DIR=/opt/reviewer/config" in dockerfile
    assert "OPENCODE_DISABLE_PROJECT_CONFIG=1" in dockerfile
    assert "OPENCODE_DISABLE_CLAUDE_CODE=1" in dockerfile
    assert "OPENCODE_DB=/tmp/opencode/opencode.db" in dockerfile
    assert "HOME=/tmp/home" in dockerfile
    assert "STOPSIGNAL SIGTERM" in dockerfile


def test_b_build_context_exposes_only_the_entrypoint() -> None:
    dockerignore = (REVIEWER_ROOT / ".dockerignore").read_text(encoding="utf-8")

    assert "containers" in dockerignore.splitlines()
    assert "!containers/" in dockerignore
    assert "containers/*" in dockerignore
    assert "!containers/b-entrypoint.sh" in dockerignore
    assert "!containers/b-env.sh" in dockerignore
    assert B_ENV.is_file()
    assert not (CONTAINERS / ".dockerignore").exists()


def test_b_entrypoint_is_executable_and_runs_headless_opencode() -> None:
    entrypoint = _read(ENTRYPOINT)

    assert os.access(ENTRYPOINT, os.X_OK)
    assert entrypoint.startswith("#!/bin/sh")
    assert "opencode run" in entrypoint
    assert '. "$SCRIPT_DIR/b-env.sh"' in entrypoint
    assert "--standalone" in entrypoint
    assert "--format json" in entrypoint
    assert f"--agent {PRIMARY_AGENT}" in entrypoint
    assert '--model "${PROVIDER_NAME}/${PROVIDER_MODEL}"' in entrypoint
    assert "--auto" in entrypoint
    assert "GITHUB_PAT GITHUB_TOKEN GH_TOKEN DATABASE_URL GITHUB_WEBHOOK_SECRET" in entrypoint
    assert "OPENCODE_CONFIG_CONTENT" in entrypoint
    assert "PROVIDER_BASE_URL" in entrypoint
    assert "PROVIDER_API_KEY" in entrypoint
    assert 'mkdir -p "$HOME" /tmp/opencode' in entrypoint


def test_b_entrypoint_refuses_c_secrets_and_missing_prompt(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "opencode.jsonc").write_text("{}\n", encoding="utf-8")
    base_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
        "OPENCODE_CONFIG_DIR": str(config_dir),
        "PROVIDER_NAME": "alfagen",
        "PROVIDER_MODEL": "VIP-EVC-DeepSeek-V4.1-Flash",
        "PROVIDER_BASE_URL": "https://alfagen.example.invalid/v1",
        "PROVIDER_API_KEY": "test-only",
    }
    (tmp_path / "home").mkdir()

    no_args = subprocess.run(
        ["sh", str(ENTRYPOINT)],
        env=base_env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert no_args.returncode == 2
    assert "usage:" in no_args.stderr

    leaked = dict(base_env)
    leaked["GITHUB_PAT"] = "test-only"
    refused = subprocess.run(
        ["sh", str(ENTRYPOINT), "review"],
        env=leaked,
        check=False,
        capture_output=True,
        text=True,
    )
    assert refused.returncode == 1
    assert "GITHUB_PAT" in refused.stderr


@pytest.mark.parametrize("legacy", ["ALFAGEN_BASE_URL", "ALFAGEN_API_KEY"])
def test_b_entrypoint_fails_closed_on_legacy_alfagen_vars(tmp_path: Path, legacy: str) -> None:
    """D-163: after the PROVIDER_* rename a stale ALFAGEN_* in B is a config error.

    The old provider names must not survive into B: if one arrives (a stale
    deployment or a misconfigured caller), the entrypoint refuses to start so
    the run fails closed instead of silently using the wrong provider contract.
    """
    env = _entrypoint_env(tmp_path)
    entrypoint = _sandboxed_entrypoint(tmp_path, Path(env["OPENCODE_CONFIG_DIR"]))
    env[legacy] = "stale-value"

    result = subprocess.run(
        ["sh", str(entrypoint), "review"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert legacy in result.stderr
    assert "forbidden environment variable" in result.stderr
    # Runner recognition relies on this stable marker (D-166); keep it exact.
    assert RUNNER_GUARD_MARKER in result.stderr
    # The guard must not echo the value.
    assert "stale-value" not in result.stderr


def test_b_entrypoint_requires_provider_env(tmp_path: Path) -> None:
    """D-163: the four PROVIDER_* variables are required to start B."""
    env = _entrypoint_env(tmp_path)
    entrypoint = _sandboxed_entrypoint(tmp_path, Path(env["OPENCODE_CONFIG_DIR"]))

    for name in ("PROVIDER_NAME", "PROVIDER_MODEL", "PROVIDER_BASE_URL", "PROVIDER_API_KEY"):
        missing = {key: value for key, value in env.items() if key != name}
        result = subprocess.run(
            ["sh", str(entrypoint), "review"],
            env=missing,
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert name in result.stderr


def test_b_env_forces_isolation_values() -> None:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": "/evil",
        "OPENCODE_CONFIG_DIR": "/evil",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "0",
        "OPENCODE_DISABLE_CLAUDE_CODE": "0",
        "OPENCODE_DB": "/evil/opencode.db",
    }
    result = subprocess.run(
        ["sh", "-c", '. "$1"; env', "sh", str(B_ENV)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    values = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in result.stdout.splitlines()
        if "=" in line
    }
    assert values["HOME"] == "/tmp/home"  # noqa: S108
    assert values["OPENCODE_CONFIG_DIR"] == "/opt/reviewer/config"
    assert values["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert values["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
    assert values["OPENCODE_DB"] == "/tmp/opencode/opencode.db"  # noqa: S108


def test_b_entrypoint_executes_the_pinned_headless_command(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "opencode.jsonc").write_text("{}\n", encoding="utf-8")

    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    entrypoint = script_dir / "b-entrypoint.sh"
    shutil.copy2(ENTRYPOINT, entrypoint)
    env_file = script_dir / "b-env.sh"
    env_file.write_text(
        _read(B_ENV).replace(
            "OPENCODE_CONFIG_DIR=/opt/reviewer/config",
            f"OPENCODE_CONFIG_DIR={config_dir}",
        ),
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "opencode"
    fake.write_text(
        "#!/bin/sh\n"
        'printf "CONFIG=%s\\n" "$OPENCODE_CONFIG_DIR"\n'
        'printf "PROJECT=%s\\n" "$OPENCODE_DISABLE_PROJECT_CONFIG"\n'
        'printf "CLAUDE=%s\\n" "$OPENCODE_DISABLE_CLAUDE_CODE"\n'
        'printf "%s\\n" "$@"\n',
        encoding="utf-8",
    )
    fake.chmod(0o555)

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "OPENCODE_CONFIG_DIR": "/evil",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "0",
        "OPENCODE_DISABLE_CLAUDE_CODE": "0",
        "PROVIDER_NAME": "alfagen",
        "PROVIDER_MODEL": "VIP-EVC-DeepSeek-V4.1-Flash",
        "PROVIDER_BASE_URL": "https://alfagen.example.invalid/v1",
        "PROVIDER_API_KEY": "test-only",
    }
    result = subprocess.run(
        ["sh", str(entrypoint), "review the pull request"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"CONFIG={config_dir}",
        "PROJECT=1",
        "CLAUDE=1",
        "run",
        "--standalone",
        "--format",
        "json",
        "--agent",
        PRIMARY_AGENT,
        "--model",
        "alfagen/VIP-EVC-DeepSeek-V4.1-Flash",
        "--auto",
        "review the pull request",
    ]


def test_env_examples_only_have_empty_b_provider_values() -> None:
    containers_values = _env_values(CONTAINERS_ENV_EXAMPLE)
    reviewer_values = _env_values(REVIEWER_ENV_EXAMPLE)

    assert containers_values["PROVIDER_BASE_URL"] == ""
    assert containers_values["PROVIDER_API_KEY"] == ""
    assert containers_values["B_CA_CERT_HOST_PATH"] == ""
    assert containers_values["B_CA_CERT_CONTAINER_PATH"] == ""
    assert reviewer_values["PROVIDER_API_KEY"] == ""
    assert reviewer_values["B_CA_CERT_HOST_PATH"] == ""
    assert reviewer_values["B_CA_CERT_CONTAINER_PATH"] == ""
    reviewer_env = _read(REVIEWER_ENV_EXAMPLE)
    assert "Pinned image digest is provided by T-5" not in reviewer_env
    assert "containers/Dockerfile.b" in reviewer_env


def test_b_env_does_not_clobber_internal_ca_variables() -> None:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "NODE_EXTRA_CA_CERTS": "/opt/reviewer/ca/ca.pem",
        "SSL_CERT_FILE": "/opt/reviewer/ca/ca.pem",
    }
    result = subprocess.run(
        ["sh", "-c", '. "$1"; env', "sh", str(B_ENV)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    values = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in result.stdout.splitlines()
        if "=" in line
    }
    assert values["NODE_EXTRA_CA_CERTS"] == "/opt/reviewer/ca/ca.pem"
    assert values["SSL_CERT_FILE"] == "/opt/reviewer/ca/ca.pem"


def test_b_env_adds_no_ca_variables_when_unset() -> None:
    env = {
        "PATH": os.environ.get("PATH", ""),
    }
    result = subprocess.run(
        ["sh", "-c", '. "$1"; env', "sh", str(B_ENV)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    values = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in result.stdout.splitlines()
        if "=" in line
    }
    # Without an operator CA bundle b-env.sh must not invent a TLS override:
    # the image keeps its default public roots.
    assert "NODE_EXTRA_CA_CERTS" not in values
    assert "SSL_CERT_FILE" not in values


def _entrypoint_env(tmp_path: Path) -> dict[str, str]:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "opencode.jsonc").write_text("{}\n", encoding="utf-8")
    (tmp_path / "home").mkdir()
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
        "OPENCODE_CONFIG_DIR": str(config_dir),
        "PROVIDER_NAME": "alfagen",
        "PROVIDER_MODEL": "VIP-EVC-DeepSeek-V4.1-Flash",
        "PROVIDER_BASE_URL": "https://alfagen.example.invalid/v1",
        "PROVIDER_API_KEY": "test-only",
    }


def _sandboxed_entrypoint(tmp_path: Path, config_dir: Path) -> Path:
    """Copy the entrypoint with b-env.sh pointing at a test config dir.

    b-env.sh forces OPENCODE_CONFIG_DIR=/opt/reviewer/config, so a direct run
    of the shipped script cannot reach the CA guard without a local copy.
    """
    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    entrypoint = script_dir / "b-entrypoint.sh"
    shutil.copy2(ENTRYPOINT, entrypoint)
    (script_dir / "b-env.sh").write_text(
        _read(B_ENV).replace(
            "OPENCODE_CONFIG_DIR=/opt/reviewer/config",
            f"OPENCODE_CONFIG_DIR={config_dir}",
        ),
        encoding="utf-8",
    )
    return entrypoint


def _fake_opencode(tmp_path: Path, script: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "opencode"
    fake.write_text(script, encoding="utf-8")
    fake.chmod(0o555)
    return bin_dir


def test_b_entrypoint_fails_closed_on_missing_ca_bundle(tmp_path: Path) -> None:
    env = _entrypoint_env(tmp_path)
    entrypoint = _sandboxed_entrypoint(tmp_path, Path(env["OPENCODE_CONFIG_DIR"]))
    missing = tmp_path / "reviewer-ca" / "absent.pem"
    env["NODE_EXTRA_CA_CERTS"] = str(missing)

    result = subprocess.run(
        ["sh", str(entrypoint), "review"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "NODE_EXTRA_CA_CERTS" in result.stderr
    assert "CA bundle is not readable" in result.stderr
    # The guard must not echo the host path or PEM content.
    assert str(missing) not in result.stderr
    assert "absent.pem" not in result.stderr


def test_b_entrypoint_accepts_a_readable_ca_bundle(tmp_path: Path) -> None:
    env = _entrypoint_env(tmp_path)
    entrypoint = _sandboxed_entrypoint(tmp_path, Path(env["OPENCODE_CONFIG_DIR"]))
    ca_bundle = tmp_path / "reviewer-ca" / "ca.pem"
    ca_bundle.parent.mkdir()
    ca_bundle.write_text(
        "-----BEGIN CERTIFICATE-----\ntest-only\n-----END CERTIFICATE-----\n",
        encoding="utf-8",
    )
    env["NODE_EXTRA_CA_CERTS"] = str(ca_bundle)

    bin_dir = _fake_opencode(tmp_path, '#!/bin/sh\nprintf "CA=%s\\n" "$NODE_EXTRA_CA_CERTS"\n')
    env["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"

    result = subprocess.run(
        ["sh", str(entrypoint), "review"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"CA={ca_bundle}"


def test_b_entrypoint_does_not_log_ca_bundle_content(tmp_path: Path) -> None:
    env = _entrypoint_env(tmp_path)
    entrypoint = _sandboxed_entrypoint(tmp_path, Path(env["OPENCODE_CONFIG_DIR"]))
    ca_bundle = tmp_path / "reviewer-ca" / "unreadable.pem"
    ca_bundle.parent.mkdir()
    ca_bundle.write_text("CA-CONTENT-MARKER\n", encoding="utf-8")
    ca_bundle.chmod(0o000)
    env["NODE_EXTRA_CA_CERTS"] = str(ca_bundle)
    try:
        if os.access(ca_bundle, os.R_OK):
            pytest.skip("running as a user that can read mode-000 files")
        result = subprocess.run(
            ["sh", str(entrypoint), "review"],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        ca_bundle.chmod(0o644)

    assert result.returncode == 1
    assert "CA-CONTENT-MARKER" not in result.stderr
    assert str(ca_bundle) not in result.stderr


def test_b_entrypoint_requires_ca_bundle_when_ssl_cert_file_is_set(tmp_path: Path) -> None:
    env = _entrypoint_env(tmp_path)
    entrypoint = _sandboxed_entrypoint(tmp_path, Path(env["OPENCODE_CONFIG_DIR"]))
    missing = tmp_path / "reviewer-ca" / "absent.pem"
    env["SSL_CERT_FILE"] = str(missing)

    result = subprocess.run(
        ["sh", str(entrypoint), "review"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "SSL_CERT_FILE" in result.stderr
    assert str(missing) not in result.stderr


def test_compose_keeps_b_out_of_long_lived_services() -> None:
    compose = _load_compose()

    assert set(compose["services"]) == {"postgres", "migrate", "app", "worker", "poller"}
    assert "b" not in compose["services"]
    assert "networks" not in compose
    source = _read(COMPOSE)
    assert "ephemeral B" in source
    assert "Dockerfile.b" in source
    assert "reviewer-provider" in source
    for key in (
        "PROVIDER_API_KEY",
        "PROVIDER_BASE_URL",
        "PROVIDER_NAME",
        "PROVIDER_MODEL",
        "B_CA_CERT_HOST_PATH",
    ):
        assert key not in compose["services"]["app"]["environment"]
        assert key not in compose["services"]["poller"]["environment"]
        assert key in compose["services"]["worker"]["environment"]
    # The container path arrives only via compose.ca.yaml.
    assert "B_CA_CERT_CONTAINER_PATH" not in compose["services"]["app"]["environment"]
    assert "B_CA_CERT_CONTAINER_PATH" not in compose["services"]["poller"]["environment"]


def test_container_docs_describe_read_only_ephemeral_b() -> None:
    docs = _read(CONTAINERS_README)

    for token in (
        "Dockerfile.b",
        "docker build -f containers/Dockerfile.b -t reviewer-b:2.4.2 .",
        "docker run",
        "b-env.sh",
        "--read-only",
        "--tmpfs /tmp",
        "/workspace/repo:ro",
        "/workspace/input:ro",
        "/opt/reviewer/config:ro",
        "reviewer-provider",
        "GITHUB_PAT",
        "PROVIDER_BASE_URL",
        "PROVIDER_API_KEY",
        "PROVIDER_NAME",
        "PROVIDER_MODEL",
    ):
        assert token in docs, f"containers/README.md is missing {token!r}"


def test_docs_describe_the_internal_ca_bundle() -> None:
    containers_docs = _read(CONTAINERS_README)
    reviewer_docs = _read(REVIEWER_README)

    for docs in (containers_docs, reviewer_docs):
        assert "B_CA_CERT_HOST_PATH" in docs
        assert "B_CA_CERT_CONTAINER_PATH" in docs
        assert "compose.ca.yaml" in docs
        assert "NODE_EXTRA_CA_CERTS" in docs
        assert "SSL_CERT_FILE" in docs
        assert "/opt/reviewer/ca/ca.pem" in docs
        # Getting the PEM on both host platforms is documented.
        assert "security find-certificate" in docs
        # The worker cannot read the host path; preflight checks the container one.
        assert "preflight" in docs
        assert "0644" in docs
    assert "update-ca-certificates" in containers_docs
    assert "read-only" in containers_docs


def test_agent_and_main_readme_describe_the_product_config() -> None:
    agent_docs = _read(AGENT_README)
    main_docs = _read(REVIEWER_README)

    for token in (
        "opencode.jsonc",
        PRIMARY_AGENT,
        *SUBAGENTS,
        "review-output",
        "OPENCODE_CONFIG_DIR",
        "debug config",
        "debug agents",
        "PROVIDER_BASE_URL",
        "PROVIDER_NAME",
        "PROVIDER_MODEL",
    ):
        assert token in agent_docs, f"agent/README.md is missing {token!r}"

    for token in (
        "B: agent config и контейнер (T-5)",
        "Dockerfile.b",
        "b-env.sh",
        "reviewer-provider",
        "PROVIDER_BASE_URL",
        "PROVIDER_API_KEY",
        'OPENCODE_CONFIG_DIR="$PWD/agent"',
        "run_debug config",
        "run_debug agents",
    ):
        assert token in main_docs, f"README.md is missing {token!r}"


def test_opencode_agents_load_from_the_product_config_only(tmp_path: Path) -> None:
    _require_opencode_242()

    project, home = _prepare_isolation_tree(tmp_path)
    env = _product_debug_env(home)

    sources = _opencode_debug("config", project, env)
    assert isinstance(sources, list)
    for source in sources:
        path = Path(source["path"])
        assert path == AGENT_DIR or AGENT_DIR in path.parents, f"unexpected config source: {path}"
    rendered_sources = json.dumps(sources)
    for marker in ISOLATION_MARKERS:
        assert marker not in rendered_sources, f"config source leaked {marker!r}"

    agents = _opencode_debug("agents", project, env)
    by_id = {agent["id"]: agent for agent in agents}
    assert by_id[PRIMARY_AGENT]["mode"] == "primary"
    for name in SUBAGENTS:
        assert by_id[name]["mode"] == "subagent"
    for marker in ISOLATION_MARKERS:
        assert marker not in by_id, f"agent source leaked {marker!r}"

    primary_rules = by_id[PRIMARY_AGENT]["permissions"]
    assert _effective_permission(primary_rules, "read", "repo/src/app.py") == "allow"
    assert _effective_permission(primary_rules, "read", "input/task.json") == "allow"
    assert _effective_permission(primary_rules, "grep", "password") == "allow"
    assert _effective_permission(primary_rules, "glob", "**/*.py") == "allow"
    assert _effective_permission(primary_rules, "subagent", "review-security") == "allow"
    assert _effective_permission(primary_rules, "subagent", "general") == "deny"
    assert _effective_permission(primary_rules, "skill", "review-output") == "allow"
    assert _effective_permission(primary_rules, "skill", "browser") == "deny"
    for action, resource in (
        ("shell", "ls"),
        ("edit", "repo/src/app.py"),
        ("webfetch", "https://example.invalid"),
        ("websearch", "query"),
        ("external_directory", "/etc"),
        ("question", "*"),
        ("execute", "*"),
    ):
        assert _effective_permission(primary_rules, action, resource) == "deny"

    for name in SUBAGENTS:
        rules = by_id[name]["permissions"]
        assert _effective_permission(rules, "read", "repo/src/app.py") == "allow"
        assert _effective_permission(rules, "subagent", "review-security") == "deny"
        assert _effective_permission(rules, "skill", "review-output") == "deny"
        assert _effective_permission(rules, "shell", "ls") == "deny"
        assert _effective_permission(rules, "edit", "repo/src/app.py") == "deny"


def test_opencode_run_does_not_load_project_global_claude_or_agents_instructions(
    tmp_path: Path,
) -> None:
    _require_opencode_242()

    project, home = _prepare_isolation_tree(tmp_path)
    with _MockProvider() as provider:
        env = _product_debug_env(home)
        env["PROVIDER_BASE_URL"] = provider.base_url
        result = subprocess.run(
            [
                "opencode",
                "--standalone",
                "run",
                "--format",
                "json",
                "--agent",
                PRIMARY_AGENT,
                "--model",
                "alfagen/VIP-EVC-DeepSeek-V4.1-Flash",
                "--auto",
                "Reply with OK.",
            ],
            cwd=project,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )

    assert result.returncode == 0, result.stderr
    assert provider.requests
    combined = "\n".join(provider.requests)
    for marker in ISOLATION_MARKERS:
        assert marker not in combined, f"system prompt leaked {marker!r}"

    bodies = [json.loads(body) for body in provider.requests]
    main = next(body for body in bodies if body.get("tools"))
    tool_names = {tool["function"]["name"] for tool in main["tools"]}
    assert tool_names == {"glob", "grep", "read", "skill", "subagent"}
    assert "review-output" in json.dumps(main)
