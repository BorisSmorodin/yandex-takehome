"""In-process Prometheus metrics registry (spec §12.2, T-16).

No external dependency is used: this module implements the small subset of the
Prometheus text exposition format the spec requires (counters, histograms and
gauges) and keeps everything in one process-global registry. That gives the
desired property for a multi-process Compose deployment: each process (``api``,
``worker``, ``poller``) has its own registry and its own ``/metrics`` snapshot,
so a scrape never double-counts another process's events.

The metric names, label names and help strings are the spec §12.2 list; adding
a metric outside that list requires a plan deviation (see the T-16 report).

Usage (call sites only pass stable identifiers/counts, never free-form text):

    inc_counter("jobs_total", {"status": "queued"})
    observe_histogram("opencode_duration_seconds", seconds)
"""

from __future__ import annotations

import math
import shutil
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import JobStatus, RunStatus

LabelSet = Mapping[str, str]

COUNTER_DEFS: Final[dict[str, tuple[str, tuple[str, ...]]]] = {
    "webhook_total": ("Webhook deliveries by result.", ("result",)),
    "poll_total": ("Polling results by outcome.", ("result",)),
    "jobs_total": ("Jobs completed by terminal status.", ("status",)),
    "runs_total": ("Runs completed by terminal status.", ("status",)),
    "publication_total": ("Publication attempts by result.", ("result",)),
    "retries_total": ("Transient retries by reason.", ("reason",)),
    "repair_total": ("Repair attempts by result.", ("result",)),
    "duplicates_total": ("Suppressed duplicates by kind.", ("kind",)),
    "redactions_total": ("Soft-PII redactions by kind.", ("kind",)),
    "blocked_total": ("Output blocks by reason.", ("reason",)),
}

HISTOGRAM_DEFS: Final[dict[str, tuple[str, tuple[str, ...]]]] = {
    "run_duration_seconds": ("Whole run wall time in seconds.", ()),
    "queue_wait_seconds": ("Time a job waited in the queue in seconds.", ()),
    "opencode_duration_seconds": ("One B (OpenCode) execution in seconds.", ()),
    "publication_duration_seconds": ("Publication stage duration in seconds.", ()),
}

DEFAULT_BUCKETS: Final[tuple[float, ...]] = (
    1.0,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
    1800.0,
    3600.0,
)

GAUGE_NAMES: Final[tuple[str, ...]] = (
    "queue_depth",
    "active_runs",
    "oldest_queued_age_seconds",
    "disk_free_bytes",
)

ACTIVE_RUN_STATUSES: Final[tuple[str, ...]] = (
    RunStatus.PREPARING.value,
    RunStatus.RUNNING.value,
    RunStatus.VALIDATING.value,
    RunStatus.REPAIRING.value,
    RunStatus.PUBLISHING.value,
)


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels_text(labels: LabelSet | None) -> str:
    if not labels:
        return ""
    rendered = ",".join(
        f'{name}="{_escape_label_value(value)}"' for name, value in sorted(labels.items())
    )
    return "{" + rendered + "}"


def _series_key(labels: LabelSet | None) -> tuple[tuple[str, str], ...]:
    if not labels:
        return ()
    return tuple(sorted((name, str(value)) for name, value in labels.items()))


@dataclass
class _Metric:
    name: str
    help: str
    labelnames: tuple[str, ...]
    kind: str
    series: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)


@dataclass
class _Histogram:
    name: str
    help: str
    labelnames: tuple[str, ...]
    buckets: tuple[float, ...]
    # Per series: cumulative bucket counts (len(buckets) + 1 with +Inf), sum, count.
    buckets_count: dict[tuple[tuple[str, str], ...], list[int]] = field(default_factory=dict)
    sums: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    counts: dict[tuple[tuple[str, str], ...], int] = field(default_factory=dict)


