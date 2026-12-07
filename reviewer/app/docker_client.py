"""Thin Docker SDK boundary for the ephemeral B container.

The runner never talks to docker-py directly: it builds a :class:`ContainerSpec`
and hands it to a :class:`DockerClient`. Tests inject a fake client, while the
production adapter (``DockerSdkClient``) uses the Docker socket mounted into the
C app (D-079).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol
from uuid import UUID

from docker import DockerClient as SdkDockerClient
from docker.errors import APIError as DockerAPIError
from docker.errors import DockerException, ImageNotFound, NotFound
from docker.types import Mount as SdkMount

__all__ = [
    "RUN_CONTAINER_LABEL",
    "ContainerMount",
    "ContainerSpec",
    "ContainerUsage",
    "DockerClient",
    "DockerClientError",
    "DockerContainer",
    "DockerImageMissingError",
    "DockerNetworkConfigError",
    "DockerSdkClient",
    "RunContainerGc",
    "RunContainerRef",
]

# Label the runner puts on every B container (``app.runner.LABEL_RUN``).
# Kept as a duplicate constant here so the Docker boundary does not import the
# runner module (which would create an import cycle).
RUN_CONTAINER_LABEL: Final[str] = "reviewer-run"


class DockerClientError(Exception):
    """A sanitized Docker daemon/API failure."""


class DockerImageMissingError(DockerClientError):
    """The configured B image is not present locally; never pull implicitly."""


class DockerNetworkConfigError(DockerClientError):
    """The B provider network exists or was created without ``internal``.

    An ``internal`` Docker network has no gateway to the host/Internet, so B can
    only reach peers on the same network (the provider sidecar/proxy). A plain
    bridge would give B unbounded egress (spec §10.1/§11.2: egress only to the
    provider). This is a configuration error, never something to retry: the run
    must fail closed rather than silently use an unsafe network.
    """


@dataclass(frozen=True)
class ContainerUsage:
    """Resource totals reported by the Docker daemon for one container.

    ``cpu_ms`` is the container CPU time from ``cpu_stats.cpu_usage.total_usage``
    (nanoseconds since start, converted to milliseconds). ``peak_memory_mb`` is
    the peak RSS in MiB from ``memory_stats.peak`` (falling back to
    ``max_usage``). A field is ``None`` when the daemon does not report it; the
    runner never invents a value.
    """

    cpu_ms: int | None = None
    peak_memory_mb: int | None = None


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

    def usage(self) -> ContainerUsage | None: ...


@dataclass(frozen=True)
class RunContainerRef:
    """One stale B container as seen by the sweeper (D-132).

    ``run_id`` is parsed from the ``reviewer-run`` label; ``created_at`` is the
    container creation time used for the age guard. Both may be ``None`` when
    the daemon does not report them, in which case the sweeper leaves the
    container alone instead of guessing.
    """

    container_id: str
    run_id: UUID | None
    created_at: datetime | None
    running: bool


class DockerClient(Protocol):
    """Docker operations used by :class:`app.runner.OpenCodeRunner`."""

    def image_exists(self, image: str) -> bool: ...

    def ensure_network(self, name: str) -> None: ...

    def remove_run_containers(self, run_id: UUID) -> int: ...

    def create_container(self, spec: ContainerSpec) -> DockerContainer: ...

    def close(self) -> None: ...


class RunContainerGc(Protocol):
    """Minimal Docker surface the sweeper needs for stale-container GC (D-132)."""

    def list_run_containers(self) -> Sequence[RunContainerRef]: ...

    def remove_container(self, container_id: str) -> bool: ...


def _parse_run_id(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value.strip())
    except ValueError:
        return None


def _container_labels(attrs: object) -> Mapping[str, object] | None:
    """Read the container labels from docker-py ``Container.attrs``.

    docker-py puts user labels under ``attrs["Config"]["Labels"]``; the
    top-level ``attrs["Labels"]`` is not part of the inspect response. Older
    payloads/fakes may still expose a top-level ``Labels`` mapping, so that is
    kept as a defensive fallback. ``None`` means "no labels available".
    """
    if not isinstance(attrs, Mapping):
        return None
    config = attrs.get("Config")
    if isinstance(config, Mapping):
        labels = config.get("Labels")
        if isinstance(labels, Mapping):
            return labels
    labels = attrs.get("Labels")
    if isinstance(labels, Mapping):
        return labels
    return None


def _container_running(attrs: object) -> bool:
    """Read ``State.Running`` from ``Container.attrs``; ``False`` when absent."""
    if not isinstance(attrs, Mapping):
        return False
    state = attrs.get("State")
    return isinstance(state, Mapping) and state.get("Running") is True


def _network_is_internal(network: object) -> bool:
    """Read the daemon-reported ``Internal`` flag from an SDK network object.

    docker-py exposes the inspect payload on ``network.attrs``; the flag lives
    at ``attrs["Internal"]``. A missing/absent/invalid value counts as *not*
    internal, so an unknown network is treated as unsafe (fail closed).
    """
    attrs = getattr(network, "attrs", None)
    if not isinstance(attrs, Mapping):
        return False
    return attrs.get("Internal") is True


def _parse_created(value: object) -> datetime | None:
    """Parse a Docker ``Created`` timestamp; ``None`` when absent/unparseable."""
    if not isinstance(value, str) or not value.strip():
        return None
    text_value = value.strip()
    # Docker returns nanosecond precision; fromisoformat accepts at most µs.
    if text_value.endswith("Z"):
        text_value = text_value[:-1] + "+00:00"
    match = re.match(r"^(.*\.\d{6})\d+([+-]\d{2}:?\d{2})$", text_value)
    if match is not None:
        text_value = match.group(1) + match.group(2)
    try:
        parsed = datetime.fromisoformat(text_value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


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

    def usage(self) -> ContainerUsage | None:
        """One non-streaming ``stats`` sample, mapped to spec §12.1 fields.

        ``stream=False`` returns a single CPU sample, so no CPU *percentage* can
        be derived, but ``cpu_usage.total_usage`` is the absolute container CPU
        time in nanoseconds — exactly ``cpu_ms``. The peak memory is read from
        the same payload. Any daemon error is reported as ``None`` (the run is
        already finished; usage is observability, not correctness).
        """
        try:
            stats = self._container.stats(stream=False)  # type: ignore[attr-defined]
        except (DockerException, NotImplementedError):
            return None
        if not isinstance(stats, Mapping):
            return None
        cpu_ms: int | None = None
        cpu_stats = stats.get("cpu_stats")
        if isinstance(cpu_stats, Mapping):
            cpu_usage = cpu_stats.get("cpu_usage")
            if isinstance(cpu_usage, Mapping):
                total_usage = cpu_usage.get("total_usage")
                if isinstance(total_usage, int) and not isinstance(total_usage, bool):
                    cpu_ms = max(total_usage, 0) // 1_000_000
        peak_memory_mb: int | None = None
        memory_stats = stats.get("memory_stats")
        if isinstance(memory_stats, Mapping):
            peak = memory_stats.get("peak")
            if not isinstance(peak, int) or isinstance(peak, bool):
                peak = memory_stats.get("max_usage")
            if isinstance(peak, int) and not isinstance(peak, bool):
                peak_memory_mb = max(peak, 0) // (1024 * 1024)
        if cpu_ms is None and peak_memory_mb is None:
            return None
        return ContainerUsage(cpu_ms=cpu_ms, peak_memory_mb=peak_memory_mb)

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
        """Create the provider network as ``internal`` or verify it already is.

        B must have egress only to the provider (spec §10.1/§11.2, AC-19). An
        ``internal`` Docker network has no NAT gateway to the host/Internet, so a
        plain bridge would be a silent egress leak. This method:

        * returns quietly when the network already exists **and** its actual
          ``Internal`` flag is ``true`` (the daemon is the source of truth; we
          do not trust the name);
        * raises :class:`DockerNetworkConfigError` when the network exists with
          ``Internal=false`` — an unsafe network must never be used silently;
        * creates the network with ``internal=True`` when missing and then
          re-reads it to confirm ``Internal`` is actually ``true`` (fail closed
          if the daemon did not honour it).
        """
        existing = self._get_network(name)
        if existing is not None:
            self._require_internal(existing, name)
            return
        try:
            self._client.networks.create(
                name,
                driver="bridge",
                internal=True,
                check_duplicate=True,
            )
        except DockerAPIError as exc:
            # A concurrent deployment may have created it between get/create.
            # Re-read it and still require ``internal``.
            raced = self._get_network(name)
            if raced is None:
                raise DockerClientError(_message(exc)) from exc
            self._require_internal(raced, name)
            return
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        created = self._get_network(name)
        if created is None:  # pragma: no cover - created just above
            raise DockerNetworkConfigError(
                f"B provider network {name!r} was not found after creation"
            )
        self._require_internal(created, name)

    def _get_network(self, name: str) -> object | None:
        """Return the SDK network object, or ``None`` when it does not exist."""
        try:
            network: object = self._client.networks.get(name)
        except NotFound:
            return None
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        return network

    @staticmethod
    def _require_internal(network: object, name: str) -> None:
        """Fail closed unless the network's actual ``Internal`` flag is true."""
        if not _network_is_internal(network):
            raise DockerNetworkConfigError(
                f"B provider network {name!r} exists but is not internal; refusing "
                "to run B with unbounded egress (spec §11.2)"
            )

    def remove_run_containers(self, run_id: UUID) -> int:
        containers = self._list_sdk_containers(f"{RUN_CONTAINER_LABEL}={run_id}")
        return self._remove_sdk_containers(containers)

    def list_run_containers(self) -> Sequence[RunContainerRef]:
        """List every B container carrying the ``reviewer-run`` label."""
        containers = self._list_sdk_containers(RUN_CONTAINER_LABEL)
        result: list[RunContainerRef] = []
        for container in containers:
            attrs = getattr(container, "attrs", None)
            labels = _container_labels(attrs)
            created = attrs.get("Created") if isinstance(attrs, Mapping) else None
            result.append(
                RunContainerRef(
                    container_id=str(getattr(container, "id", "") or ""),
                    run_id=_parse_run_id(
                        labels.get(RUN_CONTAINER_LABEL) if labels is not None else None
                    ),
                    created_at=_parse_created(created),
                    running=_container_running(attrs),
                )
            )
        return result

    def remove_container(self, container_id: str) -> bool:
        """Force-remove one container by id; ``False`` when it is already gone."""
        try:
            container = self._client.containers.get(container_id)
        except NotFound:
            return False
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        return self._remove_sdk_containers([container]) > 0

    def _list_sdk_containers(self, label_filter: str) -> Sequence[object]:
        try:
            containers: Sequence[object] = self._client.containers.list(
                all=True,
                filters={"label": label_filter},
            )
        except DockerException as exc:
            raise DockerClientError(_message(exc)) from exc
        return containers

    def _remove_sdk_containers(self, containers: Sequence[object]) -> int:
        removed = 0
        for container in containers:
            try:
                container.remove(force=True)  # type: ignore[attr-defined]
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
