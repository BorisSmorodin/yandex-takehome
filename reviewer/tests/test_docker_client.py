from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from app.docker_client import (
    ContainerMount,
    ContainerSpec,
    DockerClientError,
    DockerImageMissingError,
    DockerSdkClient,
)
from docker import APIClient
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.types import Mount

PROXY_VALUES = {
    "httpProxy": "http://proxy-user:proxy-password@proxy.example:3128",
    "httpsProxy": "http://proxy.example:3129",
    "noProxy": "localhost,127.0.0.1",
}
PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")


def _spec() -> ContainerSpec:
    return ContainerSpec(
        image="reviewer-b:2.4.2",
        name="reviewer-b-run-1",
        command=("static review prompt",),
        environment={
            "ALFAGEN_BASE_URL": "https://alfagen.example.invalid/v1",
            "ALFAGEN_API_KEY": "test-only-provider-key",
        },
        labels={"reviewer-run": "run-1", "reviewer-pr": "owner/repo#7"},
        mounts=(
            ContainerMount(
                source=Path("/var/lib/reviewer/runs/run-1/repo"),
                target="/workspace/repo",
            ),
            ContainerMount(
                source=Path("/var/lib/reviewer/runs/run-1/input"),
                target="/workspace/input",
            ),
            ContainerMount(
                source=Path("/var/lib/reviewer/runs/run-1/config"),
                target="/opt/reviewer/config",
            ),
        ),
        network="reviewer-provider",
        user="10002:10002",
        working_dir="/workspace",
        read_only=True,
        tmpfs={"/tmp": "rw,size=512m,mode=1777"},  # noqa: S108
        cap_drop=("ALL",),
        security_opt=("no-new-privileges:true",),
        pids_limit=256,
        mem_limit="2g",
        nano_cpus=2_000_000_000,
    )


class _FakeSdkContainer:
    def __init__(self) -> None:
        self.id = "sdk-container-1"
        self.wait_result: object = {"StatusCode": 0}
        self.logs_result: object = b"stdout\n"
        self.errors: dict[str, Exception] = {}
        self.started = 0
        self.stopped: list[int] = []
        self.removed: list[bool] = []

    def _maybe_raise(self, name: str) -> None:
        error = self.errors.get(name)
        if error is not None:
            raise error

    def start(self) -> None:
        self._maybe_raise("start")
        self.started += 1

    def wait(self) -> object:
        self._maybe_raise("wait")
        return self.wait_result

    def logs(self, *, stdout: bool, stderr: bool) -> object:
        self._maybe_raise("logs")
        return self.logs_result

    def stop(self, *, timeout: int) -> None:
        self._maybe_raise("stop")
        self.stopped.append(timeout)

    def remove(self, *, force: bool) -> None:
        self._maybe_raise("remove")
        self.removed.append(force)


class _FakeImages:
    def __init__(self) -> None:
        self.present = True
        self.error: Exception | None = None
        self.calls: list[str] = []

    def get(self, image: str) -> object:
        self.calls.append(image)
        if self.error is not None:
            raise self.error
        if not self.present:
            raise ImageNotFound("image not found")
        return object()


class _FakeNetworks:
    def __init__(self) -> None:
        self.present = False
        self.get_error: Exception | None = None
        self.create_error: Exception | None = None
        self.create_conflict = False
        self.create_calls: list[tuple[str, dict[str, object]]] = []

    def get(self, name: str) -> object:
        if self.get_error is not None:
            raise self.get_error
        if not self.present:
            raise NotFound("network not found")
        return object()

    def create(self, name: str, **kwargs: object) -> object:
        self.create_calls.append((name, kwargs))
        if self.create_error is not None:
            raise self.create_error
        if self.create_conflict:
            self.present = True
            raise APIError("already exists")
        self.present = True
        return object()


