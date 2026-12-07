"""Deterministic Docker doubles for runner tests (no daemon required)."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from uuid import UUID

from app.docker_client import ContainerSpec, ContainerUsage


class FakeContainer:
    """One fake container; ``wait`` can block until ``stop`` is called."""

    def __init__(
        self,
        *,
        container_id: str = "container-1",
        stdout: bytes = b"",
        stderr: bytes = b"",
        exit_code: int = 0,
        block_wait: bool = False,
        wait_error: Exception | None = None,
        start_error: Exception | None = None,
        stop_error: Exception | None = None,
        remove_error: Exception | None = None,
        logs_error: Exception | None = None,
        usage: ContainerUsage | None = None,
        usage_error: Exception | None = None,
    ) -> None:
        self._id = container_id
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code
        self.block_wait = block_wait
        self.wait_error = wait_error
        self.start_error = start_error
        self.stop_error = stop_error
        self.remove_error = remove_error
        self.logs_error = logs_error
        self._usage = usage
        self.usage_error = usage_error
        self.usage_calls = 0
        self.started = False
        self.stopped = False
        self.removed = False
        self.start_calls = 0
        self.wait_calls = 0
        self.logs_calls: list[tuple[bool, bool]] = []
        self.stop_timeouts: list[int] = []
        self._stop_event = threading.Event()

    @property
    def id(self) -> str:
        return self._id

    def start(self) -> None:
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    def wait(self) -> int:
        self.wait_calls += 1
        if self.wait_error is not None:
            raise self.wait_error
        if self.block_wait:
            self._stop_event.wait(timeout=5)
        return self.exit_code

    def logs(self, *, stdout: bool, stderr: bool) -> bytes:
        self.logs_calls.append((stdout, stderr))
        if self.logs_error is not None:
            raise self.logs_error
        if stdout and not stderr:
            return self.stdout
        if stderr and not stdout:
            return self.stderr
        return self.stdout + self.stderr

    def usage(self) -> ContainerUsage | None:
        self.usage_calls += 1
        if self.usage_error is not None:
            raise self.usage_error
        return self._usage

    def stop(self, *, timeout: int) -> None:
        self.stopped = True
        self.stop_timeouts.append(timeout)
        self._stop_event.set()
        if self.stop_error is not None:
            raise self.stop_error

    def remove(self, *, force: bool) -> None:
        self.removed = True
        self._stop_event.set()
        if self.remove_error is not None:
            raise self.remove_error


@dataclass
class FakeDockerClient:
    """Fake client recording every call the runner makes."""

    container: FakeContainer = field(default_factory=FakeContainer)
    image_present: bool = True
    image_error: Exception | None = None
    network_error: Exception | None = None
    stale_error: Exception | None = None
    create_error: Exception | None = None
    image_calls: list[str] = field(default_factory=list)
    network_calls: list[str] = field(default_factory=list)
    stale_run_ids: list[UUID] = field(default_factory=list)
    specs: list[ContainerSpec] = field(default_factory=list)
    created: int = 0
    closed: bool = False

    def image_exists(self, image: str) -> bool:
        self.image_calls.append(image)
        if self.image_error is not None:
            raise self.image_error
        return self.image_present

    def ensure_network(self, name: str) -> None:
        self.network_calls.append(name)
        if self.network_error is not None:
            raise self.network_error

    def remove_run_containers(self, run_id: UUID) -> int:
        self.stale_run_ids.append(run_id)
        if self.stale_error is not None:
            raise self.stale_error
        return 0

    def create_container(self, spec: ContainerSpec) -> FakeContainer:
        self.specs.append(spec)
        if self.create_error is not None:
            raise self.create_error
        self.created += 1
        return self.container

    def close(self) -> None:
        self.closed = True
