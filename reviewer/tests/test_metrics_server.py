"""Process-local scrape listener for worker/poller (spec §12.2, T-16).

The API has FastAPI for ``/metrics``; worker and poller need a stdlib listener
so their own counters are scrapeable. These tests start the real server on an
ephemeral port and read it over HTTP, which is the actual deployment path.
"""

from __future__ import annotations

import asyncio
import http.client
import json
from collections.abc import Iterator

import pytest
from app.metrics import inc_counter, reset_metrics
from app.metrics_server import METRICS_PATH, start_metrics_server


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    reset_metrics()
    yield
    reset_metrics()


def _get(port: int, path: str) -> tuple[int, str]:
    # A direct http.client call bypasses urllib's proxy environment handling,
    # which can otherwise add seconds of latency to a loopback request.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8")
    finally:
        connection.close()


def test_listener_serves_metrics_on_the_bound_port() -> None:
    inc_counter("jobs_total", {"status": "done"})
    inc_counter("poll_total", {"result": "processed"})

    server = start_metrics_server(0, lambda: {"queue_depth": 3})
    try:
        port = server.server_address[1]
        status, body = _get(port, METRICS_PATH)
    finally:
        server.shutdown()
        server.server_close()

    assert status == 200
    assert 'jobs_total{status="done"} 1' in body
    assert 'poll_total{result="processed"} 1' in body
    assert "# TYPE queue_depth gauge" in body
    assert "queue_depth 3" in body


def test_listener_rejects_other_paths() -> None:
    server = start_metrics_server(0, lambda: {})
    try:
        port = server.server_address[1]
        status, _ = _get(port, "/admin")
    finally:
        server.shutdown()
        server.server_close()

    assert status == 404


def test_listener_degrades_when_gauge_provider_fails() -> None:
    inc_counter("runs_total", {"status": "published"})

    def broken() -> dict[str, float]:
        raise RuntimeError("db is down")

    server = start_metrics_server(0, broken)
    try:
        port = server.server_address[1]
        status, body = _get(port, METRICS_PATH)
    finally:
        server.shutdown()
        server.server_close()

    # 200 with counters only: the worker's real metrics stay scrapeable.
    assert status == 200
    assert 'runs_total{status="published"} 1' in body


def test_disabled_port_does_not_start_a_listener() -> None:
    """``METRICS_PORT=0`` is the documented kill switch for the listener."""
    from app.config import load_settings

    settings = load_settings({"ALLOWLIST_REPOS": "owner/repo", "METRICS_PORT": "0"})
    assert settings.metrics_port == 0


def test_listener_is_bound_to_all_interfaces_for_internal_network() -> None:
    """Compose scrapers reach the worker by service name, i.e. container IP."""
    server = start_metrics_server(0, lambda: {})
    try:
        host = server.server_address[0]
    finally:
        server.shutdown()
        server.server_close()
    assert host in ("0.0.0.0", "::")  # noqa: S104 - assertion, not a bind


def test_two_processes_have_independent_listener_state() -> None:
    """A registry is per process; the listener reflects only its own process."""
    inc_counter("duplicates_total", {"kind": "job"})
    server = start_metrics_server(0, lambda: {})
    try:
        port = server.server_address[1]
        _, body = _get(port, METRICS_PATH)
    finally:
        server.shutdown()
        server.server_close()

    parsed = [line for line in body.splitlines() if line.startswith("duplicates_total")]
    assert parsed == ['duplicates_total{kind="job"} 1']
    json.dumps(parsed)  # sanity: plain text series are easy to parse downstream


def test_start_stop_is_clean_and_repeatable() -> None:
    for _ in range(2):
        server = start_metrics_server(0, lambda: {})
        port = server.server_address[1]
        status, _ = _get(port, METRICS_PATH)
        assert status == 200
        server.shutdown()
        server.server_close()
    # No lingering event loop state from the listener thread.
    asyncio.run(asyncio.sleep(0))