class _FakeContainerCollection:
    def __init__(self, container: _FakeSdkContainer) -> None:
        self._container = container
        self.create_calls: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, object]] = []
        self.create_error: Exception | None = None
        self.list_error: Exception | None = None
        self.stale: list[_FakeSdkContainer] = []

    @staticmethod
    def _proxy_environment(kwargs: dict[str, Any]) -> dict[str, str]:
        """Emulate docker-py ``use_config_proxy`` injection from DOCKER_CONFIG."""
        environment = dict(kwargs.get("environment") or {})
        config_dir = os.environ.get("DOCKER_CONFIG")
        if not config_dir:
            return environment
        path = Path(config_dir) / "config.json"
        if not path.is_file():
            return environment
        config = json.loads(path.read_text(encoding="utf-8"))
        proxies = config.get("proxies", {}).get("default", {})
        for source, target in (
            ("httpProxy", "HTTP_PROXY"),
            ("httpsProxy", "HTTPS_PROXY"),
            ("noProxy", "NO_PROXY"),
        ):
            if source in proxies:
                environment[target] = str(proxies[source])
        return environment

    def create(self, **kwargs: Any) -> _FakeSdkContainer:
        recorded = dict(kwargs)
        if recorded.get("use_config_proxy"):
            recorded["environment"] = self._proxy_environment(recorded)
        self.create_calls.append(recorded)
        if self.create_error is not None:
            raise self.create_error
        return self._container

    def list(self, *, all: bool = False, filters: object = None) -> list[_FakeSdkContainer]:
        self.list_calls.append({"all": all, "filters": filters})
        if self.list_error is not None:
            raise self.list_error
        return self.stale


class _FakeSdkClient:
    def __init__(self) -> None:
        self.container = _FakeSdkContainer()
        self.images = _FakeImages()
        self.networks = _FakeNetworks()
        self.containers = _FakeContainerCollection(self.container)
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_create_container_maps_hardening_and_disables_config_proxy() -> None:
    fake = _FakeSdkClient()
    adapter = DockerSdkClient(fake)

    container = adapter.create_container(_spec())

    assert container.id == "sdk-container-1"
    kwargs = fake.containers.create_calls[0]
    assert kwargs["image"] == "reviewer-b:2.4.2"
    assert kwargs["name"] == "reviewer-b-run-1"
    assert kwargs["command"] == ["static review prompt"]
    assert kwargs["environment"] == {
        "ALFAGEN_BASE_URL": "https://alfagen.example.invalid/v1",
        "ALFAGEN_API_KEY": "test-only-provider-key",
    }
    assert kwargs["labels"] == {"reviewer-run": "run-1", "reviewer-pr": "owner/repo#7"}
    assert kwargs["user"] == "10002:10002"
    assert kwargs["working_dir"] == "/workspace"
    assert kwargs["read_only"] is True
    assert kwargs["tmpfs"] == {"/tmp": "rw,size=512m,mode=1777"}  # noqa: S108
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges:true"]
    assert kwargs["pids_limit"] == 256
    assert kwargs["mem_limit"] == "2g"
    assert kwargs["nano_cpus"] == 2_000_000_000
    assert kwargs["auto_remove"] is False
    assert kwargs["stdin_open"] is False
    assert kwargs["tty"] is False
    assert kwargs["use_config_proxy"] is False

    mounts = kwargs["mounts"]
    assert len(mounts) == 3
    assert all(isinstance(mount, Mount) for mount in mounts)
    by_target = {mount["Target"]: mount for mount in mounts}
    assert by_target["/workspace/repo"]["Source"] == "/var/lib/reviewer/runs/run-1/repo"
    assert by_target["/workspace/repo"]["ReadOnly"] is True
    assert by_target["/workspace/repo"]["Type"] == "bind"
    assert by_target["/workspace/input"]["ReadOnly"] is True
    assert by_target["/opt/reviewer/config"]["ReadOnly"] is True


def test_create_container_maps_the_optional_ca_mount(tmp_path: Path) -> None:
    ca_bundle = tmp_path / "alfa-ca.pem"
    ca_bundle.write_text("test-only\n", encoding="utf-8")
    base = _spec()
    spec = replace(
        base,
        environment={
            **base.environment,
            "NODE_EXTRA_CA_CERTS": "/opt/reviewer/ca/ca.pem",
            "SSL_CERT_FILE": "/opt/reviewer/ca/ca.pem",
        },
        mounts=(
            *base.mounts,
            ContainerMount(source=ca_bundle, target="/opt/reviewer/ca/ca.pem"),
        ),
    )
    fake = _FakeSdkClient()

    DockerSdkClient(fake).create_container(spec)

    kwargs = fake.containers.create_calls[0]
    mounts = kwargs["mounts"]
    assert len(mounts) == 4
    by_target = {mount["Target"]: mount for mount in mounts}
    assert by_target["/opt/reviewer/ca/ca.pem"]["Source"] == str(ca_bundle)
    assert by_target["/opt/reviewer/ca/ca.pem"]["ReadOnly"] is True
    assert by_target["/opt/reviewer/ca/ca.pem"]["Type"] == "bind"
    assert kwargs["environment"]["NODE_EXTRA_CA_CERTS"] == "/opt/reviewer/ca/ca.pem"
    assert kwargs["environment"]["SSL_CERT_FILE"] == "/opt/reviewer/ca/ca.pem"


