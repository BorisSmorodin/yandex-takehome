"""``GET /metrics`` endpoint (spec §12.2, T-16).

The endpoint exposes the process-local registry plus DB-backed gauges. It is
served on the internal network without auth (spec: optional endpoint), and a
gauge query failure must degrade the scrape, not fail it.
"""

from __future__ import annotations

from pathlib import Path

from app.config import Settings, load_settings
from app.main import create_app
from app.metrics import inc_counter, observe_histogram, reset_metrics
from fastapi.testclient import TestClient

from tests.db_helpers import DatabaseFactory

UNREACHABLE_DSN = "postgresql+asyncpg://reviewer:test-only@127.0.0.1:1/reviewer_test"


def _settings(database_url: str = UNREACHABLE_DSN, run_root: str | None = None) -> Settings:
    env = {"DATABASE_URL": database_url, "ALLOWLIST_REPOS": "owner/repo"}
    if run_root is not None:
        env["RUN_ROOT"] = run_root
    return load_settings(env)


def test_metrics_endpoint_renders_prometheus_text() -> None:
    reset_metrics()
    inc_counter("webhook_total", {"result": "queued"})
    observe_histogram("opencode_duration_seconds", 12.0)

    with TestClient(create_app(_settings())) as client:
        response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert "# TYPE webhook_total counter" in body
    assert 'webhook_total{result="queued"} 1' in body
    assert "# TYPE opencode_duration_seconds histogram" in body
    assert "opencode_duration_seconds_count 1" in body
    reset_metrics()


def test_metrics_lists_every_spec_metric_even_when_empty() -> None:
    reset_metrics()
    with TestClient(create_app(_settings())) as client:
        body = client.get("/metrics").text

    for name in (
        "webhook_total",
        "poll_total",
        "jobs_total",
        "runs_total",
        "publication_total",
        "retries_total",
        "repair_total",
        "duplicates_total",
        "redactions_total",
        "blocked_total",
        "run_duration_seconds",
        "queue_wait_seconds",
        "opencode_duration_seconds",
        "publication_duration_seconds",
        "queue_depth",
        "active_runs",
        "oldest_queued_age_seconds",
        "disk_free_bytes",
    ):
        assert f"# TYPE {name} " in body, name


def test_metrics_gauges_from_database(
    postgres_database: DatabaseFactory,
    tmp_path: Path,
) -> None:
    reset_metrics()
    database_url = postgres_database()
    run_root = tmp_path / "runs"
    run_root.mkdir()

    with TestClient(create_app(_settings(database_url, str(run_root)))) as client:
        body = client.get("/metrics").text

    assert "queue_depth 0" in body
    assert "active_runs 0" in body
    assert "disk_free_bytes" in body
    # A DB-backed gauge value must be a real sample, not just HELP/TYPE.
    assert any(
        line.startswith("disk_free_bytes ") and line.split()[-1] != "" for line in body.splitlines()
    )


def test_metrics_survives_unreachable_database() -> None:
    """A gauge query failure degrades the scrape instead of returning a 500."""
    reset_metrics()
    inc_counter("jobs_total", {"status": "done"})

    with TestClient(create_app(_settings(UNREACHABLE_DSN))) as client:
        response = client.get("/metrics")

    assert response.status_code == 200
    assert 'jobs_total{status="done"} 1' in response.text
    reset_metrics()


def test_scrape_is_process_local_no_cross_process_double_count() -> None:
    """Each process has its own registry, so a scrape never merges processes.

    The api process increments one counter in-process; a separate worker-like
    child process increments its own copy. The api scrape must show only its own
    value (1, not 2), which proves the registry is per process, not shared.
    """
    import subprocess
    import sys
    from pathlib import Path

    reset_metrics()
    inc_counter("jobs_total", {"status": "done"})

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "from app.metrics import inc_counter, render_metrics;"
            "inc_counter('jobs_total', {'status': 'done'});"
            "print(render_metrics({}))",
        ],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        check=True,
    )
    # The child's own render shows its single increment...
    assert 'jobs_total{status="done"} 1' in child.stdout

    with TestClient(create_app(_settings())) as client:
        body = client.get("/metrics").text
    # ...and the parent scrape still shows only the parent's increment.
    assert 'jobs_total{status="done"} 1' in body
    reset_metrics()
