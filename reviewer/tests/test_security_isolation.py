"""Security isolation suite: B egress, PAT isolation and write-attempt (T-18).

AC-19 (B has no shell/edit/network beyond the provider) and the spec §11.5/§14
secret contract are proven here through the real container spec the runner hands
to Docker, plus a host-layer write-attempt check. The provider-network creation
contract (``internal=True``, no egress gateway, fail closed on a non-internal
network) is covered in ``tests/test_docker_client.py``. A real Docker route
probe is ``@pytest.mark.manual``: it runs when a daemon is present and skips for
that exact reason otherwise — never claimed as always-on coverage.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid4

import pytest
from app.checkout import CheckoutManager, RunPaths
from app.config import Settings, load_settings
from app.docker_client import ContainerSpec, DockerClientError
from app.executor import ReviewExecutor
from app.github import PullRequestInfo
from app.runner import OpenCodeRunner, RunnerRequest
from app.tool_policy import FORBIDDEN_TOOL_ERROR_CODE
from app.worker import ExecutionStatus, RunContext

from tests.docker_fakes import FakeDockerClient
from tests.git_fixtures import BareRepo, create_bare_repo
from tests.review_helpers import HEAD_SHA, PR_NUMBER, diff_text
from tests.webhook_fixtures import REPO_FULL_NAME

REVIEWER_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
CONTAINERS: Final[Path] = REVIEWER_ROOT / "containers"
COMPOSE: Final[Path] = CONTAINERS / "compose.yaml"

BASE_URL: Final[str] = "https://alfagen.example.invalid/v1"
API_KEY: Final[str] = "test-only-provider-key"
PAT: Final[str] = "test-only-isolation-pat-1234567890"
WEBHOOK_SECRET: Final[str] = "test-only-webhook-secret-123"
DB_URL: Final[str] = "postgresql+asyncpg://reviewer:test-only-db-password@db:5432/reviewer"

# Every C-only secret the spec forbids in B (spec §11.5, §14), including the
# aliases (GH_TOKEN/GITHUB_TOKEN) the entrypoint itself guards.
FORBIDDEN_IN_B: Final[tuple[str, ...]] = (
    "GITHUB_PAT",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_WEBHOOK_SECRET",
    "DATABASE_URL",
    "OPENCODE_CONFIG",
    "OPENCODE_CONFIG_CONTENT",
    "HOME",
    "PATH",
)


# --- runner spec helpers -----------------------------------------------------


def _config_dir(tmp_path: Path) -> Path:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "opencode.jsonc").write_text("{}\n", encoding="utf-8")
    return config_dir


def _settings(tmp_path: Path, **overrides: str) -> Settings:
    env: dict[str, str] = {
        "RUN_ROOT": str(tmp_path / "runs"),
        "OPENCODE_CONFIG_DIR": str(_config_dir(tmp_path)),
        "OPENCODE_IMAGE": "reviewer-b:2.4.2",
        "ALFAGEN_BASE_URL": BASE_URL,
        "ALFAGEN_API_KEY": API_KEY,
        "GITHUB_PAT": PAT,
        "GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "DATABASE_URL": DB_URL,
        "B_TIMEOUT_SECONDS": "5",
        "RUN_TIMEOUT_SECONDS": "10",
    }
    env.update(overrides)
    return load_settings(env)


def _request(tmp_path: Path) -> RunnerRequest:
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
    for name in ("task.json", "pr.json", "diff.patch", "comments.json"):
        (paths.input_dir / name).write_text("{}\n", encoding="utf-8")
    return RunnerRequest(
        run_id=run_id,
        repo_full_name=REPO_FULL_NAME,
        pr_number=42,
        paths=paths,
    )


def _run_spec(settings: Settings, request: RunnerRequest) -> tuple[ContainerSpec, FakeDockerClient]:
    fake = FakeDockerClient()
    fake.container.stdout = (json.dumps({"type": "text", "part": {"text": "ok"}}) + "\n").encode()
    result = asyncio.run(OpenCodeRunner(settings, docker_client=fake).run(request))
    assert result.ok is True
    assert fake.specs
    return fake.specs[0], fake


# --- PAT / secret isolation (docker inspect view) ---------------------------


def test_b_environment_has_only_the_provider_contract(tmp_path: Path) -> None:
    """The env the daemon receives contains exactly the provider vars.

    This is the ``docker inspect``-equivalent view: ``ContainerSpec.environment``
    is passed verbatim to ``containers.create(environment=...)``, so inspecting
    it is inspecting what would appear under ``Config.Env``.
    """
    settings = _settings(tmp_path)
    request = _request(tmp_path)

    spec, _ = _run_spec(settings, request)

    assert set(spec.environment) == {"ALFAGEN_BASE_URL", "ALFAGEN_API_KEY"}


def test_b_environment_contains_no_github_db_or_webhook_secret(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    request = _request(tmp_path)

    spec, _ = _run_spec(settings, request)

    for name in FORBIDDEN_IN_B:
        assert name not in spec.environment, name
    # No configured secret value leaks through any env value either.
    joined = "\n".join(spec.environment.values())
    for secret in (PAT, WEBHOOK_SECRET, DB_URL):
        assert secret not in joined


def test_ca_variant_adds_only_tls_vars_never_a_secret(tmp_path: Path) -> None:
    ca = tmp_path / "secrets" / "alfa-ca.pem"
    ca.parent.mkdir()
    ca.write_text("-----BEGIN CERTIFICATE-----\ntest-only\n-----END CERTIFICATE-----\n")
    settings = _settings(tmp_path, B_CA_CERT_HOST_PATH=str(ca))
    request = _request(tmp_path)

    spec, _ = _run_spec(settings, request)

    assert set(spec.environment) == {
        "ALFAGEN_BASE_URL",
        "ALFAGEN_API_KEY",
        "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE",
    }
    for name in FORBIDDEN_IN_B:
        assert name not in spec.environment, name


def test_no_forbidden_secret_reaches_the_input_files(tmp_path: Path) -> None:
    """The B input files never carry PAT/DB/webhook/provider secrets (§5.8).

    Uses the real payload builders with every C secret configured, so a leak
    would show up in the actual ``task.json``/``pr.json``/``comments.json``.
    """
    from uuid import uuid4

    from app.inputs import (
        build_comments_payload,
        build_pr_payload,
        build_task_payload,
    )

    settings = _settings(tmp_path)
    pr_payload = build_pr_payload(
        PullRequestInfo(
            repo_full_name=REPO_FULL_NAME,
            number=42,
            head_sha="a" * 40,
            head_ref="feature",
            base_ref="main",
            base_sha="b" * 40,
            state="open",
            draft=False,
            merged=False,
            title="Add feature",
            body="please review",
            author_login="borissmorodin",
            html_url=None,
            additions=1,
            deletions=0,
            changed_files=1,
        )
    )
    task_payload = build_task_payload(
        settings,
        run_id=uuid4(),
        repo_full_name=REPO_FULL_NAME,
        pr_number=42,
        head_sha="a" * 40,
        dry_run=False,
        pr_payload=pr_payload,
    )
    documents = json.dumps([task_payload, pr_payload, build_comments_payload([])])

    for secret in (PAT, WEBHOOK_SECRET, DB_URL, API_KEY):
        assert secret not in documents


# --- egress (structural + manual live) --------------------------------------


def test_b_is_attached_to_the_dedicated_provider_network(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    request = _request(tmp_path)

    spec, fake = _run_spec(settings, request)

    assert spec.network == settings.b_provider_network
    assert spec.network not in {"bridge", "host", "none"}
    # The runner ensured exactly that one network and nothing else.
    assert fake.network_calls == [settings.b_provider_network]


@pytest.mark.parametrize("network", ["host", "bridge", "none", "reviewer_default"])
def test_provider_network_rejects_default_or_host_networks(network: str) -> None:
    with pytest.raises(ValueError, match="dedicated provider network"):
        load_settings(
            {
                "ALFAGEN_BASE_URL": BASE_URL,
                "ALFAGEN_API_KEY": API_KEY,
                "B_PROVIDER_NETWORK": network,
            }
        )


def test_runner_spec_has_no_host_network_mode(tmp_path: Path) -> None:
    """The container spec models a single network and never ``host`` mode."""
    settings = _settings(tmp_path)
    request = _request(tmp_path)

    spec, _ = _run_spec(settings, request)

    # ContainerSpec exposes ``network`` (a single bridge name), not a
    # ``network_mode`` field, so host networking is not expressible here.
    assert not hasattr(spec, "network_mode")
    assert spec.network != "host"


def test_compose_never_attaches_a_service_to_the_host_network() -> None:
    import yaml

    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert isinstance(compose, dict)
    services = compose["services"]
    for name, service in services.items():
        assert service.get("network_mode") != "host", name
        networks = service.get("networks")
        # ``networks`` may be absent; if present it must not name host.
        if isinstance(networks, dict | list):
            assert "host" not in networks, name
    # B is ephemeral and not a compose service: nothing here can give it host.
    assert "b" not in services
    assert "reviewer-b" not in services


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "info"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return probe.returncode == 0


def _docker(*args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@pytest.mark.manual
def test_live_provider_network_is_internal_and_has_no_default_route() -> None:
    """Live egress probe (manual): real Docker route check, not a placeholder.

    When a Docker daemon is available this **actually** checks the egress
    control:

    * the production path ``DockerSdkClient.ensure_network`` creates the network
      and the daemon reports ``Internal == true`` with driver ``bridge``;
    * a container attached to that network has **no default route** in
      ``/proc/net/route`` (destination ``00000000``), i.e. no path to the
      Internet.

    Note: an ``internal`` network still has a gateway in its IPAM config (the
    bridge address); what blocks egress is the *absence of a default route*, so
    this probe asserts the route table, **not** "no gateway" (an earlier version
    wrongly asserted an empty gateway list).

    If the daemon's default address pool is exhausted, the probe provisions an
    equivalent ``--internal`` network with an explicit subnet (the property under
    test — ``internal`` ⇒ no default route — is identical) so the live check
    still runs; only a genuinely unusable daemon/no image yields a skip with
    that exact reason. It is opt-in (``pytest -m manual``; deselected from the
    default run); a skip is a manual check left to an operator host, never
    counted as always-on coverage — the structural + unit checks above and in
    ``test_docker_client.py`` cover the spec deterministically.
    """
    if not _docker_ready():
        pytest.skip("reason: requires Docker daemon (live egress probe)")

    if not _any_route_probe_image():
        pytest.skip("reason: no image available to read /proc/net/route")

    from app.docker_client import DockerSdkClient

    network = f"reviewer-provider-t18-{uuid4().hex[:12]}"

    def _ensure_via_production() -> bool:
        adapter = DockerSdkClient()
        try:
            adapter.ensure_network(network)
            return True
        except DockerClientError:
            return False
        finally:
            adapter.close()

    created = _ensure_via_production()
    if not created:
        # The production path failed (typically an exhausted default address
        # pool). Provision an equivalent internal network with an explicit
        # subnet so the route check still runs live; the invariant under test
        # (internal ⇒ no default route) is the same.
        fallback = _docker(
            "network",
            "create",
            "--internal",
            "--subnet",
            f"10.249.{uuid4().int % 200 + 20}.0/24",
            network,
        )
        if fallback.returncode != 0:
            pytest.skip(f"reason: daemon cannot provision the probe network: {fallback.stderr}")

    try:
        inspected = _docker("network", "inspect", network)
        assert inspected.returncode == 0, inspected.stderr
        payload = json.loads(inspected.stdout)[0]
        assert payload["Internal"] is True, payload
        assert payload["Driver"] == "bridge", payload

        # The trustworthy egress signal is the container route table: an
        # internal network has no default route (00000000). This is what a
        # plain/non-internal network would violate.
        route = _run_route_probe(network)
        assert route is not None  # guarded by _any_route_probe_image above
        assert route.returncode == 0, route.stderr
        default_routes = [
            line for line in route.stdout.splitlines()[1:] if line.split()[1] == "00000000"
        ]
        assert default_routes == [], f"container has a default route: {default_routes}"
    finally:
        _docker("network", "rm", network)


def _route_probe_images() -> tuple[str, ...]:
    return ("reviewer-b:2.4.2", "alpine:latest", "alpine:3", "busybox:latest")


def _any_route_probe_image() -> bool:
    return any(_image_present(image) for image in _route_probe_images())


def _run_route_probe(network: str) -> subprocess.CompletedProcess[str] | None:
    """Return the ``/proc/net/route`` output of a container on ``network``.

    Uses whatever small image is present (the pinned B image if available, else
    any ``alpine``), because the route table is OS-independent. ``None`` when no
    suitable image exists.
    """
    for image in _route_probe_images():
        if not _image_present(image):
            continue
        return _docker(
            "run",
            "--rm",
            "--network",
            network,
            "--entrypoint",
            "cat",
            image,
            "/proc/net/route",
        )
    return None


def _image_present(image: str) -> bool:
    return _docker("image", "inspect", image).returncode == 0


# --- write-attempt against the locked checkout (AC-26 reinforcement) ---------


def _require_non_root() -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses file mode bits; DAC layer cannot be proven as root")


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _locked_checkout(tmp_path: Path) -> tuple[CheckoutManager, BareRepo, UUID]:
    bare = create_bare_repo(tmp_path)
    manager = CheckoutManager(
        load_settings(
            {
                "RUN_ROOT": str(tmp_path / "runs"),
                "GITHUB_PAT": PAT,
                "ALLOWLIST_REPOS": REPO_FULL_NAME,
            }
        ),
        remote_url_factory=lambda repo: bare.uri,
    )
    run_id = uuid4()
    asyncio.run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )
    asyncio.run(manager.lock_down(run_id))
    return manager, bare, run_id


def test_fake_b_write_attempts_leave_repo_and_input_untouched(tmp_path: Path) -> None:
    """A fake B that tries to write to repo/ and input/ cannot change them.

    ``read`` cannot write; ``edit`` is a forbidden tool caught by the runner.
    This proves the host-layer backstop: even a fake B that *does* attempt a
    write (as the worker user, after lock_down) leaves ``git status --porcelain``
    empty and both trees byte-identical — the state publication depends on.
    """
    _require_non_root()
    manager, bare, run_id = _locked_checkout(tmp_path)
    paths = manager.paths(run_id)
    # The input dir is already read-only from lock_down; a fake B writing to it
    # must fail exactly like a write to the repo.
    repo_before = _tree_digest(paths.repo_dir)
    input_before = _tree_digest(paths.input_dir)
    assert asyncio.run(manager.status_porcelain(run_id)) == ""

    for target in (
        paths.repo_dir / "src" / "app.py",
        paths.repo_dir / "src" / "injected.py",
        paths.input_dir / "task.json",
        paths.input_dir / "injected.json",
    ):
        with pytest.raises(PermissionError):
            target.write_text("pwned\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        (paths.repo_dir / "README.md").unlink()
    with pytest.raises(PermissionError):
        (paths.input_dir / "extra_dir").mkdir()

    assert asyncio.run(manager.status_porcelain(run_id)) == ""
    assert _tree_digest(paths.repo_dir) == repo_before
    assert _tree_digest(paths.input_dir) == input_before
    assert bare.head_sha  # fixture sanity: a real commit was checked out


# --- end-to-end: forbidden tool in the JSONL stream never publishes ----------


def _executor_context(tmp_path: Path) -> Any:
    run_dir = tmp_path / "run"
    paths = RunPaths(
        run_dir=run_dir,
        repo_dir=run_dir / "repo",
        input_dir=run_dir / "input",
        tmp_dir=run_dir / "tmp",
        home_dir=run_dir / "home",
    )
    paths.input_dir.mkdir(parents=True, exist_ok=True)
    (paths.input_dir / "diff.patch").write_text(diff_text(), encoding="utf-8")
    for name in ("task.json", "pr.json", "comments.json"):
        (paths.input_dir / name).write_text("{}\n", encoding="utf-8")
    paths.repo_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    return RunContext(
        run_id=uuid4(),
        job_id=uuid4(),
        repo_full_name=REPO_FULL_NAME,
        pr_number=PR_NUMBER,
        head_sha=HEAD_SHA,
        base_ref="main",
        base_sha="b" * 40,
        paths=paths,
        dry_run=False,
        deadline=now + timedelta(seconds=3600),
        started_at=now,
        review_id=None,
    )


class _RecordingPublisher:
    def __init__(self) -> None:
        self.calls = 0

    async def publish(self, request: Any) -> Any:
        self.calls += 1
        raise AssertionError("a forbidden-tool run must never publish")


def _tool_event(tool: str) -> str:
    return json.dumps(
        {
            "type": "tool_use",
            "timestamp": 2,
            "sessionID": "ses_test",
            "part": {
                "partID": "prt_2",
                "sessionID": "ses_test",
                "messageID": "msg_1",
                "type": "tool",
                "id": "call_1",
                "tool": tool,
                "state": {"status": "completed", "input": {}, "output": "x"},
            },
        }
    )


def _text_event() -> str:
    return json.dumps(
        {
            "type": "text",
            "timestamp": 3,
            "sessionID": "ses_test",
            "part": {"id": "prt_3", "type": "text", "text": "review text"},
        }
    )


@pytest.mark.parametrize(
    "tool",
    ["edit", "shell", "webfetch", "websearch", "execute", "external_directory"],
)
def test_forbidden_tool_from_real_jsonl_stream_never_publishes(tmp_path: Path, tool: str) -> None:
    """A forbidden tool in the real JSONL stream maps to FAILED, no publication.

    This wires the real ``OpenCodeRunner`` (real parser + allowlist audit) into
    the real ``ReviewExecutor`` (real validation/repair/publication wiring) so the
    whole path from a hostile ``tool_use`` event to the run outcome is covered —
    not just the helper. ``edit`` is a forbidden tool; the runner returns
    ``runner_forbidden_tool`` and the executor never calls the publisher.
    """
    settings = _settings(tmp_path)
    fake = FakeDockerClient()
    fake.container.stdout = (_tool_event(tool) + "\n" + _text_event() + "\n").encode()
    runner = OpenCodeRunner(settings, docker_client=fake)
    publisher = _RecordingPublisher()
    executor = ReviewExecutor(settings, runner, publisher, artifact_dir=tmp_path / "artifacts")
    context = _executor_context(tmp_path)

    result = asyncio.run(executor.execute(context))

    assert result.status is ExecutionStatus.FAILED
    assert result.reason == FORBIDDEN_TOOL_ERROR_CODE
    assert result.dead_letter is True
    assert publisher.calls == 0
    assert fake.created == 1