def test_docker_config_proxy_is_not_injected_into_b_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker_config = tmp_path / "docker"
    docker_config.mkdir()
    (docker_config / "config.json").write_text(
        json.dumps({"proxies": {"default": PROXY_VALUES}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(docker_config))
    fake = _FakeSdkClient()
    adapter = DockerSdkClient(fake)

    adapter.create_container(_spec())

    kwargs = fake.containers.create_calls[0]
    assert kwargs["use_config_proxy"] is False
    environment = kwargs["environment"]
    for key in PROXY_ENV_KEYS:
        assert key not in environment
    assert "proxy-user" not in repr(environment)
    assert "proxy-password" not in repr(environment)


def test_docker_py_proxy_injection_is_controlled_by_use_config_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control for the regression: real docker-py reads DOCKER_CONFIG proxies."""
    docker_config = tmp_path / "docker"
    docker_config.mkdir()
    (docker_config / "config.json").write_text(
        json.dumps({"proxies": {"default": PROXY_VALUES}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(docker_config))
    api = APIClient(version="1.43")
    captured: list[dict[str, Any]] = []

    def _capture(
        config: dict[str, Any],
        name: str | None = None,
        platform: str | None = None,
    ) -> dict[str, str]:
        captured.append(config)
        return {"Id": "x"}

    monkeypatch.setattr(api, "create_container_from_config", _capture)

    api.create_container(
        "reviewer-b:2.4.2",
        environment={"ALFAGEN_API_KEY": "test-only-provider-key"},
        use_config_proxy=False,
    )
    disabled_env = captured[-1]["Env"]

    api.create_container(
        "reviewer-b:2.4.2",
        environment={"ALFAGEN_API_KEY": "test-only-provider-key"},
        use_config_proxy=True,
    )
    enabled_env = captured[-1]["Env"]

    assert all(not item.startswith(PROXY_ENV_KEYS) for item in disabled_env)
    assert any(item.startswith("HTTP_PROXY=") for item in enabled_env)
    assert any(item.startswith("HTTPS_PROXY=") for item in enabled_env)


def test_image_exists_and_image_errors_are_mapped() -> None:
    fake = _FakeSdkClient()
    adapter = DockerSdkClient(fake)

    assert adapter.image_exists("reviewer-b:2.4.2") is True
    fake.images.present = False
    assert adapter.image_exists("reviewer-b:2.4.2") is False

    fake.images.error = DockerException("daemon\nfailed")
    with pytest.raises(DockerClientError) as exc_info:
        adapter.image_exists("reviewer-b:2.4.2")
    assert "daemon failed" in str(exc_info.value)
    assert "\n" not in str(exc_info.value)
    assert len(str(exc_info.value)) <= 500


def test_create_container_maps_image_not_found() -> None:
    fake = _FakeSdkClient()
    fake.containers.create_error = ImageNotFound("gone")
    adapter = DockerSdkClient(fake)

    with pytest.raises(DockerImageMissingError):
        adapter.create_container(_spec())


def test_docker_errors_redact_url_credentials() -> None:
    fake = _FakeSdkClient()
    fake.images.error = DockerException(
        "daemon failed for https://proxy-user:proxy-password@proxy.example:3128"
    )
    adapter = DockerSdkClient(fake)

    with pytest.raises(DockerClientError) as exc_info:
        adapter.image_exists("reviewer-b:2.4.2")
    message = str(exc_info.value)
    assert "proxy-user" not in message
    assert "proxy-password" not in message
    assert "***@proxy.example:3128" in message


def test_container_wait_logs_stop_remove() -> None:
    fake = _FakeSdkClient()
    adapter = DockerSdkClient(fake)
    container = adapter.create_container(_spec())
    fake.container.wait_result = {"StatusCode": 3}

    assert container.wait() == 3
    assert container.logs(stdout=True, stderr=False) == b"stdout\n"
    fake.container.logs_result = "stderr\n"
    assert container.logs(stdout=False, stderr=True) == b"stderr\n"
    container.start()
    container.stop(timeout=10)
    container.remove(force=True)

    assert fake.container.started == 1
    assert fake.container.stopped == [10]
    assert fake.container.removed == [True]


@pytest.mark.parametrize("result", [None, {}, {"StatusCode": "3"}, {"StatusCode": True}])
def test_container_wait_rejects_invalid_status(result: object) -> None:
    fake = _FakeSdkClient()
    fake.container.wait_result = result
    adapter = DockerSdkClient(fake)
    container = adapter.create_container(_spec())

    with pytest.raises(DockerClientError):
        container.wait()


def test_container_errors_are_bounded_and_sanitized() -> None:
    fake = _FakeSdkClient()
    fake.container.errors["wait"] = DockerException("daemon\nfailed\n" + "x" * 1000)
    adapter = DockerSdkClient(fake)
    container = adapter.create_container(_spec())

    with pytest.raises(DockerClientError) as exc_info:
        container.wait()
    message = str(exc_info.value)
    assert "\n" not in message
    assert len(message) <= 500
    assert message.startswith("DockerException: daemon failed")


def test_container_not_found_is_idempotent() -> None:
    fake = _FakeSdkClient()
    fake.container.errors["stop"] = NotFound("gone")
    fake.container.errors["remove"] = NotFound("gone")
    adapter = DockerSdkClient(fake)
    container = adapter.create_container(_spec())

    container.stop(timeout=10)
    container.remove(force=True)


def test_container_other_errors_are_raised() -> None:
    fake = _FakeSdkClient()
    fake.container.errors["start"] = DockerException("start failed")
    fake.container.errors["logs"] = DockerException("logs failed")
    fake.container.errors["stop"] = DockerException("stop failed")
    fake.container.errors["remove"] = DockerException("remove failed")
    adapter = DockerSdkClient(fake)
    container = adapter.create_container(_spec())

    with pytest.raises(DockerClientError):
        container.start()
    with pytest.raises(DockerClientError):
        container.logs(stdout=True, stderr=False)
    with pytest.raises(DockerClientError):
        container.stop(timeout=10)
    with pytest.raises(DockerClientError):
        container.remove(force=True)


def test_container_logs_rejects_unknown_type() -> None:
    fake = _FakeSdkClient()
    fake.container.logs_result = 123
    adapter = DockerSdkClient(fake)
    container = adapter.create_container(_spec())

    with pytest.raises(DockerClientError):
        container.logs(stdout=True, stderr=False)


def test_ensure_network_creates_missing_network_and_handles_race() -> None:
    fake = _FakeSdkClient()
    adapter = DockerSdkClient(fake)

    adapter.ensure_network("reviewer-provider")
    assert fake.networks.create_calls[0][0] == "reviewer-provider"
    assert fake.networks.create_calls[0][1]["driver"] == "bridge"
    assert fake.networks.create_calls[0][1]["check_duplicate"] is True

    race = _FakeSdkClient()
    race.networks.create_conflict = True
    DockerSdkClient(race).ensure_network("reviewer-provider")


def test_ensure_network_errors_are_wrapped() -> None:
    fake = _FakeSdkClient()
    fake.networks.get_error = DockerException("get failed")
    with pytest.raises(DockerClientError):
        DockerSdkClient(fake).ensure_network("reviewer-provider")

    fake = _FakeSdkClient()
    fake.networks.create_error = DockerException("create failed")
    with pytest.raises(DockerClientError):
        DockerSdkClient(fake).ensure_network("reviewer-provider")


def test_remove_run_containers_filters_and_ignores_not_found() -> None:
    fake = _FakeSdkClient()
    first = _FakeSdkContainer()
    second = _FakeSdkContainer()
    second.errors["remove"] = NotFound("gone")
    fake.containers.stale = [first, second]
    adapter = DockerSdkClient(fake)

    removed = adapter.remove_run_containers(UUID(int=1))

    assert removed == 1
    assert fake.containers.list_calls[0]["all"] is True
    assert fake.containers.list_calls[0]["filters"] == {
        "label": "reviewer-run=00000000-0000-0000-0000-000000000001"
    }
    assert first.removed == [True]
    assert second.removed == []


def test_remove_run_containers_errors_are_wrapped() -> None:
    fake = _FakeSdkClient()
    fake.containers.list_error = DockerException("list failed")
    with pytest.raises(DockerClientError):
        DockerSdkClient(fake).remove_run_containers(UUID(int=1))

    fake = _FakeSdkClient()
    stale = _FakeSdkContainer()
    stale.errors["remove"] = DockerException("remove failed")
    fake.containers.stale = [stale]
    with pytest.raises(DockerClientError):
        DockerSdkClient(fake).remove_run_containers(UUID(int=1))


def test_close_delegates_to_sdk_client() -> None:
    fake = _FakeSdkClient()
    DockerSdkClient(fake).close()

    assert fake.closed is True
