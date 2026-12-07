"""Prometheus metrics (spec §12.2, T-16).

The registry is in-process by design: each process (api/worker/poller) exposes
its own snapshot, so a scrape never double-counts another process. These tests
pin the exact metric names/labels from §12.2, the root-path inc/observe, the
Prometheus text shape and the DB-backed gauges.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from app import metrics
from app.metrics import (
    COUNTER_DEFS,
    GAUGE_NAMES,
    HISTOGRAM_DEFS,
    REGISTRY,
    inc_counter,
    observe_histogram,
    render_metrics,
    reset_metrics,
)


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    reset_metrics()
    yield
    reset_metrics()


def test_every_spec_12_2_metric_is_declared() -> None:
    assert set(COUNTER_DEFS) == {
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
    }
    assert set(HISTOGRAM_DEFS) == {
        "run_duration_seconds",
        "queue_wait_seconds",
        "opencode_duration_seconds",
        "publication_duration_seconds",
    }
    assert set(GAUGE_NAMES) == {
        "queue_depth",
        "active_runs",
        "oldest_queued_age_seconds",
        "disk_free_bytes",
    }


def test_counters_render_with_labels_and_increment() -> None:
    inc_counter("webhook_total", {"result": "queued"})
    inc_counter("webhook_total", {"result": "queued"})
    inc_counter("webhook_total", {"result": "rejected"})
    inc_counter("jobs_total", {"status": "done"}, 3)

    text = render_metrics({})

    assert "# TYPE webhook_total counter" in text
    assert 'webhook_total{result="queued"} 2' in text
    assert 'webhook_total{result="rejected"} 1' in text
    assert 'jobs_total{status="done"} 3' in text


def test_unlabeled_counter_renders_zero_when_empty() -> None:
    text = render_metrics({})
    # An untouched counter still exposes a 0 sample so rate() works from start.
    assert re.search(r"^run_duration_seconds_count 0$", text, re.MULTILINE)


def test_histograms_record_buckets_sum_and_count() -> None:
    observe_histogram("run_duration_seconds", 0.5)
    observe_histogram("run_duration_seconds", 42.0)

    text = render_metrics({})

    assert "# TYPE run_duration_seconds histogram" in text
    # Both observations land in the le=60 bucket (cumulative).
    assert re.search(r'run_duration_seconds_bucket\{le="60"\} 2', text)
    assert re.search(r'run_duration_seconds_bucket\{le="1"\} 1', text)
    assert re.search(r'run_duration_seconds_bucket\{le="\+Inf"\} 2', text)
    assert re.search(r"run_duration_seconds_sum 42\.5", text)
    assert re.search(r"run_duration_seconds_count 2", text)


def test_histogram_ignores_negative_and_non_finite() -> None:
    observe_histogram("queue_wait_seconds", -1.0)
    observe_histogram("queue_wait_seconds", float("nan"))
    observe_histogram("queue_wait_seconds", float("inf"))

    text = render_metrics({})
    assert re.search(r"queue_wait_seconds_count 1", text)
    assert re.search(r"queue_wait_seconds_sum 0", text)


def test_gauges_render_from_scrape_input() -> None:
    text = render_metrics(
        {
            "queue_depth": 4,
            "active_runs": 1,
            "oldest_queued_age_seconds": 12.5,
            "disk_free_bytes": 2048,
        }
    )

    assert "# TYPE queue_depth gauge" in text
    assert re.search(r"^queue_depth 4$", text, re.MULTILINE)
    assert re.search(r"^active_runs 1$", text, re.MULTILINE)
    assert re.search(r"^oldest_queued_age_seconds 12\.5$", text, re.MULTILINE)
    assert re.search(r"^disk_free_bytes 2048$", text, re.MULTILINE)


def test_missing_gauge_is_not_rendered() -> None:
    text = render_metrics({"queue_depth": 2})
    assert re.search(r"^queue_depth 2$", text, re.MULTILINE)
    # HELP/TYPE are still present, but no empty sample for unknown gauges.
    assert not re.search(r"^active_runs ", text, re.MULTILINE)


def test_collect_gauges_reads_queue_and_run_state(
    postgres_database: Callable[..., str],
    tmp_path: Path,
) -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from app.config import load_settings
    from app.db import create_engine, create_session_factory
    from app.models import JobStatus, RunStatus

    from tests.db_helpers import execute

    database_url = postgres_database()
    now = datetime.now(UTC)
    job_id = uuid4()
    execute(
        database_url,
        """
        INSERT INTO jobs (id, dedup_key, repo_full_name, pr_number, head_sha, purpose,
                          trigger, status, available_at, created_at, updated_at)
        VALUES (:id, :key, 'owner/repo', 1, :sha, 'review', 'webhook', :status,
                :available, :now, :now)
        """,
        {
            "id": job_id,
            "key": f"owner/repo#1#{'a' * 40}#review",
            "sha": "a" * 40,
            "status": JobStatus.QUEUED.value,
            "available": now - timedelta(seconds=30),
            "now": now,
        },
    )
    execute(
        database_url,
        """
        INSERT INTO runs (id, job_id, repo_full_name, pr_number, head_sha, status,
                          created_at, updated_at)
        VALUES (:id, :job_id, 'owner/repo', 1, :sha, :status, :now, :now)
        """,
        {
            "id": uuid4(),
            "job_id": job_id,
            "sha": "a" * 40,
            "status": RunStatus.RUNNING.value,
            "now": now,
        },
    )

    settings = load_settings(
        {
            "DATABASE_URL": database_url,
            "ALLOWLIST_REPOS": "owner/repo",
            "RUN_ROOT": str(tmp_path / "runs"),
        }
    )
    engine = create_engine(settings)

    async def collect() -> dict[str, float | int | None]:
        try:
            session_factory = create_session_factory(engine)
            return await metrics.collect_gauges(session_factory, run_root=settings.run_root)
        finally:
            await engine.dispose()

    gauges = asyncio.run(collect())

    assert gauges["queue_depth"] == 1
    assert gauges["active_runs"] == 1
    assert gauges["oldest_queued_age_seconds"] is not None
    assert gauges["oldest_queued_age_seconds"] >= 25
    assert gauges["disk_free_bytes"] is not None
    assert gauges["disk_free_bytes"] > 0


def test_registry_is_process_global_singleton() -> None:
    # Import-level singleton: two call sites must share one registry, not
    # create separate ones (a per-call registry would reset counters).
    from app import metrics as again

    assert again.REGISTRY is REGISTRY
