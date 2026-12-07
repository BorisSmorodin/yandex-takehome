"""Prometheus scrape listener for the non-HTTP processes (spec §12.2, T-16).

The API serves ``/metrics`` through FastAPI. The worker and the poller have no
HTTP server of their own, yet they are the processes that produce most of the
§12.2 metrics. Because the registry is per process, each process must expose its
own snapshot — otherwise ``jobs_total``/``runs_total``/``poll_total``/
``opencode_duration_seconds`` would never be scrapeable at all.

This module starts a tiny stdlib ``ThreadingHTTPServer`` on ``METRICS_PORT``
(default 9100) in a daemon thread. It serves exactly one path, ``/metrics``, and
nothing else. There is no authentication by design: spec §12.2 scopes the
endpoint to the internal network, and the Compose file publishes no port for
``worker``/``poller``, so it is unreachable from outside. Do not publish it.

DB-backed gauges are computed on the process's own event loop via
``run_coroutine_threadsafe``; a slow or failed query degrades the scrape to the
process-local counters instead of failing it.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.metrics import collect_gauges, render_metrics

logger = logging.getLogger(__name__)

METRICS_PATH: Final[str] = "/metrics"
GAUGE_QUERY_TIMEOUT_SECONDS: Final[float] = 3.0

GaugeProvider = Callable[[], Mapping[str, float | int | None] | None]


class _MetricsHandler(BaseHTTPRequestHandler):
    """One-path handler; ``render`` is injected by :func:`start_metrics_server`."""

    server_version = "reviewer-metrics"
    sys_version = ""
    render: GaugeProvider

    def do_GET(self) -> None:
        if urlparse(self.path).path != METRICS_PATH:
            self.send_response(404)
            self.end_headers()
            return
        try:
            gauges = self.render()
        except Exception as exc:  # a gauge failure must not 500 the scrape
            logger.warning("metrics_gauge_failed error_type=%s", type(exc).__name__)
            gauges = None
        body = render_metrics(gauges).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        # Per-scrape access logging is noise; observability must stay quiet.
        return


class _FastThreadingHTTPServer(ThreadingHTTPServer):
    """Avoid the blocking ``socket.getfqdn`` reverse-DNS lookup on bind.

    ``HTTPServer.server_bind`` resolves the host name, which can stall for
    seconds on a container without reverse DNS. That would delay worker/poller
    startup, so the name is taken verbatim instead; nothing uses it for the
    single ``/metrics`` path.
    """

    def server_bind(self) -> None:
        import socketserver

        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def loop_gauge_provider(
    loop: asyncio.AbstractEventLoop,
    session_factory: async_sessionmaker[AsyncSession],
    run_root: Path,
) -> GaugeProvider:
    """Build a gauge provider that runs the async query on ``loop``.

    The scrape thread must not touch the async engine directly, so the query is
    scheduled onto the worker/poller loop and awaited with a bounded timeout.
    """

    def provider() -> Mapping[str, float | int | None] | None:
        future = asyncio.run_coroutine_threadsafe(
            collect_gauges(session_factory, run_root=run_root),
            loop,
        )
        return future.result(timeout=GAUGE_QUERY_TIMEOUT_SECONDS)

    return provider


def start_metrics_server(
    port: int,
    gauges: GaugeProvider,
    *,
    # Bind all interfaces on purpose: a Compose Prometheus reaches the worker by
    # service name (container IP). The port is never published outside the
    # internal network, and there is no auth by design (spec §12.2).
    host: str = "0.0.0.0",  # noqa: S104
) -> ThreadingHTTPServer:
    """Start the daemon listener and return the server (caller may shut it down).

    ``port == 0`` binds an ephemeral port, which tests use to avoid collisions.
    A bind failure propagates so the caller can log and continue: metrics must
    never prevent the worker/poller from doing their real work.
    """
    handler = type(
        "_BoundMetricsHandler",
        (_MetricsHandler,),
        {"render": staticmethod(gauges)},
    )
    server = _FastThreadingHTTPServer((host, port), handler)
    # A short poll interval makes shutdown() fast, which matters under the
    # Compose stop_grace_period when the worker receives SIGTERM.
    server.timeout = 0.2
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.05),
        name="reviewer-metrics",
        daemon=True,
    )
    thread.start()
    logger.info("metrics_listener_started port=%s", server.server_address[1])
    return server


__all__ = [
    "GAUGE_QUERY_TIMEOUT_SECONDS",
    "METRICS_PATH",
    "GaugeProvider",
    "loop_gauge_provider",
    "start_metrics_server",
]
