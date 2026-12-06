"""Thin Docker SDK boundary for the ephemeral B container.

The runner never talks to docker-py directly: it builds a :class:`ContainerSpec`
and hands it to a :class:`DockerClient`. Tests inject a fake client, while the
production adapter (``DockerSdkClient``) uses the Docker socket mounted into the
C app (D-079).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from docker import DockerClient as SdkDockerClient
from docker.errors import APIError as DockerAPIError
from docker.errors import DockerException, ImageNotFound, NotFound
from docker.types import Mount as SdkMount

__all__ = [
    "ContainerMount",
    "ContainerSpec",
    "DockerClient",
    "DockerClientError",
    "DockerContainer",
    "DockerImageMissingError",
    "DockerSdkClient",
]


class DockerClientError(Exception):
    """A sanitized Docker daemon/API failure."""


class DockerImageMissingError(DockerClientError):
    """The configured B image is not present locally; never pull implicitly."""


@dataclass(frozen=True)
class ContainerMount:
    """One bind mount for the B container; all runner mounts are read-only."""

    source: Path
    target: str
    read_only: bool = True


@dataclass(frozen=True)
class ContainerSpec:
    """The complete B container configuration; no host environment inheritance."""

    image: str
    name: str
    command: tuple[str, ...]
    environment: Mapping[str, str]
    labels: Mapping[str, str]
    mounts: tuple[ContainerMount, ...]
    network: str
    user: str
    working_dir: str
    read_only: bool
    tmpfs: Mapping[str, str]
    cap_drop: tuple[str, ...]
    security_opt: tuple[str, ...]
    pids_limit: int
    mem_limit: str
    nano_cpus: int
    auto_remove: bool = False


class DockerContainer(Protocol):
    """Operations the runner needs from one created container."""

    @property
    def id(self) -> str: ...

    def start(self) -> None: ...

    def wait(self) -> int: ...

    def logs(self, *, stdout: bool, stderr: bool) -> bytes: ...

    def stop(self, *, timeout: int) -> None: ...

    def remove(self, *, force: bool) -> None: ...


class DockerClient(Protocol):
    """Docker operations used by :class:`app.runner.OpenCodeRunner`."""

    def image_exists(self, image: str) -> bool: ...

    def ensure_network(self, name: str) -> None: ...

    def remove_run_containers(self, run_id: UUID) -> int: ...

    def create_container(self, spec: ContainerSpec) -> DockerContainer: ...

    def close(self) -> None: ...


def _message(exc: BaseException) -> str:
    """Keep the exception class name and a bounded, credential-free message."""
    text = " ".join(str(exc).split())
    text = re.sub(r"(?i)(://)[^/@\s]+@", r"\1***@", text)
    return f"{type(exc).__name__}: {text}"[:500] if text else type(exc).__name__


class _SdkContainer:
    """Adapter from docker-py ``Container`` to :class:`DockerContainer`."""

    def __init__(self, container: object) -> None:
        self._container = container

    @property
    def id(self) -> str:
        return str(getattr(self._container, "id", "") or "")

    def start(self) -> None:
        try:
            self._container.start()  # type: ignore[attr-defined]
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc

    def wait(self) -> int:
        try:
            result = self._container.wait()  # type: ignore[attr-defined]
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        if not isinstance(result, Mapping):
            raise DockerClientError("docker wait returned a non-mapping result")
        status = result.get("StatusCode")
        if not isinstance(status, int) or isinstance(status, bool):
            raise DockerClientError("docker wait returned no integer StatusCode")
        return status

    def logs(self, *, stdout: bool, stderr: bool) -> bytes:
        try:
            data = self._container.logs(stdout=stdout, stderr=stderr)  # type: ignore[attr-defined]
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        if isinstance(data, bytes):
            return data
        if isinstance(data, str):
            return data.encode("utf-8", errors="replace")
        raise DockerClientError("docker logs returned an unexpected value")

    def stop(self, *, timeout: int) -> None:
        try:
            self._container.stop(timeout=timeout)  # type: ignore[attr-defined]
        except NotFound:
            return
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc

    def remove(self, *, force: bool) -> None:
        try:
            self._container.remove(force=force)  # type: ignore[attr-defined]
        except NotFound:
            return
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc


class DockerSdkClient:
    """Production Docker client using the mounted Docker socket."""

    def __init__(self, client: SdkDockerClient | None = None) -> None:
        self._client = client if client is not None else _from_env()

    def image_exists(self, image: str) -> bool:
        try:
            self._client.images.get(image)
        except ImageNotFound:
            return False
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        return True

    def ensure_network(self, name: str) -> None:
        try:
            self._client.networks.get(name)
            return
        except NotFound:
            pass
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        try:
            self._client.networks.create(name, driver="bridge", check_duplicate=True)
        except DockerAPIError as exc:
            # A concurrent deployment may have created it between get/create.
            try:
                self._client.networks.get(name)
            except DockerException:
                raise DockerClientError(_message(exc)) from exc
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc

    def remove_run_containers(self, run_id: UUID) -> int:
        try:
            containers = self._client.containers.list(
                all=True,
                filters={"label": f"reviewer-run={run_id}"},
            )
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        removed = 0
        for container in containers:
            try:
                container.remove(force=True)
            except NotFound:
                continue
            except DockerException as exc:
                raise DockerClientError(_message(exc)) from exc
            removed += 1
        return removed

    def create_container(self, spec: ContainerSpec) -> DockerContainer:
        mounts = [
            SdkMount(
                target=mount.target,
                source=str(mount.source),
                type="bind",
                read_only=mount.read_only,
            )
            for mount in spec.mounts
        ]
        try:
            container = self._client.containers.create(
                image=spec.image,
                name=spec.name,
                command=list(spec.command),
                detach=True,
                environment=dict(spec.environment),
                labels=dict(spec.labels),
                mounts=mounts,
                network=spec.network,
                user=spec.user,
                working_dir=spec.working_dir,
                read_only=spec.read_only,
                tmpfs=dict(spec.tmpfs),
                cap_drop=list(spec.cap_drop),
                security_opt=list(spec.security_opt),
                pids_limit=spec.pids_limit,
                mem_limit=spec.mem_limit,
                nano_cpus=spec.nano_cpus,
                auto_remove=spec.auto_remove,
                stdin_open=False,
                tty=False,
                use_config_proxy=False,
            )
        except ImageNotFound as exc:
            raise DockerImageMissingError(_message(exc)) from exc
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        return _SdkContainer(container)

    def close(self) -> None:
        try:
            self._client.close()
        except DockerException:
            return


def _from_env() -> SdkDockerClient:
    try:
        return SdkDockerClient.from_env()
    except DockerException as exc:
        raise DockerClientError(_message(exc)) from exc
