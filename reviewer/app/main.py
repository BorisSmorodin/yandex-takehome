"""FastAPI application factory for the C API process.

T-2 added liveness/readiness; T-3 adds the configurable GitHub webhook route;
T-16 adds structured logging and the Prometheus ``/metrics`` endpoint.

``/metrics`` is served on the internal network without authentication, as spec
§12.2 requires: the API listener is only published on loopback/Compose internal
networks, so a Prometheus scraper reaches it, but nothing is publicly exposed.
The endpoint must never be routed publicly through the webhook ingress.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings, load_settings
from app.db import create_engine, create_session_factory
from app.health import NOT_READY, READY, is_ready, readiness_checks
from app.metrics import collect_gauges, render_metrics
from app.observability import configure_logging
from app.webhook import handle_webhook

METRICS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, str]


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings if settings is not None else load_settings()
    configure_logging("api", resolved.log_format)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(resolved)
        application.state.engine = engine
        application.state.session_factory = create_session_factory(engine)
        try:
            yield
        finally:
            await engine.dispose()

    application = FastAPI(
        title="reviewer",
        version="0.1.0",
        lifespan=lifespan,
    )

    @application.get("/healthz", response_model=HealthResponse)
    async def healthz() -> HealthResponse:
        """Liveness: the process is running; database is not checked."""
        return HealthResponse()

    @application.get(
        "/readyz",
        response_model=ReadinessResponse,
        responses={503: {"model": ReadinessResponse}},
    )
    async def readyz(response: Response) -> ReadinessResponse:
        """Readiness: database, migrations, config and allowlist."""
        engine = getattr(application.state, "engine", None)
        if not isinstance(engine, AsyncEngine):
            response.status_code = 503
            return ReadinessResponse(
                status=NOT_READY,
                checks={"config": "error", "database": "error", "migrations": "unknown"},
            )

        checks = await readiness_checks(engine, resolved)
        if not is_ready(checks):
            response.status_code = 503
            return ReadinessResponse(status=NOT_READY, checks=checks)
        return ReadinessResponse(status=READY, checks=checks)

    @application.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        """Prometheus text exposition (spec §12.2); internal network only.

        A gauge query failure is not fatal: the counter/histogram series are still
        useful, so the scrape degrades to the process-local values rather than a
        500. The database error text is never included.
        """
        gauges: dict[str, float | int | None] | None = None
        session_factory = getattr(application.state, "session_factory", None)
        if session_factory is not None:
            try:
                gauges = await collect_gauges(session_factory, run_root=resolved.run_root)
            except Exception:  # metrics must not break the app or leak DB errors
                gauges = None
        return Response(content=render_metrics(gauges), media_type=METRICS_CONTENT_TYPE)

    @application.post(resolved.webhook_path, include_in_schema=False)
    async def github_webhook(request: Request) -> Response:
        """Receive one GitHub delivery; only ACK + enqueue, no heavy work."""
        return await handle_webhook(request, resolved)

    return application