class Registry:
    """Process-wide metric state; one instance per process, never shared."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, _Metric] = {
            name: _Metric(name, help_text, labelnames, "counter")
            for name, (help_text, labelnames) in COUNTER_DEFS.items()
        }
        self._histograms: dict[str, _Histogram] = {
            name: _Histogram(name, help_text, labelnames, DEFAULT_BUCKETS)
            for name, (help_text, labelnames) in HISTOGRAM_DEFS.items()
        }

    def inc_counter(self, name: str, labels: LabelSet | None = None, value: float = 1.0) -> None:
        metric = self._counters[name]
        key = _series_key(labels)
        with self._lock:
            metric.series[key] = metric.series.get(key, 0.0) + value

    def counter_value(self, name: str, labels: LabelSet | None = None) -> float:
        metric = self._counters[name]
        with self._lock:
            return metric.series.get(_series_key(labels), 0.0)

    def observe(self, name: str, value: float, labels: LabelSet | None = None) -> None:
        if math.isnan(value) or math.isinf(value):
            return
        histogram = self._histograms[name]
        key = _series_key(labels)
        dropped = 0.0 if value < 0 else value
        with self._lock:
            counts = histogram.buckets_count.setdefault(key, [0] * (len(histogram.buckets) + 1))
            for index, bound in enumerate(histogram.buckets):
                if dropped <= bound:
                    counts[index] += 1
            counts[-1] += 1
            histogram.sums[key] = histogram.sums.get(key, 0.0) + dropped
            histogram.counts[key] = histogram.counts.get(key, 0) + 1

    def histogram_count(self, name: str, labels: LabelSet | None = None) -> int:
        histogram = self._histograms[name]
        with self._lock:
            return histogram.counts.get(_series_key(labels), 0)

    def histogram_sum(self, name: str, labels: LabelSet | None = None) -> float:
        histogram = self._histograms[name]
        with self._lock:
            return histogram.sums.get(_series_key(labels), 0.0)

    def reset(self) -> None:
        with self._lock:
            for metric in self._counters.values():
                metric.series.clear()
            for histogram in self._histograms.values():
                histogram.buckets_count.clear()
                histogram.sums.clear()
                histogram.counts.clear()

    def render(self, gauges: Mapping[str, float | int | None] | None = None) -> str:
        lines: list[str] = []
        with self._lock:
            for name, metric in self._counters.items():
                lines.append(f"# HELP {name} {metric.help}")
                lines.append(f"# TYPE {name} counter")
                if not metric.series:
                    lines.append(f"{name} 0")
                for key, value in sorted(metric.series.items()):
                    lines.append(f"{name}{_labels_text(dict(key))} {_format_value(value)}")
            for name, histogram in self._histograms.items():
                lines.append(f"# HELP {name} {histogram.help}")
                lines.append(f"# TYPE {name} histogram")
                for key, counts in sorted(histogram.buckets_count.items()):
                    labels = dict(key)
                    for index, bound in enumerate(histogram.buckets):
                        bucket_labels = {**labels, "le": _format_value(bound)}
                        lines.append(f"{name}_bucket{_labels_text(bucket_labels)} {counts[index]}")
                    bucket_labels = {**labels, "le": "+Inf"}
                    lines.append(f"{name}_bucket{_labels_text(bucket_labels)} {counts[-1]}")
                    lines.append(
                        f"{name}_sum{_labels_text(labels)} {_format_value(histogram.sums[key])}"
                    )
                    lines.append(f"{name}_count{_labels_text(labels)} {histogram.counts[key]}")
                if not histogram.buckets_count:
                    for bound in histogram.buckets:
                        bucket_labels = {"le": _format_value(bound)}
                        lines.append(f"{name}_bucket{_labels_text(bucket_labels)} 0")
                    lines.append(f"{name}_bucket{_labels_text({'le': '+Inf'})} 0")
                    lines.append(f"{name}_sum 0")
                    lines.append(f"{name}_count 0")
            resolved_gauges: Mapping[str, float | int | None] = gauges or {}
            for gauge_name in GAUGE_NAMES:
                lines.append(f"# HELP {gauge_name} Reviewer gauge (spec 12.2).")
                lines.append(f"# TYPE {gauge_name} gauge")
                gauge_value = resolved_gauges.get(gauge_name)
                if gauge_value is None:
                    continue
                lines.append(f"{gauge_name} {_format_value(float(gauge_value))}")
        return "\n".join(lines) + "\n"


def _format_value(value: float) -> str:
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


REGISTRY: Final[Registry] = Registry()


def inc_counter(name: str, labels: LabelSet | None = None, value: float = 1.0) -> None:
    REGISTRY.inc_counter(name, labels, value)


def observe_histogram(name: str, value: float, labels: LabelSet | None = None) -> None:
    REGISTRY.observe(name, value, labels)


def render_metrics(gauges: Mapping[str, float | int | None] | None = None) -> str:
    return REGISTRY.render(gauges)


def reset_metrics() -> None:
    REGISTRY.reset()


def disk_free_bytes(run_root: Path) -> int | None:
    """Return free bytes on the run-root filesystem, or ``None`` if unavailable.

    When ``RUN_ROOT`` does not exist yet (first start on a fresh host), the
    nearest existing parent is measured: it is the same filesystem that would
    host the directory, so the gauge is real, not a guessed value.
    """
    candidate: Path | None = run_root
    while candidate is not None:
        try:
            return shutil.disk_usage(candidate).free
        except OSError:
            candidate = candidate.parent if candidate.parent != candidate else None
    return None


async def collect_gauges(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_root: Path,
) -> dict[str, float | int | None]:
    """Compute the DB-backed gauges plus disk space at scrape time (spec §12.2).

    Gauges are read from the database on every scrape instead of being cached:
    a scrape is infrequent, the queries are single-row aggregates, and a stale
    cache would be worse than a slow scrape for incident response.
    """
    active_statuses = ", ".join(f"'{status}'" for status in ACTIVE_RUN_STATUSES)
    query = text(
        f"""
        SELECT
            (SELECT count(*) FROM jobs WHERE status = :queued) AS queue_depth,
            (SELECT count(*) FROM runs WHERE status IN ({active_statuses})) AS active_runs,
            (
                SELECT EXTRACT(EPOCH FROM (now() - min(available_at)))
                FROM jobs WHERE status = :queued
            ) AS oldest_queued_age
        """  # noqa: S608 - static status list from an enum, no user input
    )
    async with session_factory() as session:
        row = (await session.execute(query, {"queued": JobStatus.QUEUED.value})).mappings().one()
    oldest_age = row["oldest_queued_age"]
    return {
        "queue_depth": int(row["queue_depth"]),
        "active_runs": int(row["active_runs"]),
        "oldest_queued_age_seconds": max(float(oldest_age), 0.0) if oldest_age is not None else 0.0,
        "disk_free_bytes": disk_free_bytes(run_root),
    }


def gauge_names() -> Iterable[str]:
    return GAUGE_NAMES


__all__ = [
    "COUNTER_DEFS",
    "GAUGE_NAMES",
    "HISTOGRAM_DEFS",
    "REGISTRY",
    "Registry",
    "collect_gauges",
    "disk_free_bytes",
    "gauge_names",
    "inc_counter",
    "observe_histogram",
    "render_metrics",
    "reset_metrics",
]
